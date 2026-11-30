"""Análise 100% local: volume, transcrição Whisper, pontuação de trechos e facecam."""
import os
import re
import subprocess
from pathlib import Path

import numpy as np

from .core import CFG, DIRS, IS_WIN, NO_WINDOW, ffmpeg, log, run

# ------------------------------------------------------------------ áudio
SR_ENV = 2000


def loudness(media: Path) -> np.ndarray:
    """dB por segundo, lido em streaming (8h de live usam poucos MB de RAM)."""
    p = subprocess.Popen([ffmpeg(), "-v", "error", "-i", str(media), "-vn", "-ac", "1", "-ar", str(SR_ENV),
                          "-f", "s16le", "-"], stdout=subprocess.PIPE, creationflags=NO_WINDOW)
    out, step = [], SR_ENV * 2 * 60
    while True:
        buf = p.stdout.read(step)
        if not buf:
            break
        a = np.frombuffer(buf[: len(buf) // 2 * 2], dtype=np.int16).astype(np.float32)
        n = len(a) // SR_ENV
        if n:
            out.append(np.sqrt((a[: n * SR_ENV].reshape(n, SR_ENV) ** 2).mean(axis=1)))
    p.wait()
    if not out:
        raise RuntimeError("áudio vazio")
    return 20 * np.log10(np.concatenate(out) + 1e-6)


def pcm16k(media: Path, start=0.0, dur=None) -> np.ndarray:
    cmd = [ffmpeg(), "-v", "error", "-ss", f"{start:.2f}"]
    if dur:
        cmd += ["-t", f"{dur:.2f}"]
    cmd += ["-i", str(media), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    return np.frombuffer(run(cmd), dtype=np.int16).astype(np.float32) / 32768.0


# ------------------------------------------------------------------ Whisper local
_model = None
_gpu = None


def _add_cuda_dirs():
    d = DIRS["cuda"]
    if IS_WIN and d.exists() and any(d.glob("*.dll")):
        os.add_dll_directory(str(d))
        os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")


def has_gpu():
    """No Windows só usa a GPU depois de instalar as DLLs CUDA (senão a lib pode derrubar o app)."""
    try:
        if IS_WIN:
            d = DIRS["cuda"]
            if not (list(d.glob("cublas64_*.dll")) and list(d.glob("cudnn64_*.dll"))):
                return False
        _add_cuda_dirs()
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


CUDA_WHEELS = ["nvidia-cublas-cu12", "nvidia-cudnn-cu12"]


def install_cuda():
    """Baixa cuBLAS + cuDNN do PyPI (pacotes oficiais da NVIDIA) e extrai só as DLLs (~1 GB)."""
    import io
    import zipfile
    import requests
    for pkg in CUDA_WHEELS:
        info = requests.get(f"https://pypi.org/pypi/{pkg}/json", timeout=60).json()
        if pkg == "nvidia-cudnn-cu12":  # ctranslate2 4.x usa cuDNN 9
            ver = max((v for v in info["releases"] if v.startswith("9.")), key=lambda v: [int(x) for x in v.split(".") if x.isdigit()])
            files = info["releases"][ver]
        else:
            files = info["urls"]
        url = next(f["url"] for f in files if f["filename"].endswith("win_amd64.whl"))
        log.info(f"GPU: baixando {pkg} ...")
        data = requests.get(url, timeout=1800).content
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for n in z.namelist():
                if n.lower().endswith(".dll"):
                    (DIRS["cuda"] / n.split("/")[-1]).write_bytes(z.read(n))
    global _model
    _model = None
    log.info("GPU ativada para o Whisper" if has_gpu() else "DLLs instaladas, mas a GPU não respondeu (driver NVIDIA atualizado?)")


def whisper():
    global _model, _gpu
    if _model is not None:
        return _model
    from faster_whisper import BatchedInferencePipeline, WhisperModel
    c = CFG["local_ai"]
    if has_gpu():
        try:
            m = WhisperModel(c["gpu_model"], device="cuda", compute_type="float16", download_root=str(DIRS["models"]))
            _model, _gpu = BatchedInferencePipeline(m), True
            log.info(f"Whisper local na GPU ({c['gpu_model']})")
            return _model
        except Exception as e:
            log.warning(f"GPU indisponível para o Whisper ({e}); usando CPU")
    m = WhisperModel(c["cpu_model"], device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4,
                     download_root=str(DIRS["models"]))
    _model, _gpu = m, False
    log.info(f"Whisper local na CPU ({c['cpu_model']})")
    return _model


def transcribe_local(media: Path, start=0.0, dur=None):
    """Palavras com tempo absoluto: [{'t','s','e'}]."""
    model = whisper()
    audio = pcm16k(media, start, dur)
    kw = dict(language="en", word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
    if _gpu:
        segs, _ = model.transcribe(audio, batch_size=16, **kw)
    else:
        segs, _ = model.transcribe(audio, beam_size=1, **kw)
    words = []
    for s in segs:
        for w in s.words or []:
            words.append({"t": w.word.strip(), "s": round(start + w.start, 2), "e": round(start + w.end, 2)})
    return words


# ------------------------------------------------------------------ pontuação
HYPE = set("""bro what no yo bruh oh god wait chat dude holy crazy insane nah stop help run yes yeah
fuck fucking shit damn wtf omg lmao lol hahaha haha ha bang bro! sheesh why how dead dying scream
cops police chase crash killed robbed lost broke million money bank""".split())


def text_score(words, n_sec):
    """Excitação por segundo vinda da fala: palavras de reação, repetições, fala rápida."""
    sc = np.zeros(n_sec, dtype=np.float32)
    prev = ""
    for w in words:
        i = int(w["s"])
        if not 0 <= i < n_sec:
            continue
        t = re.sub(r"[^a-z!?']", "", w["t"].lower())
        v = 0.25
        if t.strip("!?") in HYPE:
            v += 1.0
        if "!" in w["t"] or "?" in w["t"]:
            v += 0.5
        if t and t == prev:
            v += 0.8
        if w["t"].isupper() and len(w["t"]) > 2:
            v += 0.5
        sc[i] += v
        prev = t
    return sc


def _z(x):
    return (x - np.median(x)) / (np.std(x) + 1e-6)


def pick_windows(db, words=None, k=12):
    d = CFG["detect"]
    w = d["window_sec"]
    n = len(db)
    kern = np.ones(w) / w
    base = np.median(db)
    spikes = (db > base + 12).astype(np.float32)
    score = _z(np.convolve(db - base, kern, "same")) + _z(np.convolve(spikes, kern, "same"))
    if words:
        score = score + 1.3 * _z(np.convolve(text_score(words, n), kern, "same"))
    score[: min(n, d["skip_start_sec"])] = -1e9
    score[max(0, n - w // 2):] = -1e9
    picks = []
    for i in np.argsort(score)[::-1]:
        if len(picks) >= k or score[i] < -1e8:
            break
        if all(abs(i - j) >= d["min_gap_sec"] for j in picks):
            picks.append(int(i))
    return sorted(max(0, p - w // 2) for p in picks)


def compact(words, step=6):
    """Transcrição compacta com marca de tempo a cada ~6s (poucos tokens)."""
    lines, cur, t0 = [], [], None
    for w in words:
        if t0 is None:
            t0 = w["s"]
        cur.append(w["t"])
        if w["e"] - t0 >= step:
            lines.append(f"[{int(t0)}] {' '.join(cur)}")
            cur, t0 = [], None
    if cur:
        lines.append(f"[{int(t0)}] {' '.join(cur)}")
    return "\n".join(lines)


# ------------------------------------------------------------------ facecam
def _frames(video: Path, n=24, width=640):
    from .core import duration
    dur = duration(video)
    h = width * 9 // 16
    frames = []
    for k in range(n):
        t = dur * (k + 0.5) / n
        raw = run([ffmpeg(), "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                   "-vf", f"scale={width}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"])
        if len(raw) == width * h * 3:
            frames.append(np.frombuffer(raw, np.uint8).reshape(h, width, 3))
    return frames


def _faces(frames):
    """Rostos com o YuNet (OpenCV, roda na CPU em milissegundos; pega perfil e rosto pequeno)."""
    import cv2
    from .core import DEFAULTS
    H, W = frames[0].shape[:2]
    det = cv2.FaceDetectorYN.create(str(DEFAULTS / "face_yunet.onnx"), "", (W, H), 0.6, 0.3, 50)
    boxes = []
    for f in frames:
        _, faces = det.detect(f)
        for r in faces if faces is not None else []:
            x, y, w, h = (int(v) for v in r[:4])
            if w >= 12 and h >= 12:
                boxes.append((x, y, w, h))
    return boxes


def _cluster(boxes):
    """Maior grupo de rostos na mesma posição (o streamer na webcam fica parado)."""
    best = []
    for b in boxes:
        cx, cy = b[0] + b[2] / 2, b[1] + b[3] / 2
        grp = [o for o in boxes if abs(o[0] + o[2] / 2 - cx) < b[2] and abs(o[1] + o[3] / 2 - cy) < b[3]]
        if len(grp) > len(best):
            best = grp
    return best


def detect_facecam(video: Path):
    """Retorna {x,y,w,h} da webcam em pixels do vídeo original, ou None (sem rosto)."""
    import cv2
    from .core import ffprobe
    frames = _frames(video)
    if len(frames) < 6:
        return None
    grp = _cluster(_faces(frames))
    if len(grp) < max(3, len(frames) // 6):
        return None
    fx, fy, fw, fh = (int(np.median([b[i] for b in grp])) for i in range(4))
    H, W = frames[0].shape[:2]
    # bordas persistentes: o retângulo da webcam é uma linha fixa enquanto o jogo se mexe
    edges = np.mean([cv2.Canny(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), 60, 160) > 0 for f in frames], axis=0)
    strong = edges > 0.6
    y0, y1 = max(0, fy - fh), min(H, fy + 2 * fh)
    x0, x1 = max(0, fx - fw), min(W, fx + 2 * fw)
    col = strong[y0:y1].mean(axis=0)
    row = strong[:, x0:x1].mean(axis=1)

    def nearest(profile, start, stop, step, limit):
        for i in range(start, stop, step):
            if abs(i - start) > limit:
                break
            if profile[i] > 0.55:
                return i
        return None

    lim_x, lim_y = int(fw * 6), int(fh * 4)
    left = nearest(col, fx, -1, -1, lim_x)
    right = nearest(col, fx + fw, W, 1, lim_x)
    top = nearest(row, fy, -1, -1, lim_y)
    bottom = nearest(row, fy + fh, H, 1, lim_y)
    # sem borda visível -> usa a borda do quadro ou uma caixa 16:9 em volta do rosto
    cw = 5.0 * fh
    left = left if left is not None else max(0, int(fx + fw / 2 - cw / 2))
    right = right if right is not None else min(W, int(fx + fw / 2 + cw / 2))
    ch = (right - left) * 9 / 16
    top = top if top is not None else max(0, int(fy + fh / 2 - ch * 0.45))
    bottom = bottom if bottom is not None else min(H, int(top + ch))
    bw, bh = right - left, bottom - top
    if bw < 2 * fw or bh < 1.5 * fh or bw * bh > 0.45 * W * H or not 0.8 < bw / max(bh, 1) < 2.6:
        log.info("facecam: borda incerta, usando caixa 16:9 em volta do rosto")
        bw = min(W, int(cw))
        bh = int(bw * 9 / 16)
        left = int(min(max(0, fx + fw / 2 - bw / 2), W - bw))
        top = int(min(max(0, fy + fh / 2 - bh * 0.45), H - bh))
    out = run([ffprobe(), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
               "-of", "csv=p=0", str(video)]).decode().strip().split(",")
    sx, sy = int(out[0]) / W, int(out[1]) / H
    box = {"x": int(left * sx), "y": int(top * sy), "w": int(bw * sx), "h": int(bh * sy)}
    log.info(f"facecam detectada: {box}")
    return box
