"""Modo Compilados: rankings temáticos com título fixo, lista 1..N persistente, variações e séries Part N.

Formato tirado de 8 compilados de referência (5-34M views): um tema por vídeo, título fixo em 2 linhas no topo,
lista numerada sempre visível à esquerda (cada item ganha um rótulo ao passar), revelação fora de ordem até o #1,
cada item começa no pico da reação, sem intro nem narração.
"""
import datetime as dt
import json
import math
import random
import shutil
import uuid
from pathlib import Path

from . import ai, analysis, render, sources
from .core import CFG, DIRS, HOME, ffmpeg, log, run, state, update_state, video_encoder

CACHE = HOME / "compcache"
SERIES = HOME / "series.json"

THEMES = {
    "secrets_reactions": ("Secrets", "streamer discovers an easter egg or hidden place ('no way', 'what is that')", "name of the secret"),
    "impossible_escapes": ("Escapes", "police chase, wanted stars, 'I lost them', impossible getaway", "stars or how he escaped"),
    "betrayals": ("Betrayals", "shooting a partner, stealing a friend's car or money in online", "who betrayed who"),
    "challenges_fail": ("Challenge Fails", "a challenge, retry after retry, rage when it fails", "the challenge"),
    "rage": ("Rage Moments", "screaming, slamming the desk, quitting the game", "the reason"),
    "every_time": ("Every Time", "the same action repeated: 'every time X does Y'", "which time"),
    "vs": ("Vs", "streamer A vs streamer B in the same kind of moment", "streamer name"),
    "most_viewed": ("Most Viewed Moments", "the most viewed viewer clips", "view count"),
    "first_time": ("First Reactions", "first reaction to a place, car or mission", "the thing"),
    "cops": ("Cop Encounters", "interaction with the police", "the outcome"),
    "glitches": ("Glitches", "a bug or broken physics", "the bug"),
    "wholesome": ("Emotional Moments", "ending, cutscene, crying, wholesome moment", "the moment"),
}
TITLES = [
    "Ranking GTA 6 Streamer {T}", "Top {N} {T} In GTA 6 😱", "Streamers {T} In GTA 6 Ranked 💀",
    "{S}'s Wildest {T} Ranked", "Ranking The Craziest {T} In GTA 6", "GTA 6 {T} Streamers Can't Believe 😭",
    "Top {N} GTA 6 {T} On Stream", "Rating Every {T} In GTA 6",
]
PALETTES = [("&H0000FFFF", "yellow"), ("&H00FF8C1E", "blue"), ("&H0000A5FF", "orange")]
RANK_COLORS = ["&H0000FFFF", "&H00FFFFFF", "&H0000A5FF", "&H00FF8C1E", "&H0032CD32"]  # 1 amarelo,2 branco,3 laranja,4 azul,5 verde
FORMATS = {"top3": (3, 9, 13), "top4": (4, 10, 14), "top5": (5, 10, 14), "every_time": (5, 4, 8)}  # (itens, min s, max s)

CLASSIFY_SCHEMA = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "theme": {"type": "string"}, "intensity": {"type": "number"}, "label": {"type": "string"},
    "pov": {"type": "string"}, "peak": {"type": "number"}, "end": {"type": "number"}},
    "required": ["id", "theme", "intensity", "label", "pov", "peak", "end"]}}}, "required": ["items"]}


# ------------------------------------------------------------------ séries
def series():
    return json.loads(SERIES.read_text(encoding="utf-8")) if SERIES.exists() else {}


def save_series(d):
    tmp = SERIES.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SERIES)


def record_upload(meta):
    """Chamado depois do upload: guarda o youtube_id da parte na série."""
    key = meta.get("series")
    if not key:
        return
    d = series()
    part = d.setdefault(key, {"parts": {}})["parts"].setdefault(str(meta["part"]), {})
    part.update(youtube_id=meta.get("youtube_id"), publish_at=meta.get("publish_at"))
    save_series(d)


