import time

import requests

from app.core.config import EMBEDDING_MODEL_NAME, GEMINI_API_KEY
from app.core.debug_memoria import log_memoria

# Mantém a MESMA dimensão dos vetores já salvos no Supabase (384). Assim a coluna
# "embedding" continua válida e não é preciso migração — só reindexar os chunks.
DIMENSAO_EMBEDDING = 384

# batchEmbedContents aceita no máximo 100 textos por requisição.
TAMANHO_LOTE_API = 100

_MAX_TENTATIVAS = 3

_URL_GEMINI = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{EMBEDDING_MODEL_NAME}:batchEmbedContents"
)


def gerar_embeddings(textos: list[str]) -> list[list[float]]:
    """
    Recebe uma lista de textos (os chunks ou a pergunta) e devolve uma lista de
    embeddings — um vetor de 384 números para cada texto, na mesma ordem. Usa a
    API de embeddings do Google Gemini (nível gratuito), sem modelo local em RAM.
    """
    if not textos:
        return []

    log_memoria("antes de chamar a API de embeddings")

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }

    embeddings: list[list[float]] = []
    for inicio in range(0, len(textos), TAMANHO_LOTE_API):
        lote = textos[inicio:inicio + TAMANHO_LOTE_API]
        embeddings.extend(_embeddings_do_lote(lote, headers))

    return embeddings


def _embeddings_do_lote(textos: list[str], headers: dict[str, str]) -> list[list[float]]:
    payload = {
        "requests": [
            {
                "model": f"models/{EMBEDDING_MODEL_NAME}",
                "content": {"parts": [{"text": texto}]},
                "outputDimensionality": DIMENSAO_EMBEDDING,
            }
            for texto in textos
        ]
    }

    tentativa = 0
    while True:
        tentativa += 1
        resposta = requests.post(_URL_GEMINI, json=payload, headers=headers, timeout=60)

        # 429 = limite de requisições; 503 = serviço indisponível no momento.
        if resposta.status_code in {429, 503} and tentativa < _MAX_TENTATIVAS:
            delay = 2 ** tentativa
            print(
                f"[EMBEDDING] Erro {resposta.status_code} (tentativa "
                f"{tentativa}/{_MAX_TENTATIVAS}). Aguardando {delay}s..."
            )
            time.sleep(delay)
            continue

        resposta.raise_for_status()
        return [item["values"] for item in resposta.json()["embeddings"]]
