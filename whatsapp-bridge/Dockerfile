FROM python:3.12-slim

WORKDIR /app

# ffmpeg : décodage audio (OGG/Opus, M4A, MP3...)
# libgomp1 : runtime OpenMP requis par CTranslate2 (Faster-Whisper)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pré-télécharger le modèle Whisper pendant le build pour éviter la latence
# au premier message vocal (~150MB pour le modèle 'base')
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8')"

COPY . .

EXPOSE 3000

CMD ["uvicorn", "bridge:app", "--host", "0.0.0.0", "--port", "3000", "--workers", "1"]
