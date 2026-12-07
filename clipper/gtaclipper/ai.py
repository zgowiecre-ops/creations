"""IA externa: Claude (pela assinatura, via Claude Code CLI) e ElevenLabs."""
import glob
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import requests

from .core import CFG, IS_WIN, NO_WINDOW, log


class LLMUnavailable(RuntimeError):
    pass


# ------------------------------------------------------------------ Claude Code (assinatura)
def claude_exe():
    """Prefere o executável nativo: um .cmd passa pelo cmd.exe, que corta argumentos com quebra de linha."""
    if CFG["llm"].get("claude_path"):
        return CFG["llm"]["claude_path"]
    home = Path.home()
    native = [home / ".local/bin/claude.exe", home / ".local/bin/claude"]
    native += [Path(x) for x in glob.glob(str(home / "AppData/Local/Programs/claude*/claude.exe"))]
    for c in native:
        if c.exists():
            return str(c)
    w = shutil.which("claude")
    if w and not w.lower().endswith((".cmd", ".bat", ".ps1")):
        return w
    npm = Path(os.environ.get("APPDATA", "")) / "npm/claude.cmd"
    return w or (str(npm) if npm.exists() else None)


def _env():
    """Sem chave de API no ambiente: força o uso do login da assinatura."""
    env = dict(os.environ)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    return env


def claude_status():
    exe = claude_exe()
    if not exe:
        return {"installed": False, "loggedIn": False}
    try:
        r = subprocess.run([exe, "auth", "status", "--json"], capture_output=True, text=True, timeout=30,
                           env=_env(), creationflags=NO_WINDOW)
        d = json.loads(r.stdout or "{}")
        return {"installed": True, "loggedIn": bool(d.get("loggedIn")), "method": d.get("authMethod")}
    except Exception as e:
        return {"installed": True, "loggedIn": False, "error": str(e)}


def ask_claude(system: str, user, schema: dict, effort=None):
    """Uma chamada headless, sem ferramentas, MCP, skills nem CLAUDE.md -> mínimo de tokens.
    user: texto, ou lista de blocos [{"type":"text",...}, {"type":"image",...}] (o Sonnet vê as imagens)."""
    exe = claude_exe()
    if not exe:
        raise LLMUnavailable("Claude Code não instalado")
    c = CFG["llm"]
    vision = not isinstance(user, str)
    cmd = [exe, "-p", "--model", c["model"], "--effort", effort or c["effort"],
           "--json-schema", json.dumps(schema), "--tools", "", "--strict-mcp-config",
           "--setting-sources", "project", "--disable-slash-commands", "--no-session-persistence",
           "--system-prompt-file", "SYSTEM.txt"]
    if vision:
        cmd += ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": user}}) + "\n"
    else:
        cmd += ["--output-format", "json"]
        stdin = user
    with tempfile.TemporaryDirectory() as cwd:  # pasta vazia: nada de CLAUDE.md/configs de projeto
        Path(cwd, "SYSTEM.txt").write_text(system, encoding="utf-8")
        try:
            r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8", cwd=cwd,
                               env=_env(), timeout=c["timeout_sec"], creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise LLMUnavailable("Claude demorou demais")
    out = None
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("type") == "result" or not vision:
            out = d
            break
    if out is None:
        raise LLMUnavailable(f"resposta inválida do Claude: {(r.stderr or r.stdout or '')[-500:]}")
    if out.get("is_error") or out.get("subtype") not in (None, "success"):
        raise LLMUnavailable(f"Claude recusou/limite: {str(out.get('result'))[:300]}")
    usage = out.get("usage") or {}
    tin = sum(usage.get(k, 0) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    log.info(f"Claude ok: {tin} tokens entrada, {usage.get('output_tokens', '?')} saída")
    data = out.get("structured_output")
    if data is None:
        txt = out.get("result") or ""
        i, j = txt.find("{"), txt.rfind("}")
        data = json.loads(txt[i:j + 1])
    return data


def image_block(jpg: Path):
    import base64
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(Path(jpg).read_bytes()).decode()}}


JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"picks": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "candidate": {"type": "integer"}, "start": {"type": "number"}, "end": {"type": "number"},
            "hook": {"type": "string"}, "title": {"type": "string"}, "cta": {"type": "string"},
            "category": {"type": "string"}, "score": {"type": "number"}, "why": {"type": "string"}},
        "required": ["candidate", "start", "end", "hook", "title", "score", "why"]}}},
    "required": ["picks"],
}


CLIP_SCHEMA = {
    "type": "object",
    "properties": {"clips": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "start": {"type": "number"}, "end": {"type": "number"},
            "hook": {"type": "string"}, "narration": {"type": "string"},
            "title": {"type": "string"}, "description": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "score": {"type": "number"}, "category": {"type": "string"}, "cta": {"type": "string"}, "why": {"type": "string"}},
        "required": ["start", "end", "hook", "title", "description", "tags", "score", "why"]}}},
    "required": ["clips"],
}


# ------------------------------------------------------------------ ElevenLabs
def _xi():
    k = os.environ.get("ELEVENLABS_API_KEY")
    if not k:
        raise RuntimeError("ELEVENLABS_API_KEY não configurada")
    return {"xi-api-key": k}


XI_BAD = {"msg": None}


def scribe(audio: Path, offset=0.0):
    """Transcrição precisa (palavra a palavra) só dos cortes finais."""
    e = CFG["elevenlabs"]
    with open(audio, "rb") as f:
        r = requests.post("https://api.elevenlabs.io/v1/speech-to-text", headers=_xi(),
                          data={"model_id": e["stt_model"], "language_code": e["language"],
                                "timestamps_granularity": "word", "tag_audio_events": "true"},
                          files={"file": f}, timeout=600)
    if r.status_code in (401, 403):
        XI_BAD["msg"] = f"ElevenLabs recusou a chave ({r.status_code}): confira a chave nas Configurações"
        raise RuntimeError(XI_BAD["msg"])
    r.raise_for_status()
    return [{"t": w["text"], "s": round(w["start"] + offset, 2), "e": round(w["end"] + offset, 2),
             **({"event": True} if w.get("type") == "audio_event" else {})}
            for w in r.json().get("words", []) if w.get("type") in ("word", "audio_event")]


def tts(text, out: Path):
    e = CFG["elevenlabs"]
    r = requests.post(f"https://api.elevenlabs.io/v1/text-to-speech/{e['voice_id']}", headers=_xi(),
                      json={"text": text, "model_id": e["tts_model"]}, timeout=120)
    r.raise_for_status()
    out.write_bytes(r.content)
