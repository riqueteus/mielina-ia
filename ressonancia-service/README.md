---
title: Mielina Ressonância
emoji: 🧠
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# Mielina — Serviço de Ressonância (segmentação FLAIR)

Microserviço FastAPI que segmenta lesões de Esclerose Múltipla em imagens de
ressonância (FLAIR, formato NIfTI) usando um modelo ONNX (U-Net + ResNet50),
sem PyTorch.

## Endpoints

- `GET /health` — estado do serviço e se o modelo está carregado.
- `POST /api/segment/local` — recebe um NIfTI (`.nii` / `.nii.gz`) no campo
  multipart `file`, enfileira um job e devolve `202` com `job_id`.
- `GET /api/segment/local/{job_id}` — status do job
  (`processando` / `concluido` / `erro`); quando concluído, traz a máscara em
  `mask_nifti_gz_base64`.
- `POST /api/segment` — processamento assíncrono via Supabase Storage.

## Variáveis de ambiente

- `SUPABASE_URL` — URL do projeto Supabase.
- `SUPABASE_KEY` — chave do Supabase.
- `MODEL_PATH` — caminho do modelo ONNX (opcional; padrão:
  `model_data/mielina_int8_static.onnx`).
- `MODEL_URL` — URL opcional para baixar o modelo no startup, caso ele não
  esteja empacotado na imagem.

O modelo quantizado int8 (`model_data/mielina_int8_static.onnx`, ~42 MB) fica no
repositório e é copiado para a imagem no build, evitando download no cold start.

## Deploy

Hospedado no **Render (Web Service, Docker, plano free)**. O container processa
uma segmentação por vez (trava `threading.Lock`) para caber em 512 MB de RAM.

