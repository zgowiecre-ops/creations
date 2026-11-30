#!/usr/bin/env python3
"""GTA 6 Clipper - transforma VODs em Shorts com facecam + gameplay.

Comandos:
  python clipper.py frame  <vod.mp4> [--at SEG]   salva frame.png para medir a facecam
  python clipper.py process                       processa todos os VODs da pasta inbox
  python clipper.py review                        abre o painel de aprovação (http://localhost:8765)
  python clipper.py auth                          faz login no YouTube (uma vez)
"""
import argparse, datetime as dt, html, json, os, re, shutil, subprocess, sys, uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import numpy as np
import requests
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
P = {k: ROOT / v for k, v in CFG["paths"].items()}
for p in P.values():
    p.mkdir(exist_ok=True)
STATE = ROOT / "state.json"


def log(*a):
    print("[clipper]", *a, flush=True)


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, **kw)
    if r.returncode != 0:
        sys.stderr.write(r.stderr.decode(errors="ignore")[-3000:])
        raise RuntimeError(f"falhou: {cmd[0]}")
    return r.stdout


def duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float(out.strip())


def streamer_of(vod: Path):
    key = vod.stem.split("__")[0].lower()
    if key not in CFG["streamers"]:
        raise SystemExit(f"'{vod.name}': nome deve começar com uma chave de config.yaml (ex: xqc__vod.mp4)")
    return key, CFG["streamers"][key]


# ---------------------------------------------------------------- 1. detectar picos (grátis)
def detect(vod: Path):
    d = CFG["detect"]
    sr = 4000
    raw = run(["ffmpeg", "-v", "error", "-i", str(vod), "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"])
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    secs = len(a) // sr
    rms = np.sqrt((a[: secs * sr].reshape(secs, sr) ** 2).mean(axis=1)) + 1e-6
    db = 20 * np.log10(rms)
    # excitação = volume médio da janela + quantidade de picos (gritos/risadas)
    base = np.median(db)
    spikes = (db > base + 12).astype(np.float32)
    w = d["window_sec"]
    k = np.ones(w) / w
    score = np.convolve(db - base, k, "same") + 25 * np.convolve(spikes, k, "same")
    score[: d["skip_start_sec"]] = -1e9
    score[-w:] = -1e9
    picks = []
    for i in np.argsort(score)[::-1]:
        if len(picks) >= d["candidates"]:
            break
        if all(abs(i - j) >= d["min_gap_sec"] for j in picks):
            picks.append(int(i))
    return sorted(max(0, p - w // 2) for p in picks)


# ---------------------------------------------------------------- 2. transcrever (ElevenLabs)
def transcribe(vod: Path, start: int, work: Path):
    cache = work / f"stt_{start}.json"
    if cache.exists():
        return json.loads(cache.read_text())
    mp3 = work / f"a_{start}.mp3"
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-t", str(CFG["detect"]["window_sec"]),
         "-i", str(vod), "-vn", "-ac", "1", "-b:a", "64k", str(mp3)])
    e = CFG["elevenlabs"]
    with open(mp3, "rb") as f:
        r = requests.post("https://api.elevenlabs.io/v1/speech-to-text",
                          headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]},
                          data={"model_id": e["stt_model"], "language_code": e["language"],
                                "timestamps_granularity": "word", "tag_audio_events": "true"},
                          files={"file": f}, timeout=600)
    r.raise_for_status()
    words = [{"t": w["text"], "s": round(w["start"] + start, 2), "e": round(w["end"] + start, 2)}
             for w in r.json().get("words", []) if w.get("type") in ("word", "audio_event")]
    cache.write_text(json.dumps(words))
    mp3.unlink(missing_ok=True)
    return words


def compact(words, step=6):
    """Texto compacto com marcas de tempo a cada ~6s -> poucos tokens."""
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


# ---------------------------------------------------------------- 3. escolher cortes (1 chamada LLM)
PROMPT = (ROOT / "prompt_select.txt").read_text(encoding="utf-8")


