FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Skills et GraphRAG montes en volumes — les rendre importables
# /opt/openclaw/skills pour les skills, /app/graphrag pour GraphRAG
ENV PYTHONPATH="/opt/openclaw/skills:/app/graphrag:${PYTHONPATH}"

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
