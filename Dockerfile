FROM python:3.11-slim-bullseye AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

# Install system-level binary dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ffprobe \
    aria2 \
    git \
    curl \
    build-essential \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependency bundle
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application artifacts
COPY . .

# Secure container runtime using a non-root system user
RUN useradd -m -u 10001 botuser && \
    mkdir -p /app/downloads /tmp && \
    chown -R botuser:botuser /app /tmp

USER botuser

CMD ["python", "main.py"]
