"""Pipeline: VOD -> momentos -> Sonnet escolhe -> trechos em 1080p -> facecam -> legendas -> render."""
import datetime as dt
import json
import shutil
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import ai, analysis, render, sources, youtube
from .core import CFG, DEFAULTS, DIRS, HOME, ensure_ffmpeg, log, run, ffmpeg, state, update_state

STATUS = {"running": False, "step": "parado", "last_error": None}
_run_lock = threading.Lock()


def _step(msg):
    STATUS["step"] = msg
    log.info(msg)


def _prompt():
    custom = HOME / "prompt_select.txt"
    return (custom if custom.exists() else DEFAULTS / "prompt_select.txt").read_text(encoding="utf-8")


def select_clips(streamer_name, windows):
    """1 chamada ao Sonnet por VOD, com ~12 trechos compactos (alguns milhares de tokens)."""
    c = CFG["clip"]
    system = _prompt().format(streamer=streamer_name, n=c["per_vod"], min=c["min_sec"], max=c["max_sec"])
    system += "\n\nPlaybook (proven patterns, follow them):\n" + (HOME / "insights.txt").read_text(encoding="utf-8")[:3000]
    body = "\n\n".join(f"### SEGMENT {i + 1}\n{analysis.compact(w)}" for i, w in enumerate(windows) if w)
    data = ai.ask_claude(system, body, ai.CLIP_SCHEMA)
    out = []
    for x in data.get("clips", []):
        s, e = float(x["start"]), float(x["end"])
        e = min(max(e, s + c["min_sec"]), s + c["max_sec"])
        out.append({**x, "start": s, "end": e, "score": float(x.get("score", 0))})
    return sorted(out, key=lambda x: -x["score"])[: c["per_vod"]]


def _words_for(job_words, s, e):
    return [{"t": w["t"], "s": round(w["s"] - s, 2), "e": round(w["e"] - s, 2)} for w in job_words if s <= w["s"] < e]


