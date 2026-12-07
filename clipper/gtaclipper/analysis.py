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


def duration_of(media):
    from .core import duration
    return duration(media)


def pcm16k(media: Path, start=0.0, dur=None) -> np.ndarray:
    cmd = [ffmpeg(), "-v", "error", "-ss", f"{start:.2f}"]
    if dur:
        cmd += ["-t", f"{dur:.2f}"]
    cmd += ["-i", str(media), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    return np.frombuffer(run(cmd), dtype=np.int16).astype(np.float32) / 32768.0


def fine_loudness(media: Path, start, dur, hz=10):
    """Volume a cada 0,1s de um trecho (para cortes rápidos e zoom no pico)."""
    sr = 8000
    a = np.frombuffer(run([ffmpeg(), "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(media), "-vn",
                           "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]), dtype=np.int16).astype(np.float32)
    step = sr // hz
    n = len(a) // step
    if not n:
        return np.zeros(0)
    return 20 * np.log10(np.sqrt((a[: n * step].reshape(n, step) ** 2).mean(axis=1)) + 1e-6)


def keep_segments(words, db, dur, max_pause=0.5, pad=0.12, hz=10):
    """Cortes rápidos: mantém fala e momentos barulhentos, remove pausas maiores que max_pause."""
    iv = [(max(0.0, w["s"] - pad), min(dur, w["e"] + pad)) for w in words if 0 <= w["s"] < dur]
    if len(db):
        loud = db > np.median(db) + 8
        iv += [(i / hz, (i + 1) / hz) for i in np.nonzero(loud)[0] if i / hz < dur]
    if not iv:
        return None
    iv.sort()
    segs = [list(iv[0])]
    for a, b in iv[1:]:
        if a - segs[-1][1] <= max_pause:
            segs[-1][1] = max(segs[-1][1], b)
        else:
            segs.append([a, b])
    segs[0][0] = 0.0  # o começo frio fica intacto
    segs = [(round(a, 2), round(b, 2)) for a, b in segs if b - a >= 0.25]
    kept = sum(b - a for a, b in segs)
    if kept < 0.6 * dur or len(segs) > 25:  # corte demais = algo errado; usa o trecho inteiro
        return None
    return segs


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
        pref = "9." if pkg == "nvidia-cudnn-cu12" else "12."  # ctranslate2 4.x: CUDA 12 + cuDNN 9
        key = lambda v: [int(x) for x in v.split(".") if x.isdigit()]
        url = None
        for ver in sorted((v for v in info["releases"] if v.startswith(pref)), key=key, reverse=True):
            url = next((f["url"] for f in info["releases"][ver] if f["filename"].endswith("win_amd64.whl")), None)
            if url:
                break
        if not url:
            raise RuntimeError(f"nenhum wheel Windows para {pkg}")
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


LAUGH = re.compile(r"\b(ha(ha)+|he(he)+|lmao+|lmfao+|laugh\w*)\b", re.I)


def shout_marks(words, db, hz, t0=0.0):
    """Marca palavras GRITADAS (volume bem acima da média do trecho) para o Sonnet 'ouvir' a intensidade."""
    if not len(db):
        return words
    base, out = float(np.median(db)), []
    for w in words:
        i = int((w["s"] - t0) * hz)
        loud = 0 <= i < len(db) and db[max(0, i - 1): i + 2].max() > base + 9
        out.append({**w, "shout": bool(loud)})
    return out


def audio_profile(db, hz=10, words=None, t0=0.0):
    """Resumo do áudio em poucos tokens: curva de energia (1 caractere/seg), picos e ritmo da fala."""
    if not len(db):
        return "(no audio)"
    per_sec = [float(db[i:i + hz].max()) for i in range(0, len(db), hz)]
    base, top = float(np.median(per_sec)), max(per_sec)
    bars = "▁▂▃▄▅▆▇█"
    curve = "".join(bars[min(7, max(0, int((v - base + 6) / 3)))] for v in per_sec)
    jumps = []
    for i in range(3, len(per_sec)):  # explosão de reação: salto forte depois de 3s mais calmos
        rise = per_sec[i] - max(per_sec[i - 3:i])
        if rise > 10:
            jumps.append(f"{i}s +{rise:.0f}dB")
    txt = f"energy per second (▁ quiet → █ max): {curve}\npeak {top - base:+.0f}dB over median"
    if jumps:
        txt += f"; sudden spikes at {', '.join(jumps[:4])}"
    if words:
        sp = [w for w in words if not w.get("event")]
        dur = max(1.0, len(per_sec))
        txt += f"; speech {len(sp) / dur:.1f} words/s"
        shouted = sum(1 for w in sp if w.get("shout"))
        if shouted:
            txt += f"; {shouted} shouted words"
        ev = [w["t"] for w in words if w.get("event")] + [w["t"] for w in sp if LAUGH.search(w["t"])]
        if ev:
            txt += f"; audio events: {', '.join(dict.fromkeys(e.strip('()[]') for e in ev))}"
    return txt


def compact(words, step=6):
    """Transcrição compacta com marca de tempo a cada ~6s (poucos tokens). GRITOS em maiúsculas, eventos entre []."""
    lines, cur, t0 = [], [], None
    for w in words:
        if t0 is None:
            t0 = w["s"]
        t = w["t"]
        if w.get("event"):
            t = f"[{t.strip('()[]')}]"
        elif w.get("shout"):
            t = t.upper()
        cur.append(t)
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
    det = cv2.FaceDetectorYN.create(str(DEFAULTS / "face_yunet.onnx"), "", (W, H), 0.8, 0.3, 50)
    boxes = []
    for f in frames:
        _, faces = det.detect(f)
        for r in faces if faces is not None else []:
            x, y, w, h = (int(v) for v in r[:4])
            if w >= 16 and h >= 16:  # lanternas/objetos do jogo dão "rostos" pequenos e de baixa confiança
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


def _face_in_region(frames, box, thr=0.45):
    """Quantos frames têm rosto dentro de uma região conhecida (pega webcam escura/iluminação ruim)."""
    import cv2
    from .core import DEFAULTS
    x, y, w, h = box
    H, W = frames[0].shape[:2]
    mx, my = int(w * 0.1), int(h * 0.1)
    x0, y0, x1, y1 = max(0, x - mx), max(0, y - my), min(W, x + w + mx), min(H, y + h + my)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return 0
    s = 320 / (x1 - x0)
    size = (320, max(16, int((y1 - y0) * s)))
    det = cv2.FaceDetectorYN.create(str(DEFAULTS / "face_yunet.onnx"), "", size, thr, 0.3, 20)
    hits = 0
    for f in frames:
        crop = cv2.resize(f[y0:y1, x0:x1], size)
        crop = cv2.convertScaleAbs(crop, alpha=1.6, beta=25)  # clareia cena escura
        _, faces = det.detect(crop)
        hits += faces is not None and len(faces) > 0
    return hits


def detect_facecam(video: Path, known=None):
    """Retorna {x,y,w,h} da webcam (pixels do vídeo original) ou None (sem webcam -> layout tela cheia).
    known: posição já confirmada antes para este streamer (usada quando a detecção direta falha)."""
    import cv2
    from .core import ffprobe
    frames = _frames(video)
    if len(frames) < 6:
        return None
    H, W = frames[0].shape[:2]
    out = run([ffprobe(), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
               "-of", "csv=p=0", str(video)]).decode().strip().split(",")
    sx, sy = int(out[0]) / W, int(out[1]) / H

    def from_known():
        if not known:
            return None
        kb = (int(known["x"] / sx), int(known["y"] / sy), int(known["w"] / sx), int(known["h"] / sy))
        if _face_in_region(frames, kb) >= max(3, len(frames) // 4):
            log.info(f"facecam: usando a posição conhecida do streamer {known}")
            return dict(known)
        return None

    grp = _cluster(_faces(frames))
    if len(grp) < max(4, int(len(frames) * 0.4)):  # webcam real aparece em quase todo frame
        return from_known()
    fx, fy, fw, fh = (int(np.median([b[i] for b in grp])) for i in range(4))
    if fw > 0.10 * W:  # rosto enorme = câmera/cutscene em tela cheia, não uma webcam sobreposta
        log.info("facecam: rosto em tela cheia (cena IRL/cutscene) -> layout tela cheia")
        return None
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
    cw = 5.0 * fh
    left = left if left is not None else max(0, int(fx + fw / 2 - cw / 2))
    right = right if right is not None else min(W, int(fx + fw / 2 + cw / 2))
    ch = (right - left) * 9 / 16
    top = top if top is not None else max(0, int(fy + fh / 2 - ch * 0.45))
    bottom = bottom if bottom is not None else min(H, int(top + ch))
    bw, bh = right - left, bottom - top
    if bw < 2 * fw or bh < 1.5 * fh or bw * bh > 0.25 * W * H or not 0.8 < bw / max(bh, 1) < 2.6:
        log.info("facecam: borda incerta, usando caixa 16:9 em volta do rosto")
        bw = min(W, int(cw))
        bh = int(bw * 9 / 16)
        left = int(min(max(0, fx + fw / 2 - bw / 2), W - bw))
        top = int(min(max(0, fy + fh / 2 - bh * 0.45), H - bh))
    if bh > bw * 0.78:  # webcam é 16:9 ou 4:3; mais alta que isso = pegou o chat embaixo
        bh = int(bw * 9 / 16)
        if not top <= fy and fy + fh <= top + bh:
            top = int(max(0, min(H - bh, fy + fh / 2 - bh * 0.45)))
    box = {"x": int(left * sx), "y": int(top * sy), "w": int(bw * sx), "h": int(bh * sy)}
    inside = _face_in_region(frames, (int(left), int(top), int(bw), int(bh)), thr=0.6)
    if inside < max(3, len(frames) // 4):  # caixa sem rosto (ex.: mapa do jogo) -> não é webcam
        log.info("facecam: caixa sem rosto confirmado, descartada")
        return from_known()
    box["confident"] = len(grp) >= 0.6 * len(frames) and inside >= len(frames) // 2
    log.info(f"facecam detectada: {box}")
    return box
