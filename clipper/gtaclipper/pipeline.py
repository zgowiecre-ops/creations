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


def select_clips(streamer_name, windows, n=None):
    """1 chamada ao Sonnet por VOD, com ~12 trechos compactos (alguns milhares de tokens)."""
    c = CFG["clip"]
    n = n or c["per_vod"]
    system = _prompt().format(streamer=streamer_name, n=n, min=c["min_sec"], max=c["max_sec"])
    system += "\n\nPlaybook (proven patterns, follow them):\n" + (HOME / "insights.txt").read_text(encoding="utf-8")[:3000]
    body = "\n\n".join(f"### SEGMENT {i + 1}\n{analysis.compact(w)}" for i, w in enumerate(windows) if w)
    data = ai.ask_claude(system, body, ai.CLIP_SCHEMA)
    out = []
    for x in data.get("clips", []):
        s, e = float(x["start"]), float(x["end"])
        e = min(max(e, s + c["min_sec"]), s + c["max_sec"])
        out.append({**x, "start": s, "end": e, "score": float(x.get("score", 0))})
    return sorted(out, key=lambda x: -x["score"])[:n]


JUDGE_SYSTEM = """You are a ruthless YouTube Shorts editor for a channel of English-speaking streamers playing GTA 6.
You get CANDIDATE moments. For each: 4 frames in time order, the transcript ([seconds] in the candidate's own
time base, which is also the base for start/end), and, when available, the title and view count viewers gave it
when they clipped it live (high views = the audience already proved the moment is great).

Read the AUDIO line as strongly as the images: a sudden spike after calm, shouted words, screams or laughter
usually mark the payoff - place the cut so it ends right after it. Flat energy with calm talk = reject.

Pick at most {n}. Only pick what a STRANGER who has never heard of the streamer would stop scrolling for in the
first second: visual spectacle (crash, explosion, chase, ragdoll, absurd NPC, glitch), a big emotional reaction
visible on the streamer's face or in his voice, a clear setup -> payoff, or a funny line that works without context.
It must be GTA 6 (gameplay, or the streamer reacting to GTA 6) - this is a GTA 6 channel.
Reject: walking/driving/menus/loading screens with nothing happening, IRL segments unrelated to GTA, reading chat, inside jokes, low energy, moments that need
the previous hour to make sense. Be honest with the score (1-10). Return only picks scoring {min_score}+;
returning nothing is better than a weak clip.

For each pick: start/end inside the candidate range, {min}-{max}s, start ON the action or the most extreme line
(cold open), end right after the payoff. hook = on-screen text for the first 3s (max 7 words, story tease or
question, TRUE to the clip). title = max 50 chars, streamer name, one CAPS word, one emoji, no hashtags.
cta = one-word comment request for the end, e.g. "COMMENT 'JAIL' IF HE DESERVED IT".
category = ending, npc, loss, sighting, radio, rage, chaos or other. why = max 10 words."""


def _frames_jpg(src: Path, a, b, out_prefix: Path, n=4):
    """4 frames: começo, meio, PICO DE VOLUME (onde costuma estar a ação) e fim."""
    times = [a + (b - a) * f for f in (0.12, 0.4, 0.88)]
    try:
        db = analysis.fine_loudness(src, a, b - a)
        if len(db):
            times.insert(2, a + float(db.argmax()) / 10)
    except Exception:
        times.insert(2, a + (b - a) * 0.65)
    paths = []
    for k, t in enumerate(sorted(times)):
        p = out_prefix.with_name(f"{out_prefix.name}_{k}.jpg")
        run([ffmpeg(), "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
             "-vf", "scale=384:-2,format=yuvj420p", "-q:v", "6", str(p)])
        paths.append(p)
    return paths


