import asyncio
import logging
import os
import shutil
import time
from typing import Dict, Any, Optional
from aiohttp import web, ClientSession
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait, RPCError
import yt_dlp

# ------------------------------------------------------------------------------
# Logging & Configuration Setup
# ------------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("MediaDownloader")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "3"))
ALLOWED_USERS_RAW = os.environ.get("ALLOWED_USERS", "")
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "") # Automatically injected by Render
PORT = int(os.environ.get("PORT", 8080))

ALLOWED_USERS = (
    {int(uid.strip()) for uid in ALLOWED_USERS_RAW.split(",") if uid.strip().isdigit()}
    if ALLOWED_USERS_RAW
    else None
)

download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)

bot_app = Client(
    "media_downloader_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)

# ------------------------------------------------------------------------------
# Embedded Web Server (Satisfies Render Web Service Health Check)
# ------------------------------------------------------------------------------
async def health_check_handler(request: web.Request) -> web.Response:
    """Responds to Render's health checks to prevent container termination."""
    return web.Response(text="Bot Engine Operational", status=200)

async def start_dummy_http_server() -> web.AppRunner:
    """Runs a lightweight HTTP server on $PORT alongside Pyrogram."""
    web_app = web.Application()
    web_app.router.add_get("/", health_check_handler)
    web_app.router.add_get("/health", health_check_handler)
    
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Dummy HTTP Health Check server active on port {PORT}")
    return runner

async def keep_alive_ping():
    """Pings the app's own endpoint every 10 minutes to prevent Render from sleeping."""
    if not RENDER_EXTERNAL_URL:
        logger.warning("RENDER_EXTERNAL_URL not set. Self-ping skipped.")
        return
        
    ping_url = f"{RENDER_EXTERNAL_URL.rstrip('/')}/health"
    await asyncio.sleep(60) # Initial delay
    
    async with ClientSession() as session:
        while True:
            try:
                async with session.get(ping_url) as resp:
                    logger.info(f"Self-ping to {ping_url} returned status {resp.status}")
            except Exception as e:
                logger.error(f"Self-ping failed: {e}")
            await asyncio.sleep(600) # Ping every 10 minutes (600s)

# ------------------------------------------------------------------------------
# Downloader & Pyrogram Logic
# ------------------------------------------------------------------------------
def get_cookies_path() -> Optional[str]:
    cookie_data = os.environ.get("YTDLP_COOKIES")
    if not cookie_data:
        return None
    
    cookie_file = "/tmp/ytdlp-cookies.txt"
    if not os.path.exists(cookie_file):
        with open(cookie_file, "w", encoding="utf-8") as f:
            f.write(cookie_data)
    return cookie_file

def sync_extract_media(url: str, download_dir: str) -> Dict[str, Any]:
    cookie_path = get_cookies_path()
    ydl_opts = {
        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        'outtmpl': f'{download_dir}/%(id)s.%(ext)s',
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
    }
    if cookie_path:
        ydl_opts['cookiefile'] = cookie_path

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(url, download=True)

class ThrottledProgress:
    def __init__(self, status_msg: Message, action_text: str = "Uploading"):
        self.status_msg = status_msg
        self.action_text = action_text
        self.last_update_time = time.time()

    async def progress_hook(self, current: int, total: int):
        now = time.time()
        if now - self.last_update_time >= 4.0 or current == total:
            self.last_update_time = now
            percentage = (current / total) * 100
            current_mb = current / (1024 * 1024)
            total_mb = total / (1024 * 1024)
            try:
                await self.status_msg.edit_text(
                    f"**{self.action_text}**\nProgress: `{percentage:.1f}%` (`{current_mb:.1f}` / `{total_mb:.1f}` MB)"
                )
            except (FloodWait, RPCError):
                pass

@bot_app.on_message(filters.private & filters.text & ~filters.forwarded)
async def handle_download_request(client: Client, message: Message):
    user_id = message.from_user.id
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        await message.reply_text("⛔ Unauthorized user.")
        return

    url = message.text.strip()
    if not url.startswith(("http://", "https://")):
        await message.reply_text("Please provide a valid URL.")
        return

    status_msg = await message.reply_text("⏳ Request queued...")
    download_dir = f"/app/downloads/{user_id}_{message.id}"
    os.makedirs(download_dir, exist_ok=True)

    try:
        async with download_semaphore:
            await status_msg.edit_text("📥 Extracting stream & media payload...")
            info = await asyncio.to_thread(sync_extract_media, url, download_dir)
            
            files = os.listdir(download_dir)
            if not files:
                raise FileNotFoundError("No output files generated.")
            expected_filename = os.path.join(download_dir, files[0])

            uploader = ThrottledProgress(status_msg, action_text="Uploading Payload")
            await client.send_video(
                chat_id=message.chat.id,
                video=expected_filename,
                caption=f"**{info.get('title', 'Downloaded Media')}**",
                supports_streaming=True,
                progress=uploader.progress_hook
            )
            await status_msg.delete()

    except Exception as err:
        logger.error(f"Execution failure: {str(err)}", exc_info=True)
        await status_msg.edit_text(f"❌ Processing failure: `{str(err)}`")
    finally:
        if os.path.exists(download_dir):
            shutil.rmtree(download_dir, ignore_errors=True)

# ------------------------------------------------------------------------------
# Consolidated Event Loop Entrypoint
# ------------------------------------------------------------------------------
async def main():
    # 1. Start HTTP Server for Render Health Check
    runner = await start_dummy_http_server()
    
    # 2. Spawn Background Keep-Alive Task
    asyncio.create_task(keep_alive_ping())
    
    # 3. Start Pyrogram Bot Client
    logger.info("Starting Pyrogram MTProto Bot Engine...")
    await bot_app.start()
    
    # Keep event loop active
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
