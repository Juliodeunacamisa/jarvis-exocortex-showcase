FROM python:3.12-slim

WORKDIR /app

# git pour le versioning du workspace, curl pour healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl git \
    && rm -rf /var/lib/apt/lists/*

# Config git par defaut
RUN git config --global user.name "JARVIS Foreman" \
    && git config --global user.email "foreman@jarvis.local" \
    && git config --global init.defaultBranch main

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY schema.sql ./

CMD ["python", "main.py"]
