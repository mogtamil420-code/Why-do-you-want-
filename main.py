import asyncio
import logging
import os
import shutil
import time
from typing import Dict, Any, Optional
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

ALLOWED_USERS = (
    {int(uid.strip()) for uid in ALLOWED_USERS_RAW.split(",") if uid.strip().isdigit()}
    if ALLOWED_USERS_RAW
    else None
)

# Initialize global rate-limiting semaphore
download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)

app = Client(
    "media_downloader_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)

# ------------------------------------------------------------------------------
# Helper Functions & Utilities
# ------------------------------------------------------------------------------
def get_cookies_path() -> Optional[str]:
    """Ensures environment cookies are dumped to a temporary file for yt-dlp."""
    cookie_data = os.environ.get("YTDLP_COOKIES")
    if not cookie_data:
        return None
    
    cookie_file = "/tmp/ytdlp-cookies.txt"
    if not os.path.exists(cookie_file):
        with open(cookie_file, "w", encoding="utf-8") as f:
            f.write(cookie_data)
    return cookie_file

def sync_extract_media(url: str, download_dir: str) -> Dict[str, Any]:
    """Synchronous worker function to execute yt-dlp extraction."""
    cookie_path = get_cookies_path()
    
    ydl_opts = {
        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        'outtmpl': f'{download_dir}/%(id)s.%(ext)s',
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'max_filesize': 2000 * 1024 * 1024, # 2 GB limit guard
    }
    
    if cookie_path:
        ydl_opts['cookiefile'] = cookie_path

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(url, download=True)

class ThrottledProgress:
    """Upload progress callback handler with strict temporal throttling."""
    def __init__(self, status_msg: Message, action_text: str = "Uploading"):
        self.status_msg = status_msg
        self.action_text = action_text
        self.last_update_time = time.time()
        self.throttle_seconds = 4.0

    async def progress_hook(self, current: int, total: int):
        now = time.time()
        if now - self.last_update_time >= self.throttle_seconds or current == total:
            self.last_update_time = now
            percentage = (current / total) * 100
            current_mb = current / (1024 * 1024)
            total_mb = total / (1024 * 1024)
            text = f"**{self.action_text}**\nProgress: `{percentage:.1f}%` (`{current_mb:.1f}` / `{total_mb:.1f}` MB)"
            try:
                await self.status_msg.edit_text(text)
            except FloodWait as e:
                await asyncio.sleep(e.value)
            except RPCError:
                pass  # Ignore non-fatal update issues (e.g., message unmodified)

# ------------------------------------------------------------------------------
# Message Handlers
# ------------------------------------------------------------------------------
@app.on_message(filters.private & filters.text & ~filters.forwarded)
async def handle_download_request(client: Client, message: Message):
    user_id = message.from_user.id
    
    # Access Control Enforcement
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        await message.reply_text("⛔ Unauthorized user. Access restricted.")
        return

    url = message.text.strip()
    if not url.startswith(("http://", "https://")):
        await message.reply_text("Please provide a valid HTTP or HTTPS URL.")
        return

    status_msg = await message.reply_text("⏳ Request queued, waiting for worker availability...")
    download_dir = f"/app/downloads/{user_id}_{message.id}"
    os.makedirs(download_dir, exist_ok=True)

    try:
        async with download_semaphore:
            await status_msg.edit_text("📥 Extracting stream metadata and downloading payload...")
            
            # Offload heavy synchronous extraction to a worker thread
            info = await asyncio.to_thread(sync_extract_media, url, download_dir)
            
            # Determine target file path
            expected_filename = yt_dlp.YoutubeDL().prepare_filename(info)
            if not os.path.exists(expected_filename):
                # Fallback: Locate whatever media file was downloaded into the directory
                files = os.listdir(download_dir)
                if not files:
                    raise FileNotFoundError("Media payload extracted zero output files.")
                expected_filename = os.path.join(download_dir, files[0])

            file_size = os.path.getsize(expected_filename)
            if file_size > 2000 * 1024 * 1024:
                raise ValueError("Downloaded media payload exceeds Telegram's 2 GB limit.")

            await status_msg.edit_text("🚀 Streaming binary payload to Telegram Cloud...")
            
            uploader = ThrottledProgress(status_msg, action_text="Uploading Media")
            
            # Stream payload over MTProto binary connection
            await client.send_video(
                chat_id=message.chat.id,
                video=expected_filename,
                caption=f"**{info.get('title', 'Downloaded Media')}**\n\nPlatform: `{info.get('extractor_key', 'Unknown')}`",
                supports_streaming=True,
                progress=uploader.progress_hook
            )
            
            await status_msg.delete()

    except FloodWait as e:
        logger.warning(f"Hit FloodWait limit of {e.value} seconds.")
        await asyncio.sleep(e.value)
    except Exception as err:
        logger.error(f"Execution failure: {str(err)}", exc_info=True)
        await status_msg.edit_text(f"❌ Processing failure: `{str(err)}`")
    finally:
        # Guarantee ephemeral filesystem cleanup
        if os.path.exists(download_dir):
            shutil.rmtree(download_dir, ignore_errors=True)

# ------------------------------------------------------------------------------
# Entrypoint Execution
# ------------------------------------------------------------------------------
if __name__ == "__main__":
    logger.info("Initializing Pyrogram Media Downloader Engine...")
    app.run()