def judge(streamer_name, cands, work: Path):
    """O Sonnet VÊ os candidatos (4 frames cada) + lê a fala + views do público e escolhe só o que impressiona."""
    c = CFG["clip"]
    system = JUDGE_SYSTEM.format(n=c["per_vod"], min=c["min_sec"], max=c["max_sec"], min_score=c["min_score"])
    system += "\n\nPlaybook (proven patterns):\n" + (HOME / "insights.txt").read_text(encoding="utf-8")[:2500]
    blocks = [{"type": "text", "text": f"Streamer: {streamer_name}. {len(cands)} candidates follow."}]
    for i, cd in enumerate(cands):
        meta = f"CANDIDATE {i} | range {cd['a']:.0f}-{cd['b']:.0f}s"
        if cd.get("views") is not None:
            meta += f" | viewer clip title: \"{cd.get('title', '')}\" | {cd['views']:,} views (rank {cd['rank']} of {len(cands)})"
        blocks.append({"type": "text", "text": meta})
        for p in _frames_jpg(cd["file"], cd["a"] - cd["s0"], cd["b"] - cd["s0"], work / f"f{i}"):
            blocks.append(ai.image_block(p))
        db = analysis.fine_loudness(cd["file"], cd["a"] - cd["s0"], cd["b"] - cd["a"])
        ws = analysis.shout_marks([w for w in cd["words"] if cd["a"] <= w["s"] < cd["b"]], db, 10, cd["a"])
        rel = [{**w, "s": w["s"] - cd["a"], "e": w["e"] - cd["a"]} for w in ws]
        tr = analysis.compact(ws, step=4)
        blocks.append({"type": "text", "text": "Audio: " + analysis.audio_profile(db, 10, rel) +
                       "\nTranscript (SHOUTED words in caps, [sound events]):\n" + (tr or "(no speech)")})
    data = ai.ask_claude(system, blocks, ai.JUDGE_SCHEMA)
    picks = []
    for x in data.get("picks", []):
        i = int(x["candidate"])
        if not 0 <= i < len(cands) or float(x["score"]) < c["min_score"]:
            continue
        cd = cands[i]
        s_, e_ = max(cd["a"], float(x["start"])), min(cd["b"], float(x["end"]))
        if e_ - s_ < c["min_sec"] * 0.6:
            s_, e_ = cd["a"], min(cd["b"], cd["a"] + c["max_sec"])
        picks.append((cd, {**x, "start": s_, "end": min(e_, s_ + c["max_sec"]), "score": float(x["score"]),
                           "description": "", "tags": [], "source": cd.get("source", "vod")}))
    return sorted(picks, key=lambda p: -p[1]["score"])[: c["per_vod"]]


def _similar(a, b):
    wa, wb = {w["t"].lower().strip(".,!?") for w in a}, {w["t"].lower().strip(".,!?") for w in b}
    return len(wa) > 5 and len(wa & wb) / max(1, min(len(wa), len(wb))) > 0.6


def _transcribe_candidate(f: Path, mp3: Path):
    """ElevenLabs Scribe (mais preciso + marca risada/grito) com fallback no Whisper local."""
    import os
    if os.environ.get("ELEVENLABS_API_KEY") and not ai.XI_BAD["msg"] and CFG["elevenlabs"].get("judge_candidates", True):
        try:
            run([ffmpeg(), "-y", "-v", "error", "-i", str(f), "-vn", "-ac", "1", "-b:a", "64k", str(mp3)])
            w = ai.scribe(mp3)
            mp3.unlink(missing_ok=True)
            for x in w:
                x["precise"] = True
            return w
        except Exception as e:
            log.warning(f"ElevenLabs falhou no candidato ({str(e)[:100]}); usando Whisper local")
    return analysis.transcribe_local(f)


def process_clips_job(job):
    """Twitch/Kick: parte dos clipes que o público criou (ordenados por views), e o Sonnet julga vendo os frames."""
    key = job["streamer"]
    name = CFG["streamers"][key]["name"]
    work = DIRS["work"] / job["id"]
    work.mkdir(parents=True, exist_ok=True)
    _step(f"{name}: buscando os clipes mais vistos do público")
    clips = sources.list_clips(key)[: CFG["clips_source"]["candidates"]]
    if not clips:  # sem clipes novos: volta a varrer a live mais recente
        vods = [v for v in sources.list_vods(key) if v["id"] not in set(state().get("seen_vods", []))]
        if not vods:
            raise RuntimeError("nenhum clipe nem VOD novo")
        log.info(f"{name}: sem clipes novos do público, analisando a live")
        return process_job(vods[0])
    cands = []
    for rank, cl in enumerate(clips, 1):
        _step(f"{name}: analisando clipe {rank}/{len(clips)} ({cl['views']:,} views)")
        try:
            f = sources.download_clip(cl["url"], work / f"clip_{cl['id']}.mp4")
            words = _transcribe_candidate(f, work / f"a_{cl['id']}.mp3")
            d = analysis.duration_of(f)
        except Exception as e:
            log.warning(f"clipe {cl['id']} ignorado: {str(e)[:120]}")
            continue
        if any(_similar(words, o["words"]) for o in cands):  # mesmo momento clipado por várias pessoas
            continue
        cands.append({"file": f, "s0": 0.0, "a": 0.0, "b": d, "words": words, "views": cl["views"], "rank": rank,
                      "title": cl["title"], "clip_id": cl["id"], "source": "viewer_clip"})
    _step(f"{name}: Sonnet assistindo {len(cands)} candidatos")
    picks = judge(name, cands, work)
    made = []
    for cd, clip in picks:
        try:
            made.append(make_clip(job, clip, cd["words"], work, sec=cd["file"], s0=0.0))
        except Exception as e:
            log.error(f"corte falhou: {e}")
    used = [c["clip_id"] for c in cands]
    today = dt.date.today().isoformat()
    update_state(lambda s: (s.setdefault("used_clips", []).extend(used), s.update(used_clips=s["used_clips"][-2000:]),
                            s.setdefault("last_streamer_day", {}).update({key: today})))
    shutil.rmtree(work, ignore_errors=True)
    if not made:
        log.info(f"{name}: nada impressionante o bastante hoje (o juiz rejeitou todos)")
    auto_approve(made)
    return made


