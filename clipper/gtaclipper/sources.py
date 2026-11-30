"""De onde vêm os VODs: canais (yt-dlp), links colados no painel e arquivos na pasta inbox."""
import re
import time
from pathlib import Path

from .core import CFG, DIRS, ffmpeg, log, run, state


def _ydl(extra=None):
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "noprogress": True,
            "ffmpeg_location": str(Path(ffmpeg()).parent) if Path(ffmpeg()).is_absolute() else None,
            "concurrent_fragment_downloads": 8, "retries": 5, "fragment_retries": 10}
    opts.update(extra or {})
    return yt_dlp.YoutubeDL({k: v for k, v in opts.items() if v is not None})


def streamer_for_url(url):
    u = url.lower()
    for key, s in CFG["streamers"].items():
        ch = s.get("channel", "").lower()
        m = re.search(r"(twitch\.tv|kick\.com|youtube\.com)/@?([\w-]+)", ch)
        if m and m.group(2).lower() in u:
            return key
    return None


def list_vods(key, limit=4):
    """VODs recentes e já encerrados de um canal."""
    s = CFG["streamers"][key]
    d = CFG["discover"]
    with _ydl({"extract_flat": True, "playlistend": limit, "skip_download": True}) as y:
        info = y.extract_info(s["channel"], download=False)
    out = []
    for e in info.get("entries") or []:
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        dur = e.get("duration") or 0
        if dur and dur < d["min_vod_minutes"] * 60:
            continue
        ts = e.get("timestamp")
        if ts and time.time() - ts > d["max_vod_age_days"] * 86400:
            continue
        url = (e.get("url") or "").split("#")[0]
        if not url:
            continue
        gta = bool(re.search(d["gta_title_regex"], e.get("title") or "", re.I))
        if d["require_gta_title"] and not gta:
            continue
        out.append({"id": f"{key}_{e.get('id')}", "kind": "url", "src": url, "streamer": key,
                    "title": e.get("title") or "", "gta": gta, "duration": dur})
    return out


def pick_today(n):
    """Escolhe os próximos VODs: streamer há mais tempo sem corte, ponderado pela prioridade."""
    import datetime as dt
    st = state()
    seen = set(st.get("seen_vods", []))
    last = st.get("last_streamer_day", {})
    today = dt.date.today()

    def due(k):  # dias sem corte / prioridade: prioridade 1 volta a cada ~1-2 dias, a 3 a cada ~3x mais
        d = (today - dt.date.fromisoformat(last[k])).days if k in last else 99
        return d / CFG["streamers"][k].get("priority", 3)

    order = sorted(CFG["streamers"], key=due, reverse=True)
    jobs = []
    for key in order:
        if len(jobs) >= n:
            break
        try:
            vods = [v for v in list_vods(key) if v["id"] not in seen]
        except Exception as e:
            log.warning(f"não consegui listar VODs de {key}: {str(e)[:200]}")
            continue
        vods.sort(key=lambda v: (not v["gta"]))
        if vods:
            jobs.append(vods[0])
    return jobs


def inbox_jobs():
    """Arquivos .mp4/.mkv completos na pasta inbox (tamanho estável há 1 min)."""
    jobs = []
    for f in sorted(DIRS["inbox"].iterdir()):
        if f.suffix.lower() not in (".mp4", ".mkv", ".ts", ".flv") or time.time() - f.stat().st_mtime < 60:
            continue
        key = f.stem.split("__")[0].lower()
        if key not in CFG["streamers"]:
            log.warning(f"{f.name}: o nome deve começar com a chave do streamer (ex.: xqc__live.mp4)")
            continue
        jobs.append({"id": f"file_{f.stem}", "kind": "file", "src": str(f), "streamer": key, "title": f.stem})
    return jobs


def get_audio(job, work: Path) -> Path:
    """Para analisar: arquivo local -> usa direto; link -> baixa só o áudio (~10x menor que o vídeo)."""
    if job["kind"] == "file":
        return Path(job["src"])
    have = list(work.glob("audio.*"))
    if have:
        return have[0]
    log.info("baixando só o áudio do VOD...")
    with _ydl({"format": "Audio_Only/bestaudio/worst", "outtmpl": str(work / "audio.%(ext)s")}) as y:
        y.download([job["src"]])
    return next(work.glob("audio.*"))


def get_section(job, start, end, out: Path) -> Path:
    """Só o trecho do corte em 1080p (segundos de download em vez de GBs)."""
    if out.exists():
        return out
    if job["kind"] == "file":
        run([ffmpeg(), "-y", "-v", "error", "-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", job["src"],
             "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)])
        return out
    import yt_dlp.utils as u
    tmpl = str(out.with_suffix("")) + ".%(ext)s"
    with _ydl({"format": "bv*[height<=1080]+ba/b[height<=1080]/b", "outtmpl": tmpl, "merge_output_format": "mp4",
               "download_ranges": u.download_range_func([], [(start, end)])}) as y:
        y.download([job["src"]])
    got = next(out.parent.glob(out.stem + ".*"))
    if got != out:
        got.rename(out)
    return out