def select(streamer_name, segments):
    import anthropic
    c = CFG["clip"]
    body = "\n\n".join(f"### SEGMENTO {i+1}\n{compact(w)}" for i, w in enumerate(segments) if w)
    prompt = PROMPT.format(streamer=streamer_name, n=c["per_vod"], min=c["min_sec"], max=c["max_sec"])
    for f, label in ((ROOT / "virlo_insights.txt", "Proven patterns from viral data"),
                     (ROOT / "meus_melhores.txt", "Our own best-performing hooks (repeat what works)"),
                     (ROOT / "hooks_semana.txt", "Titles of outlier GTA 6 Shorts this week (copy the style, not the words)")):
        if f.exists():
            prompt += f"\n\n{label}:\n{f.read_text(encoding='utf-8')[:2500]}"
    msg = anthropic.Anthropic().messages.create(
        model=CFG["llm"]["model"], max_tokens=CFG["llm"]["max_tokens"],
        system=prompt, messages=[{"role": "user", "content": body}])
    text = msg.content[0].text
    data = json.loads(text[text.find("["): text.rfind("]") + 1])
    out = []
    for x in data:
        s, e = float(x["start"]), float(x["end"])
        e = min(max(e, s + c["min_sec"]), s + c["max_sec"])
        out.append({**x, "start": s, "end": e})
    return sorted(out, key=lambda x: -x.get("score", 0))[: c["per_vod"]]


# ---------------------------------------------------------------- 4. renderizar
def ass_time(t):
    t = max(0, t)
    return f"{int(t//3600)}:{int(t%3600//60):02d}:{t%60:05.2f}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def build_ass(words, start, end, hook, path):
    r = CFG["render"]
    W, H, cam = r["width"], r["height"], r["facecam_height"]
    font = r["font"]
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{font},86,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,3,5,60,60,0,1
Style: Hook,{font},78,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,18,0,5,70,70,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    hs = r["hook_seconds"]
    # gancho: caixa branca com texto preto, na divisa facecam/gameplay, com "pop"
    ev.append(f"Dialogue: 2,{ass_time(0)},{ass_time(hs)},Hook,,0,0,0,,"
              f"{{\\pos({W//2},{cam})\\fscx70\\fscy70\\t(0,180,\\fscx100\\fscy100)}}{ass_escape(hook.upper())}")
    # legendas palavra a palavra, no meio do gameplay; palavra atual em amarelo
    seg = [w for w in words if w["s"] >= start and w["e"] <= end and not w["t"].startswith("(")]
    n = r["caption_words"]
    ypos = cam + (H - cam) * 2 // 3
    for i in range(0, len(seg), n):
        grp = seg[i:i + n]
        for j, w in enumerate(grp):
            s = w["s"] - start
            e = (grp[j + 1]["s"] if j + 1 < len(grp) else w["e"]) - start
            if s < hs:  # não cobrir o gancho
                s = max(s, 0)
            txt = " ".join(("{\\c&H00FFFF&}" + ass_escape(x["t"]).upper() + "{\\c&HFFFFFF&}") if k == j
                           else ass_escape(x["t"]).upper() for k, x in enumerate(grp))
            ev.append(f"Dialogue: 1,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,{{\\pos({W//2},{ypos})}}{txt}")
    path.write_text(head + "\n".join(ev) + "\n", encoding="utf-8")


def tts(text, out: Path):
    e = CFG["elevenlabs"]
    r = requests.post(f"https://api.elevenlabs.io/v1/text-to-speech/{e['voice_id']}",
                      headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]},
                      json={"text": text, "model_id": e["tts_model"]}, timeout=120)
    r.raise_for_status()
    out.write_bytes(r.content)


