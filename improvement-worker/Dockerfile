FROM python:3.12-slim

WORKDIR /app

# Dépendances système (curl pour healthcheck)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Dépendances Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Code du worker
COPY main.py skill_generator.py ./

CMD ["python", "main.py"]