def _words_for(job_words, s, e):
    return [{**w, "s": round(w["s"] - s, 2), "e": round(w["e"] - s, 2)} for w in job_words if s <= w["s"] < e]


def make_clip(job, clip, local_words, work: Path, sec=None, s0=None):
    """sec/s0: arquivo-fonte já baixado e o tempo (na base de local_words/clip) em que ele começa."""
    st = CFG["streamers"][job["streamer"]]
    if sec is None:
        s0 = max(0.0, clip["start"] - 3.0)
        sec = sources.get_section(job, s0, clip["end"] + 3.0, work / f"sec_{int(clip['start'])}.mp4")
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
        words = None if not ai.XI_BAD["msg"] else []
        pre = _words_for(local_words, clip["start"], clip["end"])
        if pre and all(w.get("precise") for w in pre):
            words = [w for w in pre if not w.get("event")]
        if not words and not ai.XI_BAD["msg"]:
            try:  # legendas precisas da ElevenLabs só no corte final (~30s de áudio)
                a = folder / "a.mp3"
                run([ffmpeg(), "-y", "-v", "error", "-ss", f"{offset:.2f}", "-t", f"{dur:.2f}", "-i", str(sec), "-vn",
                     "-ac", "1", "-b:a", "96k", str(a)])
                words = [w for w in ai.scribe(a) if not w.get("event")]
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
                "start": clip["start"], "end": clip["end"], "facecam": fc, "source": clip.get("source", "vod"), "dur": round(final, 2),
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
        an = {"starts": starts, "words": analysis.shout_marks(words, db, 1), "seconds": n}
        cache.write_text(json.dumps(an))
    w = CFG["detect"]["window_sec"]
    windows = [[x for x in an["words"] if s <= x["s"] < s + w] for s in an["starts"]]
    if not any(windows):
        raise RuntimeError("sem fala detectada nos trechos (Whisper local desligado?)")
    _step(f"{name}: Sonnet pré-selecionando pela fala")
    pre = [c for c in select_clips(name, windows, CFG["clip"]["vod_candidates"])  # descarta tempos inventados
           if any(s - 5 <= c["start"] <= s + w + 5 for s in an["starts"])]
    _step(f"{name}: localizando a webcam")
    prime_facecam(job, an["seconds"], work)
    cands = []
    for i, c in enumerate(pre):
        _step(f"{name}: baixando candidato {i + 1}/{len(pre)}")
        a, b = max(0.0, c["start"] - 8), c["end"] + 8  # folga para o juiz ajustar o corte
        try:
            sec = sources.get_section(job, a, b, work / f"sec_{int(a)}.mp4")
        except Exception as e:
            log.warning(f"trecho ignorado: {str(e)[:120]}")
            continue
        cands.append({"file": sec, "s0": a, "a": a, "b": b, "words": an["words"], "source": "vod"})
    _step(f"{name}: Sonnet assistindo {len(cands)} candidatos")
    made = []
    for cd, c in judge(name, cands, work):
        try:
            made.append(make_clip(job, c, an["words"], work, sec=cd["file"], s0=cd["s0"]))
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
    ai.XI_BAD["msg"] = None  # testa a chave de novo a cada ciclo
    try:
        ensure_ffmpeg()
        for job in jobs:
            for attempt in (1, 2):
                try:
                    (process_clips_job if job["kind"] == "clips" else process_job)(job)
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
        if ai.XI_BAD["msg"]:
            STATUS["last_error"] = ai.XI_BAD["msg"]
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
                if dt.datetime.now().weekday() in sc.get("compilation_days", [2, 6]) and _due("ranking", sc["weekly_time"]):
                    _mark("ranking")
                    from . import compilations
                    compilations.make()
                if _due("parts", sc["weekly_time"]):
                    _mark("parts")
                    from . import compilations
                    compilations.auto_next_parts()
                if _due("review", sc["weekly_time"], sc["review_weekday"]):
                    _mark("review")
                    youtube.review_week()
                    youtube.learn()
        except Exception as e:
            log.error(f"agendador: {e}")
        time.sleep(60)