def render(vod: Path, st: dict, clip: dict, words, folder: Path):
    r = CFG["render"]
    W, H, cam = r["width"], r["height"], r["facecam_height"]
    gh = H - cam
    fc = st["facecam"]
    start, dur = clip["start"], clip["end"] - clip["start"]
    build_ass(words, start, clip["end"], clip["hook"], folder / "subs.ass")
    inputs = ["-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(Path(vod).resolve())]
    narr = r["narration"] and clip.get("narration")
    if narr:
        tts(clip["narration"], folder / "hook.mp3")
        inputs += ["-i", "hook.mp3"]
    vf = (f"[0:v]split[a][b];"
          f"[a]crop={fc['w']}:{fc['h']}:{fc['x']}:{fc['y']},scale={W}:{cam}:force_original_aspect_ratio=increase,crop={W}:{cam}[cam];"
          f"[b]crop=ih*{W}/{gh}:ih,scale={W}:{gh}[game];"
          f"[cam][game]vstack,ass=subs.ass[v]")
    if narr:
        hs = r["hook_seconds"]
        af = (f";[0:a]volume='if(lt(t,{hs}),0.3,1)':eval=frame[o];[1:a]volume=1.6[n];"
              f"[o][n]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5[aout]")
    else:
        af = ";[0:a]loudnorm=I=-14:TP=-1.5[aout]"
    run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", vf + af,
         "-map", "[v]", "-map", "[aout]", "-c:v", "libx264", "-preset", "medium", "-crf", str(r["crf"]),
         "-r", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
         "clip.mp4"], cwd=folder)


