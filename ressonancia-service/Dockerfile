FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ./app ./app
COPY ./model_data ./model_data

# Porta padrão 7860 (exigida pelo Hugging Face Spaces). No Render a variável
# PORT é injetada e sobrescreve esse valor automaticamente.
# O container pode rodar como usuário sem privilégios (uid 1000 no HF Spaces),
# então garantimos escrita em /app (onde o modelo é baixado no startup) e em
# /tmp/processing (arquivos temporários das segmentações).
RUN mkdir -p /tmp/processing && chmod -R 777 /app /tmp/processing

EXPOSE 7860

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
