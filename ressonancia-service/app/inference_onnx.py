# Inferência com o modelo ONNX (U-Net + ResNet50) — sem PyTorch.
# Uso: python inference_onnx.py modelo.onnx onnx_config.json flair.nii.gz saida_mascara.nii.gz [t1.nii.gz t2.nii.gz]
import json, sys
import numpy as np
import nibabel as nib
import onnxruntime as ort
from scipy import ndimage as ndi
from skimage.transform import resize

SIZE = 224

# Sessão ONNX em cache: criada uma única vez (carregar o modelo a cada request
# picoava ~550 MB e derrubava o container no plano free do Render de 512 MB).
_SESSAO = None

def obter_sessao(onnx_path):
    global _SESSAO
    if _SESSAO is None:
        so = ort.SessionOptions()
        # Opções de economia de memória: sem arena e sem memory pattern, o
        # footprint do ONNX Runtime cai de ~550 MB para ~330 MB no pico.
        so.enable_cpu_mem_arena = False
        so.enable_mem_pattern = False
        so.intra_op_num_threads = 2
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        _SESSAO = ort.InferenceSession(onnx_path, sess_options=so, providers=['CPUExecutionProvider'])
    return _SESSAO

def zscore(vol, brain):
    vals = vol[brain]                                   # aproximação: FLAIR > 0
    if vals.size == 0:
        raise ValueError('Máscara cerebral vazia: verifique o volume FLAIR.')
    std = vals.std() if vals.std() > 1e-6 else 1.0
    out = (vol - vals.mean()) / std
    out[~np.isfinite(out)] = 0
    return out.astype(np.float32)

def remove_small(mask, min_px):
    labels, n = ndi.label(mask)
    if n == 0:
        return mask.astype(np.uint8)
    keep = np.bincount(labels.ravel()) >= min_px
    keep[0] = False                                     # fundo nunca é mantido
    return keep[labels].astype(np.uint8)

def to_224(slice2d):
    return resize(slice2d, (SIZE, SIZE), order=1, preserve_range=True, anti_aliasing=True).astype(np.float32)

def segment_volume(onnx_path, cfg, flair, t1=None, t2=None, brain=None, batch_size=2):
    sess = obter_sessao(onnx_path)
    brain = (flair > 0) if brain is None else (brain > 0)
    f = zscore(flair, brain)
    multimodal = cfg['experiment'] == 'multimodal'
    if multimodal:
        t1n = zscore(t1, brain) if t1 is not None else np.zeros_like(f)   # ausente -> zeros (regra do artigo)
        t2n = zscore(t2, brain) if t2 is not None else np.zeros_like(f)
    out = np.zeros(flair.shape, dtype=np.uint8)
    zs = [z for z in range(1, flair.shape[2] - 1) if int(brain[:, :, z].sum()) >= 100]   # mesmas fatias do treino
    for start in range(0, len(zs), batch_size):
        chunk = zs[start:start + batch_size]
        batch = []
        for z in chunk:
            fz = to_224(f[:, :, z])
            chans = [to_224(t1n[:, :, z]), fz, to_224(t2n[:, :, z])] if multimodal else [fz, fz, fz]
            batch.append(np.stack(chans))
        prob = sess.run(['probability'], {'input': np.stack(batch).astype(np.float32)})[0][:, 0]
        for p, z in zip(prob, chunk):
            m = remove_small(p >= cfg['threshold'], cfg['min_component_pixels'])   # pós-processamento em 224x224
            out[:, :, z] = resize(m.astype(np.float32), flair.shape[:2], order=0,
                                  preserve_range=True, anti_aliasing=False) > 0.5  # volta à grade original
    return out

if __name__ == '__main__':
    if len(sys.argv) < 5:
        print(__doc__ if __doc__ else 'uso: python inference_onnx.py modelo.onnx onnx_config.json flair.nii.gz saida.nii.gz [t1 t2]')
        sys.exit(1)
    onnx_path, cfg_path, flair_path, out_path = sys.argv[1:5]
    cfg = json.load(open(cfg_path))
    nii = nib.as_closest_canonical(nib.load(flair_path))
    flair = nii.get_fdata(dtype=np.float32)
    t1 = nib.as_closest_canonical(nib.load(sys.argv[5])).get_fdata(dtype=np.float32) if len(sys.argv) > 5 else None
    t2 = nib.as_closest_canonical(nib.load(sys.argv[6])).get_fdata(dtype=np.float32) if len(sys.argv) > 6 else None
    mask = segment_volume(onnx_path, cfg, flair, t1, t2)
    nib.save(nib.Nifti1Image(mask, nii.affine), out_path)
    print('Máscara salva em', out_path, '| voxels de lesão:', int(mask.sum()))
