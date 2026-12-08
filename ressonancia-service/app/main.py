import os
import sys
import shutil
import uuid
import json
import base64
import tempfile
import threading
import urllib.request
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, HTTPException, UploadFile, File, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import nibabel as nib
import numpy as np
from scipy import ndimage as ndi
from dotenv import load_dotenv
from supabase import create_client, Client

from app.inference_onnx import segment_volume

load_dotenv()

# Garante saída UTF-8 (evita UnicodeEncodeError dos emojis dos logs no Windows)
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

app = FastAPI(
    title="Mielina AI Ressonância Service",
    description="Microserviço otimizado para segmentação de lesões de Esclerose Múltipla usando ONNX",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent.parent
# Modelo quantizado int8 (quantização estática QDQ): ~42 MB de pesos em vez dos
# ~167 MB do fp32. Carrega mais rápido e ocupa menos RAM — importante no plano
# free do Render (512 MB). Sobrescrevível por MODEL_PATH (usado em testes locais).
MODEL_PATH = Path(os.getenv("MODEL_PATH") or (BASE_DIR / "model_data" / "mielina_int8_static.onnx"))
CONFIG_PATH = BASE_DIR / "model_data" / "onnx_config.json"
MODEL_URL = os.getenv("MODEL_URL")
TMP_DIR = Path(tempfile.gettempdir()) / "processing"
TMP_DIR.mkdir(parents=True, exist_ok=True)

if not CONFIG_PATH.exists():
    raise FileNotFoundError(f"Configurações do modelo não encontradas em: {CONFIG_PATH}")

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    onnx_config = json.load(f)

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase_client: Optional[Client] = None

if SUPABASE_URL and SUPABASE_KEY:
    supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
    print("✓ Conectado ao Supabase com sucesso!")
else:
    print("⚠️ Supabase não configurado. O serviço funcionará apenas em modo de teste local (POST /api/segment/local).")


def baixar_modelo():
    """Garante o modelo ONNX em disco: usa o arquivo local se já existir,
    senão baixa de MODEL_URL (ex.: Hugging Face Hub) no startup.
    Assim a imagem Docker fica leve (sem os ~167 MB do modelo)."""
    if MODEL_PATH.exists():
        print(f"✓ Modelo já disponível localmente: {MODEL_PATH}")
        return
    if not MODEL_URL:
        print("⚠️ Modelo ausente e MODEL_URL não definida. POST /api/segment/local não funcionará.")
        return
    print(f"⬇️ Baixando modelo de: {MODEL_URL}")
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(MODEL_URL, headers={"User-Agent": "mielina-ia/1.0"})
        with urllib.request.urlopen(req, timeout=600) as resp, open(MODEL_PATH, "wb") as out:
            shutil.copyfileobj(resp, out)
        print(f"✓ Modelo baixado: {MODEL_PATH} ({MODEL_PATH.stat().st_size} bytes)")
    except Exception as e:
        print(f"❌ Falha ao baixar o modelo: {e}")


baixar_modelo()

class SegmentationRequest(BaseModel):
    exam_id: str
    flair_storage_path: str

@app.get("/health")
def health_check():
    model_ok = MODEL_PATH.exists()
    return {
        "status": "healthy",
        "model_loaded": model_ok,
        "model_filename": MODEL_PATH.name if model_ok else None,
        "config": onnx_config
    }

def analyze_lesions(mask_data: np.ndarray, affine: np.ndarray):
    """Extrai metadados de cada lesão (componente conexo) da máscara binária.

    Retorna a lista de lesões (ordenada por volume) e o volume do voxel em mm³.
    """
    voxel_volume_mm3 = float(abs(np.linalg.det(affine[:3, :3])))
    labels, num = ndi.label(mask_data > 0)
    lesions = []
    for label_id in range(1, num + 1):
        coords = np.argwhere(labels == label_id)          # linhas (i, j, k)
        voxels = int(coords.shape[0])
        centroid_voxel = coords.mean(axis=0)
        centroid_mm = (affine @ np.append(centroid_voxel, 1.0))[:3]
        lesions.append({
            "id": label_id,
            "voxels": voxels,
            "volume_ml": round(voxels * voxel_volume_mm3 / 1000.0, 4),
            "centroid_voxel": [round(float(v), 1) for v in centroid_voxel],
            "centroid_mm": [round(float(v), 2) for v in centroid_mm],
            "axial_slice": int(round(float(centroid_voxel[2]))),
            "bbox_voxel": {
                "min": coords.min(axis=0).tolist(),
                "max": coords.max(axis=0).tolist(),
            },
        })
    lesions.sort(key=lambda item: item["voxels"], reverse=True)
    return lesions, voxel_volume_mm3

def process_and_upload_async(request: SegmentationRequest):
    if not supabase_client:
        print("❌ Erro: Supabase não está configurado para processamento assíncrono")
        return

    job_id = str(uuid.uuid4())
    local_flair = TMP_DIR / f"{job_id}_flair.nii.gz"
    local_mask = TMP_DIR / f"{job_id}_mask.nii.gz"

    try:
        supabase_client.table("exams").update({"status": "processando"}).eq("id", request.exam_id).execute()

        print(f"[Job {job_id}] Baixando arquivo do bucket: {request.flair_storage_path}")
        with open(local_flair, "wb") as f:
            res = supabase_client.storage.from_("raw-exams").download(request.flair_storage_path)
            f.write(res)

        nii = nib.as_closest_canonical(nib.load(str(local_flair)))
        flair_data = nii.get_fdata(dtype=np.float32)

        print(f"[Job {job_id}] Iniciando segmentação...")
        mask_data = segment_volume(str(MODEL_PATH), onnx_config, flair_data)
        
        mask_nii = nib.Nifti1Image(mask_data, nii.affine)
        nib.save(mask_nii, str(local_mask))

        destination_path = f"segmentations/{request.exam_id}_mask.nii.gz"
        print(f"[Job {job_id}] Upload da máscara para: {destination_path}")
        with open(local_mask, "rb") as f:
            supabase_client.storage.from_("results").upload(
                path=destination_path,
                file=f,
                file_options={"cache-control": "3600", "upsert": "true"}
            )

        lesion_voxels = int(mask_data.sum())
        lesions, voxel_volume_mm3 = analyze_lesions(mask_data, nii.affine)
        supabase_client.table("exams").update({
            "status": "concluido",
            "mask_path": destination_path,
            "lesion_voxels": lesion_voxels,
            "lesion_count": len(lesions),
            "lesion_volume_ml": round(lesion_voxels * voxel_volume_mm3 / 1000.0, 4),
            "lesions": lesions
        }).eq("id", request.exam_id).execute()
        print(f"[Job {job_id}] Processamento concluído com sucesso! Voxels de lesão: {lesion_voxels} | Lesões: {len(lesions)}")

    except Exception as e:
        print(f"❌ [Job {job_id}] Erro crítico durante processamento: {e}")
        try:
            supabase_client.table("exams").update({"status": "erro"}).eq("id", request.exam_id).execute()
        except Exception as db_err:
            print(f"Falha ao gravar erro no banco: {db_err}")
    finally:
        if local_flair.exists():
            local_flair.unlink()
        if local_mask.exists():
            local_mask.unlink()

@app.post("/api/segment")
def segment_exam(request: SegmentationRequest, background_tasks: BackgroundTasks):
    if not supabase_client:
        raise HTTPException(status_code=500, detail="Integração com Supabase não foi configurada via variáveis de ambiente.")
    background_tasks.add_task(process_and_upload_async, request)
    return {"message": "Requisição aceita. O exame está sendo processado de forma assíncrona pelo modelo de IA.", "exam_id": request.exam_id}

# ---- Jobs assíncronos de /api/segment/local ---------------------------------
# Segmentar um volume inteiro leva dezenas de segundos e, no Render free, o
# proxy derruba a conexão antes disso (502/504). Por isso o POST apenas enfileira
# o trabalho e devolve um job_id; o cliente busca o resultado por polling no GET.
_JOBS: dict = {}
# Uma segmentação por vez: o pico de RAM do ONNX Runtime (~330 MB) somado ao
# volume em memória não cabe nos 512 MB do plano free com dois jobs em paralelo.
_JOB_LOCK = threading.Lock()
_MAX_JOBS = 50  # limite simples para não crescer indefinidamente em memória


def _registrar_job(job_id: str, dados: dict):
    if len(_JOBS) >= _MAX_JOBS:                 # descarta o job mais antigo
        _JOBS.pop(next(iter(_JOBS)), None)
    _JOBS[job_id] = dados


def _processar_local(job_id: str, local_file: Path, local_mask: Path, nome_arquivo: str):
    with _JOB_LOCK:                             # trava anti-concorrência (evita OOM)
        try:
            nii = nib.as_closest_canonical(nib.load(str(local_file)))
            flair_data = nii.get_fdata(dtype=np.float32)

            mask_data = segment_volume(str(MODEL_PATH), onnx_config, flair_data)
            lesion_voxels = int(mask_data.sum())
            _, num_lesions = ndi.label(mask_data > 0)
            voxel_volume_mm3 = float(abs(np.linalg.det(nii.affine[:3, :3])))

            # Máscara salva em .nii.gz e convertida para base64 (o NiiVue usa para o overlay)
            nib.save(nib.Nifti1Image(mask_data, nii.affine), str(local_mask))
            mask_b64 = base64.b64encode(local_mask.read_bytes()).decode("ascii")

            _JOBS[job_id] = {
                "status": "concluido",
                "resultado": {
                    "filename": nome_arquivo,
                    "status": "concluido",
                    "lesion_count": int(num_lesions),
                    "lesion_volume_ml": float(lesion_voxels * voxel_volume_mm3 / 1000.0),
                    "mask_nifti_gz_base64": mask_b64,
                    "message": "Processado localmente. Use 'mask_nifti_gz_base64' para sobrepor no NiiVue."
                },
            }
        except Exception as e:
            _JOBS[job_id] = {"status": "erro", "erro": f"Erro interno no processador ONNX: {str(e)}"}
        finally:
            if local_file.exists():
                local_file.unlink()
            if local_mask.exists():
                local_mask.unlink()


@app.post("/api/segment/local", status_code=202)
def segment_local_file(file: UploadFile = File(...), background_tasks: BackgroundTasks = BackgroundTasks()):
    if not file.filename.endswith(('.nii', '.nii.gz')):
        raise HTTPException(status_code=400, detail="Por favor, envie um arquivo de imagem em formato NIfTI (.nii ou .nii.gz).")

    job_id = str(uuid.uuid4())
    local_file = TMP_DIR / f"{job_id}_{file.filename}"
    local_mask = TMP_DIR / f"{job_id}_mask.nii.gz"

    try:
        with open(local_file, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Falha ao salvar o arquivo enviado: {str(e)}")

    _registrar_job(job_id, {"status": "processando"})
    background_tasks.add_task(_processar_local, job_id, local_file, local_mask, file.filename)
    return {"job_id": job_id, "status": "processando", "status_url": f"/api/segment/local/{job_id}"}


@app.get("/api/segment/local/{job_id}")
def segment_local_status(job_id: str):
    job = _JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job não encontrado (ou já expirado).")
    return {"job_id": job_id, **job}
