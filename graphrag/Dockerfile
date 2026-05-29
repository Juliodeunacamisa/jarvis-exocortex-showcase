FROM python:3.12-slim

LABEL maintainer="exocortex"
LABEL description="JARVIS GraphRAG ingester - keeps Neo4j and Chroma aligned with the EXOCORTEX vault"

WORKDIR /app

COPY requirements.txt /tmp/graphrag-requirements.txt
RUN pip install --no-cache-dir -r /tmp/graphrag-requirements.txt

COPY . /app/graphrag

ENV PYTHONPATH=/app
ENV VAULT_PATH=/app/vault
ENV GRAPH_SCHEMA_PATH=/app/graphrag/schema.cypher
ENV ANONYMIZED_TELEMETRY=false

ENTRYPOINT ["python", "-m", "graphrag.ingestion_daemon"]