# ---------------------------------------------------------------- pipeline
def process():
    vods = sorted(P["inbox"].glob("*.mp4"))
    if not vods:
        log("nenhum VOD em", P["inbox"])
        return
    for vod in vods:
        key, st = streamer_of(vod)
        log(f"VOD {vod.name} ({st['name']}) - {duration(vod)/3600:.1f}h")
        work = P["work"] / vod.stem
        work.mkdir(exist_ok=True)
        starts = detect(vod)
        log("candidatos (s):", starts)
        segs = [transcribe(vod, s, work) for s in starts]
        allw = sorted((w for s in segs for w in s), key=lambda w: w["s"])
        clips = select(st["name"], segs)
        for c in clips:
            cid = f"{dt.date.today():%Y%m%d}_{key}_{uuid.uuid4().hex[:6]}"
            folder = P["output"] / cid
            folder.mkdir()
            log(f"render {cid}  {c['start']:.0f}-{c['end']:.0f}s  '{c['hook']}'")
            try:
                render(vod, st, c, allw, folder)
            except Exception as ex:
                log("erro no render:", ex)
                shutil.rmtree(folder, ignore_errors=True)
                continue
            credit = f"\n\nClip from {st['name']}'s {st['platform'].title()} stream. All credit to {st['name']}."
            meta = {"id": cid, "streamer": st["name"], "vod": vod.name, "status": "pending",
                    "title": c["title"][:95], "description": c.get("description", "") + credit,
                    "tags": list(dict.fromkeys(c.get("tags", []) + CFG["youtube"]["default_tags"])),
                    "hook": c["hook"], "why": c.get("why", ""), "score": c.get("score", 0)}
            (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        shutil.move(str(vod), P["done"] / vod.name)
        log("ok:", vod.name)


# ---------------------------------------------------------------- 5. YouTube
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def yt():
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    tok = ROOT / "token.json"
    creds = Credentials.from_authorized_user_file(tok, SCOPES) if tok.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            creds = InstalledAppFlow.from_client_secrets_file(ROOT / "client_secret.json", SCOPES).run_local_server(port=0)
        tok.write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def state():
    return json.loads(STATE.read_text()) if STATE.exists() else {"used_slots": []}


def next_slot():
    y = CFG["youtube"]
    tz = ZoneInfo(y["timezone"])
    used = set(state()["used_slots"])
    now = dt.datetime.now(tz) + dt.timedelta(hours=1)
    day = now.date()
    for _ in range(60):
        for hhmm in y["slots"]:
            h, m = map(int, hhmm.split(":"))
            t = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            if t > now and t.isoformat() not in used:
                return t
        day += dt.timedelta(days=1)
    raise RuntimeError("sem horários livres")


def upload(folder: Path):
    from googleapiclient.http import MediaFileUpload
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    slot = next_slot()
    title = meta["title"] if "#shorts" in meta["title"].lower() else meta["title"][:88] + " #shorts"
    body = {"snippet": {"title": title, "description": meta["description"], "tags": meta["tags"],
                        "categoryId": CFG["youtube"]["category_id"]},
            "status": {"privacyStatus": CFG["youtube"]["privacy_until_publish"],
                       "publishAt": slot.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "selfDeclaredMadeForKids": False}}
    req = yt().videos().insert(part="snippet,status", body=body,
                               media_body=MediaFileUpload(str(folder / "clip.mp4"), resumable=True))
    res = None
    while res is None:
        _, res = req.next_chunk()
    s = state()
    s["used_slots"].append(slot.isoformat())
    STATE.write_text(json.dumps(s, indent=2))
    meta.update(status="scheduled", youtube_id=res["id"], publish_at=slot.isoformat())
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return meta


# ---------------------------------------------------------------- pesquisa semanal (ideia do post Virlo, grátis)
def yt_get(endpoint, **params):
    params["key"] = os.environ["YOUTUBE_API_KEY"]
    r = requests.get(f"https://www.googleapis.com/youtube/v3/{endpoint}", params=params, timeout=60)
    r.raise_for_status()
    return r.json().get("items", [])


def chunks(xs, n=50):
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def research():
    """Segunda-feira: acha Shorts de GTA 6 que bombaram MUITO acima da média do próprio canal."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queries = ["gta 6 shorts", "gta 6 streamer clip"] + [f"{s['name']} gta 6" for s in CFG["streamers"].values() if s["priority"] == 1]
    ids = set()
    for q in queries:  # 100 unidades de cota cada (limite diário: 10.000)
        ids |= {i["id"]["videoId"] for i in yt_get("search", part="id", q=q, type="video", videoDuration="short",
                                                    publishedAfter=since, order="viewCount", maxResults=50)}
    vids = [v for c in chunks(list(ids)) for v in yt_get("videos", part="snippet,statistics", id=",".join(c))]
    chans = {c["id"]: c["statistics"] for ch in chunks(list({v["snippet"]["channelId"] for v in vids}))
             for c in yt_get("channels", part="statistics", id=",".join(ch))}
    rows = []
    for v in vids:
        views = int(v["statistics"].get("viewCount", 0))
        cs = chans.get(v["snippet"]["channelId"], {})
        avg = int(cs.get("viewCount", 0)) / max(1, int(cs.get("videoCount", 1)))
        if views >= 20000:
            rows.append((views / max(avg, 1000), views, v["snippet"]["title"], v["snippet"]["channelTitle"], v["id"]))
    rows.sort(reverse=True)
    top = rows[:20]
    (ROOT / "hooks_semana.txt").write_text("\n".join(f"- {t}" for _, _, t, _, _ in top), encoding="utf-8")
    rep = ["# Outliers de GTA 6 Shorts (últimos 7 dias)", "", "| x média | views | título | canal |", "|---|---|---|---|"]
    rep += [f"| {r:.1f}x | {v:,} | [{t}](https://youtube.com/shorts/{i}) | {c} |" for r, v, t, c, i in top]
    (ROOT / "relatorio_pesquisa.md").write_text("\n".join(rep), encoding="utf-8")
    log(f"{len(top)} outliers -> relatorio_pesquisa.md (e hooks_semana.txt alimenta a IA)")


def review_week():
    """Sexta-feira: ranking dos SEUS cortes publicados; os melhores ganchos viram exemplo para a IA."""
    metas = [json.loads(f.read_text(encoding="utf-8")) for f in P["output"].glob("*/meta.json")]
    metas = {m["youtube_id"]: m for m in metas if m.get("youtube_id")}
    if not metas:
        log("nenhum corte publicado ainda")
        return
    stats = {v["id"]: v["statistics"] for c in chunks(list(metas)) for v in yt_get("videos", part="statistics", id=",".join(c))}
    rows = sorted(((int(stats.get(i, {}).get("viewCount", 0)), m) for i, m in metas.items()), key=lambda x: -x[0])
    avg = sum(v for v, _ in rows) / len(rows)
    rep = [f"# Seus cortes (média {avg:,.0f} views)", "", "| views | x média | streamer | gancho | título |", "|---|---|---|---|---|"]
    rep += [f"| {v:,} | {v/max(avg,1):.1f}x | {m['streamer']} | {m['hook']} | {m['title']} |" for v, m in rows]
    by = {}
    for v, m in rows:
        by.setdefault(m["streamer"], []).append(v)
    rep += ["", "## Média por streamer (suba a prioridade dos melhores em config.yaml)"]
    rep += [f"- {s}: {sum(x)/len(x):,.0f} views ({len(x)} cortes)" for s, x in sorted(by.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]))]
    (ROOT / "relatorio_semana.md").write_text("\n".join(rep), encoding="utf-8")
    best = [f"- {m['hook']} | {m['title']}" for v, m in rows if v >= avg][:10]
    (ROOT / "meus_melhores.txt").write_text("\n".join(best), encoding="utf-8")
    log("relatorio_semana.md gerado; meus_melhores.txt alimenta a IA")


# ---------------------------------------------------------------- painel de aprovação
PAGE = """<!doctype html><meta charset=utf-8><title>Clipper</title>
<style>body{font-family:system-ui;background:#111;color:#eee;margin:20px}.g{display:flex;flex-wrap:wrap;gap:20px}
.c{background:#1c1c1c;padding:12px;border-radius:10px;width:300px}video{width:100%;border-radius:6px}
input,textarea{width:100%;background:#222;color:#eee;border:1px solid #333;border-radius:4px;box-sizing:border-box}
button{padding:8px 14px;margin:6px 4px 0 0;border:0;border-radius:6px;cursor:pointer}.ok{background:#2a7}.no{background:#933;color:#fff}
small{color:#999}</style><h2>Cortes pendentes</h2><div class=g>%s</div>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/v/"):
            f = P["output"] / u.path[3:] / "clip.mp4"
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(f.stat().st_size))
            self.end_headers()
            self.wfile.write(f.read_bytes())
            return
        cards = []
        for mf in sorted(P["output"].glob("*/meta.json"), reverse=True):
            m = json.loads(mf.read_text(encoding="utf-8"))
            if m["status"] != "pending":
                continue
            e = html.escape
            cards.append(f"""<form class=c method=post action=/act><video src="/v/{m['id']}" controls preload=metadata></video>
<b>{e(m['streamer'])}</b> <small>score {m['score']} · {e(m['why'])}</small>
<input type=hidden name=id value="{m['id']}"><label>Título</label><input name=title value="{e(m['title'])}">
<label>Descrição</label><textarea name=desc rows=3>{e(m['description'])}</textarea>
<button class=ok name=a value=ok>Aprovar e agendar</button><button class=no name=a value=no>Rejeitar</button></form>""")
        sched = [json.loads(f.read_text(encoding="utf-8")) for f in P["output"].glob("*/meta.json")]
        sched = [m for m in sched if m["status"] == "scheduled"]
        extra = "".join(f"<li>{html.escape(m['title'])} — {m['publish_at']}</li>" for m in sorted(sched, key=lambda m: m["publish_at"]))
        body = PAGE.replace("%s", "".join(cards) or "<p>Nada pendente.</p>") + f"<h2>Agendados</h2><ul>{extra}</ul>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        q = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        folder = P["output"] / re.sub(r"[^\w-]", "", q["id"])
        mf = folder / "meta.json"
        m = json.loads(mf.read_text(encoding="utf-8"))
        m["title"], m["description"] = q.get("title", m["title"]), q.get("desc", m["description"])
        if q.get("a") == "ok":
            mf.write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
            try:
                m = upload(folder)
                log("agendado", m["id"], m["publish_at"])
            except Exception as ex:
                log("erro no upload:", ex)
        else:
            m["status"] = "rejected"
            mf.write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
            (folder / "clip.mp4").unlink(missing_ok=True)
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("frame"); f.add_argument("vod"); f.add_argument("--at", type=float, default=600)
    sp.add_parser("process"); sp.add_parser("review"); sp.add_parser("auth")
    sp.add_parser("pesquisa"); sp.add_parser("revisao")
    a = ap.parse_args()
    if a.cmd == "pesquisa":
        return research()
    if a.cmd == "revisao":
        return review_week()
    if a.cmd == "frame":
        run(["ffmpeg", "-y", "-v", "error", "-ss", str(a.at), "-i", a.vod, "-frames:v", "1", "frame.png"])
        log("salvo frame.png - meça a webcam (x, y, largura, altura) e coloque em config.yaml")
    elif a.cmd == "process":
        process()
    elif a.cmd == "auth":
        yt(); log("YouTube conectado (token.json salvo)")
    else:
        log("painel em http://localhost:8765")
        HTTPServer(("127.0.0.1", 8765), H).serve_forever()


if __name__ == "__main__":
    main()