def make_clip(job, clip, local_words, work: Path):
    st = CFG["streamers"][job["streamer"]]
    margin = 3.0
    s0 = max(0.0, clip["start"] - margin)
    sec = sources.get_section(job, s0, clip["end"] + margin, work / f"sec_{int(clip['start'])}.mp4")
    offset, dur = clip["start"] - s0, clip["end"] - clip["start"]
    cid = f"{dt.date.today():%Y%m%d}_{job['streamer']}_{uuid.uuid4().hex[:6]}"
    folder = DIRS["output"] / cid
    folder.mkdir(parents=True)
    try:
        fc = st.get("facecam", "auto")
        if fc == "auto" or not isinstance(fc, dict):
            known = state().get("facecam_memory", {}).get(job["streamer"])
            fc = analysis.detect_facecam(sec, known)
            if fc and fc.pop("confident", False):  # lembra onde fica a webcam deste streamer
                update_state(lambda s: s.setdefault("facecam_memory", {}).update({job["streamer"]: fc}))
        words = None
        try:  # legendas precisas da ElevenLabs só no corte final (~30s de áudio)
            a = folder / "a.mp3"
            run([ffmpeg(), "-y", "-v", "error", "-ss", f"{offset:.2f}", "-t", f"{dur:.2f}", "-i", str(sec), "-vn",
                 "-ac", "1", "-b:a", "96k", str(a)])
            words = ai.scribe(a)
            a.unlink(missing_ok=True)
        except Exception as e:
            log.warning(f"ElevenLabs indisponível ({str(e)[:120]}); usando legendas do Whisper local")
        if not words:
            words = _words_for(local_words, clip["start"], clip["end"])
        if not words:
            words = [{**x, "s": x["s"] - offset, "e": x["e"] - offset} for x in analysis.transcribe_local(sec, offset, dur)]
        narr = None
        if CFG["render"]["narration"] and clip.get("narration"):
            narr = folder / "hook.mp3"
            ai.tts(clip["narration"], narr)
        segs, zoom_at = None, None
        r = CFG["render"]
        db = analysis.fine_loudness(sec, offset, dur)
        if r.get("jump_cuts", True):
            segs = analysis.keep_segments(words, db, dur, r.get("max_pause", 0.5))
        if len(db) and r.get("punch_zoom", True):
            zoom_at = render.remap(float(db.argmax()) / 10, segs)
        final = render.render(sec, offset, dur, folder, words, clip["hook"], fc, narr, segs, zoom_at,
                              cta=clip.get("cta"), title=clip["title"])
        # Shorts de história vivem do feed: descrição curta só com o crédito, sem hashtags/tags
        credit = f"Clip from {st['name']}'s stream. All credit to {st['name']} - go support them!"
        meta = {"id": cid, "streamer": st["name"], "key": job["streamer"], "vod": job.get("src"),
                "vod_title": job.get("title", ""), "status": "pending", "title": clip["title"][:95],
                "description": credit, "cta": clip.get("cta", ""),
                "tags": [],
                "hook": clip["hook"], "why": clip.get("why", ""), "score": clip["score"],
                "start": clip["start"], "end": clip["end"], "facecam": fc, "dur": round(final, 2),
                "category": clip.get("category", ""), "layout": CFG["render"]["layout"] if fc else "full",
                "created": dt.datetime.now().isoformat(timespec="minutes")}
        (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        log.info(f"corte pronto: [{clip['score']:.0f}] {meta['title']}")
        return meta
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def prime_facecam(job, seconds, work: Path):
    """Aprende onde fica a webcam do streamer com 3 amostras de 8s (antes dos cortes)."""
    key = job["streamer"]
    if isinstance(CFG["streamers"][key].get("facecam"), dict) or state().get("facecam_memory", {}).get(key):
        return
    for frac in (0.3, 0.5, 0.7):
        t = int(seconds * frac)
        try:
            sec = sources.get_section(job, t, t + 8, work / f"probe_{t}.mp4")
            fc = analysis.detect_facecam(sec)
        except Exception as e:
            log.warning(f"sonda de facecam falhou: {str(e)[:120]}")
            continue
        if fc and fc.pop("confident", False):
            update_state(lambda s: s.setdefault("facecam_memory", {}).update({key: fc}))
            log.info(f"webcam de {key} aprendida: {fc}")
            return


def process_job(job):
    key = job["streamer"]
    name = CFG["streamers"][key]["name"]
    work = DIRS["work"] / job["id"]
    work.mkdir(parents=True, exist_ok=True)
    cache = work / "analysis.json"
    _step(f"{name}: preparando áudio")
    audio = sources.get_audio(job, work)
    if cache.exists():
        an = json.loads(cache.read_text())
    else:
        _step(f"{name}: medindo volume da live")
        db = analysis.loudness(audio)
        n = len(db)
        words = []
        local = CFG["local_ai"]["whisper"]
        if local and analysis.has_gpu() and CFG["local_ai"]["full_vod_on_gpu"]:
            _step(f"{name}: transcrevendo a live inteira na GPU ({n / 3600:.1f}h)")
            words = analysis.transcribe_local(audio)
            starts = analysis.pick_windows(db, words, CFG["detect"]["llm_candidates"])
        else:
            starts = analysis.pick_windows(db, None, CFG["detect"]["local_candidates"])
            if local:
                _step(f"{name}: transcrevendo {len(starts)} trechos localmente")
                w = CFG["detect"]["window_sec"]
                for s in starts:
                    words += analysis.transcribe_local(audio, s, w)
                starts = analysis.pick_windows(db, words, CFG["detect"]["llm_candidates"])
        an = {"starts": starts, "words": words, "seconds": n}
        cache.write_text(json.dumps(an))
    w = CFG["detect"]["window_sec"]
    windows = [[x for x in an["words"] if s <= x["s"] < s + w] for s in an["starts"]]
    if not any(windows):
        raise RuntimeError("sem fala detectada nos trechos (Whisper local desligado?)")
    _step(f"{name}: Sonnet escolhendo os melhores momentos")
    clips = [c for c in select_clips(name, windows)  # descarta tempos inventados fora dos trechos
             if any(s - 5 <= c["start"] <= s + w + 5 for s in an["starts"])]
    _step(f"{name}: localizando a webcam")
    prime_facecam(job, an["seconds"], work)
    made = []
    for i, c in enumerate(clips):
        _step(f"{name}: corte {i + 1}/{len(clips)} - baixando trecho, facecam, legendas, render")
        try:
            made.append(make_clip(job, c, an["words"], work))
        except Exception as e:
            log.error(f"corte falhou: {e}")
    if job["kind"] == "file":
        shutil.move(job["src"], DIRS["done"] / Path(job["src"]).name)
    shutil.rmtree(work, ignore_errors=True)
    today = dt.date.today().isoformat()

    def mark(s):
        s.setdefault("seen_vods", []).append(job["id"])
        s["seen_vods"] = s["seen_vods"][-500:]
        s.setdefault("last_streamer_day", {})[key] = today
    update_state(mark)
    auto_approve(made)
    return made


def auto_approve(made):
    lim = CFG["youtube"].get("auto_approve_min_score", 0)
    if not lim or not youtube.yt_ready():
        return
    for m in made:
        if m["score"] >= lim:
            try:
                youtube.upload(DIRS["output"] / m["id"])
            except Exception as e:
                log.error(f"auto-aprovação falhou: {e}")


def run_jobs(jobs):
    if not _run_lock.acquire(blocking=False):
        log.info("já existe um processamento em andamento")
        return
    STATUS.update(running=True, last_error=None)
    try:
        ensure_ffmpeg()
        for job in jobs:
            for attempt in (1, 2):
                try:
                    process_job(job)
                    break
                except ai.LLMUnavailable as e:
                    STATUS["last_error"] = f"Claude: {e}"
                    log.error(f"Claude indisponível ({e}); o VOD fica na fila e tenta de novo no próximo ciclo")
                    update_state(lambda s: s.setdefault("queue", []).append(job) if job not in s.get("queue", []) else None)
                    break
                except Exception as e:
                    STATUS["last_error"] = str(e)[:300]
                    log.error(f"falha em {job['id']} (tentativa {attempt}): {e}\n{traceback.format_exc()[-800:]}")
                    if attempt == 2:  # não insiste no mesmo VOD quebrado todo dia
                        update_state(lambda s: s.setdefault("seen_vods", []).append(job["id"]))
    finally:
        STATUS.update(running=False, step="parado")
        update_state(lambda s: s.update(last_run=dt.datetime.now().isoformat(timespec="minutes")))
        _run_lock.release()


def daily_jobs():
    st = state()
    jobs = sources.inbox_jobs()
    queue = st.get("queue", [])
    update_state(lambda s: s.update(queue=[]))
    jobs += queue
    n = CFG["schedule"]["vods_per_day"]
    if CFG["discover"]["auto"] and len(jobs) < n:
        _step("procurando VODs novos nos canais")
        jobs += sources.pick_today(n - len(jobs))
    return jobs


def add_url(url, streamer=None):
    key = streamer or sources.streamer_for_url(url)
    if not key:
        raise ValueError("não reconheci o streamer pelo link; escolha na lista")
    job = {"id": f"{key}_{abs(hash(url)) % 10**10}", "kind": "url", "src": url.strip(), "streamer": key, "title": url}
    update_state(lambda s: s.setdefault("queue", []).append(job))
    return job


def run_now():
    threading.Thread(target=lambda: run_jobs(daily_jobs()), daemon=True).start()


# ------------------------------------------------------------------ compilação semanal (formato ranking)
RANK_SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}, "hook": {"type": "string"}},
               "required": ["title", "hook"]}


