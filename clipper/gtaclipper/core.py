"""Paths, config, state, logging and the ffmpeg toolchain."""
import collections
import copy
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import requests
import yaml

FROZEN = getattr(sys, "frozen", False)
PKG = Path(__file__).resolve().parent
DEFAULTS = PKG / "defaults"
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW: no console flashing

if os.environ.get("GTACLIPPER_HOME"):
    HOME = Path(os.environ["GTACLIPPER_HOME"])
elif FROZEN:
    HOME = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "GTAClipper"
else:
    HOME = PKG.parent / "data"
HOME.mkdir(parents=True, exist_ok=True)
APP_DIR = Path(sys.executable).parent if FROZEN else PKG.parent
BIN = APP_DIR / "bin" if FROZEN else HOME / "bin"

DIRS = {k: HOME / k for k in ("inbox", "work", "output", "done", "models", "logs", "cuda")}
for _d in DIRS.values():
    _d.mkdir(exist_ok=True)

# --- janelas sem console (exe --windowed): streams nulos quebram libs que escrevem no stderr
if sys.stdout is None or sys.stderr is None:
    _sink = open(DIRS["logs"] / "stdout.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _sink
    sys.stderr = sys.stderr or _sink

# --- logging: arquivo + buffer em memória para o painel
LOG_BUFFER = collections.deque(maxlen=400)


class _BufHandler(logging.Handler):
    def emit(self, rec):
        LOG_BUFFER.append(self.format(rec))


log = logging.getLogger("gtaclipper")
if not log.handlers:
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%d/%m %H:%M:%S")
    for h in (logging.FileHandler(DIRS["logs"] / "app.log", encoding="utf-8"), _BufHandler(), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        log.addHandler(h)


# --- config: defaults do pacote + overrides do usuário (chaves novas aparecem sozinhas)
def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "streamers":
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


CONFIG_FILE = HOME / "config.yaml"
ENV_FILE = HOME / ".env"
STATE_FILE = HOME / "state.json"
_lock = threading.RLock()


def _first_run():
    if not CONFIG_FILE.exists():  # só os overrides do usuário; o resto segue os padrões (que melhoram a cada versão)
        base = yaml.safe_load((DEFAULTS / "config.yaml").read_text(encoding="utf-8"))
        CONFIG_FILE.write_text("# Seus ajustes. Copie para cá só o que quiser mudar dos padrões.\n" +
                               yaml.safe_dump({"streamers": base["streamers"]}, allow_unicode=True, sort_keys=False, width=200),
                               encoding="utf-8")
    if not (HOME / "insights.txt").exists():
        shutil.copy(DEFAULTS / "insights.txt", HOME / "insights.txt")


_first_run()


def load_config():
    base = yaml.safe_load((DEFAULTS / "config.yaml").read_text(encoding="utf-8"))
    user = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    return _merge(base, user)


CFG = load_config()


def reload_config():
    CFG.clear()
    CFG.update(load_config())


def save_streamers(text):
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or not data:
        raise ValueError("lista de streamers vazia ou inválida")
    user = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    user["streamers"] = data
    CONFIG_FILE.write_text(yaml.safe_dump(user, allow_unicode=True, sort_keys=False), encoding="utf-8")
    reload_config()


# --- segredos (.env)
def load_env():
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ[k.strip()] = v.strip()


def save_env(**kv):
    cur = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                cur[k.strip()] = v.strip()
    for k, v in kv.items():
        if v:
            cur[k] = v.strip()
            os.environ[k] = v.strip()
    ENV_FILE.write_text("\n".join(f"{k}={v}" for k, v in cur.items()) + "\n", encoding="utf-8")


load_env()


# --- estado persistente
def state():
    with _lock:
        if STATE_FILE.exists():
            try:
                return json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {}


def update_state(fn):
    with _lock:
        s = state()
        fn(s)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
        return s


# --- ffmpeg
def _exe(name):
    return name + (".exe" if IS_WIN else "")


def find_tool(name):
    for p in (BIN / _exe(name), APP_DIR / _exe(name)):
        if p.exists():
            return str(p)
    return shutil.which(name)


FFMPEG_ZIP = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"


def ensure_ffmpeg():
    """Encontra o ffmpeg; no Windows baixa sozinho se não existir."""
    if find_tool("ffmpeg") and find_tool("ffprobe"):
        return
    if not IS_WIN:
        raise RuntimeError("ffmpeg não encontrado: instale com o gerenciador de pacotes")
    log.info("baixando ffmpeg (uma vez, ~100 MB)...")
    BIN.mkdir(parents=True, exist_ok=True)
    zpath = DIRS["work"] / "ffmpeg.zip"
    with requests.get(FFMPEG_ZIP, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(zpath, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    with zipfile.ZipFile(zpath) as z:
        for n in z.namelist():
            if n.endswith(("bin/ffmpeg.exe", "bin/ffprobe.exe")):
                (BIN / Path(n).name).write_bytes(z.read(n))
    zpath.unlink(missing_ok=True)


def ffmpeg():
    return find_tool("ffmpeg") or "ffmpeg"


def ffprobe():
    return find_tool("ffprobe") or "ffprobe"


def run(cmd, timeout=None, **kw):
    r = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NO_WINDOW, **kw)
    if r.returncode != 0:
        err = (r.stderr or b"")
        err = err.decode(errors="ignore") if isinstance(err, bytes) else err
        raise RuntimeError(f"{Path(cmd[0]).name} falhou: {err[-1500:]}")
    return r.stdout


def duration(path):
    return float(run([ffprobe(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).strip())


_ENCODERS = [
    ("h264_nvenc", ["-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "0"]),       # NVIDIA
    ("h264_qsv", ["-global_quality", "21", "-look_ahead", "0"]),                       # Intel
    ("h264_amf", ["-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22"]),  # AMD
]
_enc_cache = None


def video_encoder():
    """Usa o encoder de hardware da GPU se existir (5-10x mais rápido); senão x264."""
    global _enc_cache
    if _enc_cache:
        return _enc_cache
    pref = CFG["render"].get("encoder", "auto")
    for name, args in _ENCODERS:
        if pref not in ("auto", name):
            continue
        try:
            run([ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:d=0.2",
                 "-c:v", name, *args, "-f", "null", "-"], timeout=30)
            _enc_cache = (name, args)
            log.info(f"encoder de vídeo: {name} (GPU)")
            return _enc_cache
        except Exception:
            continue
    _enc_cache = ("libx264", ["-preset", "medium", "-crf", str(CFG["render"].get("crf", 20))])
    log.info("encoder de vídeo: libx264 (CPU)")
    return _enc_cache