# ------------------------------------------------------------------ candidatos
def _cache_get(cid):
    f = CACHE / f"{cid}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def gather(per_streamer=8):
    """Clipes do público (Twitch/Kick) baixados, transcritos e com leitura de áudio; cache por clipe."""
    from .pipeline import _transcribe_candidate
    CACHE.mkdir(exist_ok=True)
    out = []
    for key, st in CFG["streamers"].items():
        if not sources.clips_url(key):
            continue
        try:
            clips = sources.list_clips(key, skip_used=False)[:per_streamer]
        except Exception as e:
            log.warning(f"compilados: sem clipes de {key} ({str(e)[:100]})")
            continue
        for cl in clips:
            cid = f"{key}_{cl['id']}"
            c = _cache_get(cid)
            if c and Path(c["file"]).exists():
                c["views"] = max(c["views"], cl["views"])
                out.append(c)
                continue
            try:
                f = sources.download_clip(cl["url"], CACHE / f"{cid}.mp4")
                words = _transcribe_candidate(f, CACHE / f"{cid}.mp3")
                db = analysis.fine_loudness(f, 0, analysis.duration_of(f))
                words = analysis.shout_marks(words, db, 10)
                c = {"id": cid, "streamer": key, "name": st["name"], "file": str(f), "dur": analysis.duration_of(f),
                     "views": cl["views"], "title": cl["title"], "words": words, "created": dt.date.today().isoformat(),
                     "audio": analysis.audio_profile(db, 10, words)}
                (CACHE / f"{cid}.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
                out.append(c)
            except Exception as e:
                log.warning(f"compilados: clipe {cid} ignorado ({str(e)[:100]})")
    return out


def classify(cands):
    """Claude em LOTE (só texto, esforço baixo): tema, intensidade, rótulo, POV, pico e fim. Cache por clipe."""
    todo = [c for c in cands if "theme" not in c]
    for i in range(0, len(todo), 25):
        batch = todo[i:i + 25]
        themes = "\n".join(f"- {k}: {v[1]} (label: {v[2]})" for k, v in THEMES.items())
        system = ("Classify GTA 6 streamer clips for themed ranking compilations. For each clip pick the best theme "
                  f"from:\n{themes}\nintensity 0-10 (how strong the reaction/spectacle is for a stranger), label = "
                  "1-2 words for the on-screen list (e.g. 'Tag', 'Jamal Scared', 'Bank Heist'), pov = short meme caption "
                  "max 6 words (e.g. 'POV: the cops gave up'), peak = second where the reaction peaks, end = second "
                  "right after the payoff. Not GTA 6 -> intensity 0. JSON only.")
        body = "\n\n".join(f"ID {c['id']} | {c['name']} | viewer title \"{c['title']}\" | {c['views']:,} views | {c['dur']:.0f}s\n"
                           f"Audio: {c['audio']}\nTranscript:\n{analysis.compact(c['words'], 4) or '(no speech)'}" for c in batch)
        try:
            res = ai.ask_claude(system, body, CLASSIFY_SCHEMA, effort="low")
        except Exception as e:
            log.warning(f"compilados: classificação falhou ({str(e)[:120]})")
            continue
        by = {x["id"]: x for x in res.get("items", [])}
        for c in batch:
            x = by.get(c["id"])
            if not x or x["theme"] not in THEMES:
                continue
            c.update(theme=x["theme"], intensity=float(x["intensity"]), label=x["label"][:22], pov=x["pov"][:40],
                     peak=max(0.0, min(c["dur"] - 2, float(x["peak"]))), end=max(1.0, min(c["dur"], float(x["end"]))))
            (CACHE / f"{c['id']}.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    return [c for c in cands if "theme" in c]


# ------------------------------------------------------------------ escolha + variações
def _blocked(c, series_key):
    used = state().get("comp_clip_used", {})
    ser = series().get(series_key, {})
    if c["id"] in ser.get("clip_ids", []):
        return True  # nunca repete dentro da série
    last = used.get(c["id"])
    return bool(last and (dt.date.today() - dt.date.fromisoformat(last)).days < 14)


def plan(cands, theme=None, scope=None, part_of=None):
    rnd = random.Random()
    strong = [c for c in cands if c.get("intensity", 0) >= 6]
    recent = state().get("comp_theme_last", {})
    themes = [theme] if theme else sorted(
        THEMES, key=lambda t: -(len(strong) / 4 if t == "most_viewed" else sum(1 for c in strong if c["theme"] == t)))
    for t in themes:
        if not theme and t in recent and (dt.date.today() - dt.date.fromisoformat(recent[t])).days < 3:
            continue
        pool = [c for c in strong if c["theme"] == t] if t != "most_viewed" else sorted(strong, key=lambda c: -c["views"])
        scopes = [scope] if scope else ["all", "priority1"] + sorted({c["streamer"] for c in pool})
        rnd.shuffle(scopes) if not scope else None
        for sc in scopes:
            if sc == "all":
                sel = pool
            elif sc == "priority1":
                sel = [c for c in pool if CFG["streamers"][c["streamer"]].get("priority") == 1]
            else:
                sel = [c for c in pool if c["streamer"] == sc]
            skey = f"{t}:{sc}"
            sel = [c for c in sel if not _blocked(c, skey)]
            fmt = "every_time" if t == "every_time" else None
            if not fmt:
                for f in ("top5", "top4", "top3"):
                    if len(sel) >= FORMATS[f][0] and (rnd.random() < 0.5 or f == "top3"):
                        fmt = f
                        break
            if not fmt or len(sel) < max(3, FORMATS[fmt][0] - (2 if fmt == "every_time" else 0)):
                continue
            n = min(FORMATS[fmt][0], len(sel))
            sel = sorted(sel, key=lambda c: -(c["intensity"] * 2 + math.log10(c["views"] + 10)))[:n]
            order = "out_of_order" if rnd.random() < 0.6 else rnd.choice(["desc", "worst_last"])
            return {"theme": t, "scope": sc, "series": skey, "format": fmt, "items": sel, "order": order,
                    "title_tpl": rnd.choice(TITLES), "palette": rnd.choice(PALETTES)}
    return None


def _play_order(n, order):
    ranks = list(range(1, n + 1))  # 1 = melhor
    if order == "desc":
        return ranks[::-1]
    if order == "worst_last":
        return ranks
    rest = ranks[1:]
    random.shuffle(rest)
    return rest + [1]  # fora de ordem, o #1 sempre no fim


# ------------------------------------------------------------------ render
def _ass_head(W, H, font):
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Title,{font},84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,2,8,40,40,0,1
Style: List,{font},58,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,7,0,0,0,1
Style: Pov,{font},56,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,5,40,40,0,1
Style: Cap,{font},76,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,3,5,50,50,0,1
Style: Badge,{font},46,&H00000000,&H00000000,&H0000FFFF,&H0000FFFF,-1,0,0,0,100,100,0,0,3,10,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _title_lines(title_text, color):
    """2 linhas, 1-2 palavras-chave do tema coloridas."""
    words = title_text.upper().replace("😱", "").replace("💀", "").replace("😭", "").split()
    half = (len(words) + 1) // 2
    hl = set(words[-2:]) if len(words) > 2 else set(words[-1:])
    paint = lambda ws: " ".join(f"{{\\c{color}}}{w}{{\\c&H00FFFFFF&}}" if w in hl else w for w in ws)
    return paint(words[:half]) + "\\N" + paint(words[half:])


def build(plan_, folder: Path, part=1):
    r = CFG["render"]
    W, H = r["width"], r["height"]
    t = render._t
    fmt = plan_["format"]
    _, smin, smax = FORMATS[fmt]
    items = plan_["items"]
    n = len(items)
    ranks = _play_order(n, plan_["order"]) if fmt != "every_time" else list(range(n, 0, -1))
    by_rank = {i + 1: c for i, c in enumerate(items)}  # items já ordenados do melhor ao pior
    seq = [by_rank[k] for k in ranks]
    tname = THEMES[plan_["theme"]][0]
    color = plan_["palette"][0]
    title = plan_["title_tpl"].format(T=tname, N=n, S=seq[0]["name"])
    show_title = "Ranking GTA 6 Streamer " + tname if fmt != "every_time" else f"Every Time Streamers {tname}"
    # trechos: começa 0,4s antes do pico, termina no fim do payoff
    segs = []
    for c in seq:
        a = max(0.0, c["peak"] - 0.4)
        b = min(c["dur"], max(c["end"], a + smin))
        b = min(b, a + smax)
        segs.append((c, a, b))
    total = sum(b - a for _, a, b in segs)
    ev = [f"Dialogue: 3,{t(0)},{t(total)},Title,,0,0,40,,{_title_lines(show_title, color)}"]
    if part > 1:
        ev.append(f"Dialogue: 4,{t(0)},{t(total)},Badge,,0,0,0,,{{\\pos({W - 140},{int(H * 0.165)})}}PART {part}")
    list_y0, step = int(H * 0.20), int(H * 0.25 / max(n, 4))
    clock = 0.0
    starts = {}
    for i, (c, a, b) in enumerate(segs):
        starts[ranks[i] if fmt != "every_time" else i + 1] = (clock, c)
        clock += b - a
    for k in range(1, n + 1):  # lista sempre visível; rótulo aparece quando o item toca
        num = k if fmt != "every_time" else k
        col = RANK_COLORS[(k - 1) % 5]
        y = list_y0 + (k - 1) * step
        st, c = starts[k]
        head = f"{{\\pos({int(W * 0.05)},{y})}}{{\\c{col}}}{num if fmt != 'every_time' else 'x' + str(num)}."
        ev.append(f"Dialogue: 2,{t(0)},{t(st)},List,,0,0,0,,{head}")
        ev.append(f"Dialogue: 2,{t(st)},{t(total)},List,,0,0,0,,{head}{{\\c&H00FFFFFF&}} {render._esc(c['label'])}")
    game_top = (H - W * 9 // 16) // 2
    clock = 0.0
    for c, a, b in segs:
        ev.append(f"Dialogue: 1,{t(clock)},{t(clock + b - a)},Pov,,0,0,0,,{{\\pos({W // 2},{H - game_top + 70})}}{render._esc(c['pov'])}")
        ws = sorted([w for w in c["words"] if a <= w["s"] < b and not w.get("event")], key=lambda w: w["s"])
        for j in range(0, len(ws), 3):
            grp = ws[j:j + 3]
            s0 = clock + grp[0]["s"] - a
            e0 = clock + (ws[j + 3]["s"] - a if j + 3 < len(ws) else min(b - a, grp[-1]["e"] - a + 0.2))
            txt = " ".join(render._esc(w["t"]).upper() for w in grp)
            if e0 > s0:
                ev.append(f"Dialogue: 1,{t(s0)},{t(e0)},Cap,,0,0,0,,{{\\pos({W // 2},{int(H * 0.82)})}}{txt}")
        clock += b - a
    (folder / "subs.ass").write_text(_ass_head(W, H, r["font"]) + "\n".join(ev) + "\n", encoding="utf-8")
    # vídeo: cada item = fundo desfocado do próprio clipe + jogo 16:9 no centro; corte seco entre itens
    inputs, fc, cat = [], "", ""
    for i, (c, a, b) in enumerate(segs):
        inputs += ["-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", c["file"]]
        fc += (f"[{i}:v]fps=30,split[x{i}][y{i}];[x{i}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
               f"boxblur=28:3,eq=brightness=-0.2[bg{i}];[y{i}]scale={W}:-2[fg{i}];"
               f"[bg{i}][fg{i}]overlay=0:(H-h)/2,setsar=1[v{i}];[{i}:a]aresample=48000,asetpts=PTS-STARTPTS[a{i}];")
        cat += f"[v{i}][a{i}]"
    fc += cat + f"concat=n={len(segs)}:v=1:a=1[vc][ac];[vc]ass=subs.ass[v];[ac]loudnorm=I=-14:TP=-1.5[aout]"
    enc, enc_args = video_encoder()
    run([ffmpeg(), "-y", "-v", "error", *inputs, "-filter_complex", fc, "-map", "[v]", "-map", "[aout]",
         "-c:v", enc, *enc_args, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
         "clip.mp4"], cwd=folder)
    run([ffmpeg(), "-y", "-v", "error", "-ss", "0.5", "-i", "clip.mp4", "-frames:v", "1", "-vf", "scale=360:-2,format=yuvj420p",
         "thumb.jpg"], cwd=folder)
    shutil.copy(folder / "thumb.jpg", folder / "cover.jpg")
    return title, total, seq


def make(theme=None, scope=None, series_key=None):
    """Gera um compilado temático (pendente para aprovação). series_key = continuar uma série (Part N+1)."""
    if series_key:
        theme, scope = series_key.split(":", 1)
    cands = classify(gather())
    p = plan(cands, theme, scope)
    if not p:
        log.info("compilados: poucos clipes fortes novos para um compilado agora")
        return None
    ser = series().get(p["series"], {})
    part = (max(int(k) for k in ser.get("parts", {"0": 0})) + 1) if (series_key and ser.get("parts")) else 1
    cid = f"{dt.date.today():%Y%m%d}_comp_{uuid.uuid4().hex[:6]}"
    folder = DIRS["output"] / cid
    folder.mkdir(parents=True)
    try:
        title, total, seq = build(p, folder, part)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    if part > 1:
        title = f"{title} (Part {part})"
    names = ", ".join(dict.fromkeys(c["name"] for c in seq))
    desc = f"Clips from {names} - all credit to them, go support them!"
    p1 = ser.get("parts", {}).get("1", {}).get("youtube_id")
    if part > 1 and p1:
        desc = f"Part 1: https://youtube.com/shorts/{p1}\n\n" + desc
    meta = {"id": cid, "streamer": names, "key": "ranking", "status": "pending", "compilation": True,
            "series": p["series"], "part": part, "theme": p["theme"], "format": p["format"], "order": p["order"],
            "clip_ids": [c["id"] for c in seq], "title": title[:95], "hook": THEMES[p["theme"]][0], "why":
            f"compilado {p['format']} · {p['theme']} · {p['scope']}", "score": 9.5, "dur": round(total, 2),
            "description": desc, "tags": [], "created": dt.datetime.now().isoformat(timespec="minutes")}
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    d = series()
    s = d.setdefault(p["series"], {"theme": p["theme"], "scope": p["scope"], "parts": {}, "clip_ids": []})
    s["clip_ids"] = list(dict.fromkeys(s["clip_ids"] + meta["clip_ids"]))
    s["parts"].setdefault(str(part), {})["output_id"] = cid
    save_series(d)
    today = dt.date.today().isoformat()
    update_state(lambda st: (st.setdefault("comp_theme_last", {}).update({p["theme"]: today}),
                             st.setdefault("comp_clip_used", {}).update({i: today for i in meta["clip_ids"]})))
    log.info(f"compilado pronto: {meta['title']} ({p['format']}, {len(seq)} itens, {total:.0f}s)")
    return meta


def auto_next_parts():
    """Cria a próxima parte quando a anterior fez >= 2x a mediana de views do canal em 48h."""
    from . import youtube
    d = series()
    metas = [json.loads(f.read_text(encoding="utf-8")) for f in DIRS["output"].glob("*/meta.json")]
    ids = [m["youtube_id"] for m in metas if m.get("youtube_id")]
    if len(ids) < 3:
        return
    try:
        stats = {v["id"]: int(v["statistics"].get("viewCount", 0)) for c in youtube._chunks(ids)
                 for v in youtube._get("videos", part="statistics", id=",".join(c))}
    except Exception as e:
        log.warning(f"Part N: sem estatísticas ({str(e)[:100]})")
        return
    med = sorted(stats.values())[len(stats) // 2]
    now = dt.datetime.now(dt.timezone.utc)
    for key, s in d.items():
        parts = s.get("parts", {})
        last = max(parts, key=int) if parts else None
        lp = parts.get(last, {}) if last else {}
        if not lp.get("youtube_id") or lp.get("next_made") or not lp.get("publish_at"):
            continue
        age = now - dt.datetime.fromisoformat(lp["publish_at"]).astimezone(dt.timezone.utc)
        if age >= dt.timedelta(hours=48) and stats.get(lp["youtube_id"], 0) >= 2 * max(med, 1):
            lp["next_made"] = True
            save_series(d)
            log.info(f"Part N: {key} parte {last} passou de 2x a mediana, gerando a próxima")
            make(series_key=key)