def make_compilation():
    """Domingo: junta os 3 melhores cortes da semana num ranking #3 -> #1 (pendente para aprovação)."""
    week = (dt.datetime.now() - dt.timedelta(days=7)).isoformat()
    metas = [m for m in (json.loads(f.read_text(encoding="utf-8")) for f in DIRS["output"].glob("*/meta.json"))
             if m.get("status") in ("pending", "scheduled") and m.get("created", "") >= week
             and not m.get("compilation") and (DIRS["output"] / m["id"] / "clip.mp4").exists()]
    metas.sort(key=lambda m: -m["score"])
    pick, seen = [], set()
    for m in metas:  # streamers diferentes primeiro, total <= 58s
        if m["streamer"] in seen and len(metas) > 3:
            continue
        if sum(x.get("dur", 30) for x in pick) + m.get("dur", 30) <= 58:
            pick.append(m)
            seen.add(m["streamer"])
        if len(pick) == 3:
            break
    if len(pick) < 3:
        log.info("compilação: menos de 3 cortes na semana, pulando")
        return None
    pick = pick[::-1]  # #3 primeiro, o melhor no final
    titles = "\n".join(f"#{3 - i}: {m['title']} ({m['streamer']})" for i, m in enumerate(pick))
    try:
        out = ai.ask_claude("Write a YouTube Shorts title (max 60 chars, ends with one emoji) and a 3-6 word ALL CAPS "
                            "on-screen hook for a ranking compilation of GTA 6 streamer moments. JSON only.", titles, RANK_SCHEMA)
    except Exception:
        out = {"title": "GTA 6's Craziest Streamer Moments This Week 😭", "hook": "RANKING THIS WEEK'S CRAZIEST MOMENTS"}
    cid = f"{dt.date.today():%Y%m%d}_ranking_{uuid.uuid4().hex[:6]}"
    folder = DIRS["output"] / cid
    folder.mkdir(parents=True)
    total = render.compile_ranked([{"path": DIRS["output"] / m["id"] / "clip.mp4", "dur": m.get("dur", 30)} for m in pick],
                                  folder, out["hook"])
    names = ", ".join(dict.fromkeys(m["streamer"] for m in pick))
    meta = {"id": cid, "streamer": names, "key": "ranking", "status": "pending", "compilation": True,
            "title": out["title"][:95], "hook": out["hook"], "why": "ranking semanal", "score": 9.5, "dur": round(total, 2),
            "description": f"Ranking the craziest GTA 6 stream moments this week. Clips from {names} - go support them!\n\n#gta6 #streamer #shorts",
            "tags": ["gta 6", "gta 6 funny moments", "streamer moments", "ranking"] + CFG["youtube"]["default_tags"],
            "created": dt.datetime.now().isoformat(timespec="minutes")}
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info(f"compilação pronta: {meta['title']}")
    return meta


