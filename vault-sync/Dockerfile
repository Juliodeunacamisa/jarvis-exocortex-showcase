FROM python:3.12-slim

LABEL maintainer="exocortex"
LABEL description="Vault Sync Daemon - filesystem watcher and agent memory manager"

# Install git (required for snapshot operations).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (better layer caching).
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source.
COPY sync_daemon.py .
COPY memory_manager.py .

# Default vault mount point.
ENV VAULT_PATH=/app/vault

ENTRYPOINT ["python", "sync_daemon.py"]