# ------------------------------------------------------------------ agendador interno
def _due(tag, hhmm, weekday=None):
    now = dt.datetime.now()
    if weekday is not None and now.weekday() != weekday:
        return False
    h, m = map(int, hhmm.split(":"))
    if (now.hour, now.minute) < (h, m):
        return False
    return state().get(f"done_{tag}") != now.date().isoformat()


def _mark(tag):
    update_state(lambda s: s.update({f"done_{tag}": dt.date.today().isoformat()}))


def scheduler():
    sc = CFG["schedule"]
    while True:
        try:
            if not STATUS["running"]:
                if _due("daily", sc["daily_time"]):
                    _mark("daily")
                    run_jobs(daily_jobs())
                elif sources.inbox_jobs():  # arquivo novo na inbox: processa na hora
                    run_jobs(sources.inbox_jobs())
                if _due("research", sc["weekly_time"], sc["research_weekday"]):
                    _mark("research")
                    youtube.research()
                if _due("ranking", sc["weekly_time"], sc.get("compilation_weekday", 6)):
                    _mark("ranking")
                    make_compilation()
                if _due("review", sc["weekly_time"], sc["review_weekday"]):
                    _mark("review")
                    youtube.review_week()
                    youtube.learn()
        except Exception as e:
            log.error(f"agendador: {e}")
        time.sleep(60)
