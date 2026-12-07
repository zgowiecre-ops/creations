"""YouTube: upload agendado, pesquisa de outliers, revisão semanal e aprendizado com o Sonnet."""
import datetime as dt
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .core import CFG, DIRS, HOME, log, state, update_state

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/yt-analytics.readonly"]
SECRET = HOME / "client_secret.json"
TOKEN = HOME / "token.json"


def yt_ready():
    return TOKEN.exists()


def _creds():
    from google.oauth2.credentials import Credentials
    return Credentials.from_authorized_user_file(str(TOKEN), SCOPES)


def yt(interactive=False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES) if TOKEN.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif interactive:
            if not SECRET.exists():
                raise RuntimeError("cole o client_secret.json nas Configurações primeiro")
            creds = InstalledAppFlow.from_client_secrets_file(str(SECRET), SCOPES).run_local_server(port=0)
        else:
            raise RuntimeError("YouTube não conectado")
        TOKEN.write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds, static_discovery=True)


def reserve_slot():
    """Escolhe E reserva o horário numa única operação travada (aprovações simultâneas não colidem)."""
    box = {}

    def pick(s):
        used = s.setdefault("used_slots", [])
        box["t"] = next_slot(set(used))
        used.append(box["t"].isoformat())
    update_state(pick)
    return box["t"]


def release_slot(t):
    update_state(lambda s: s.get("used_slots", []).remove(t.isoformat()) if t.isoformat() in s.get("used_slots", []) else None)


def next_slot(used=None):
    y = CFG["youtube"]
    tz = ZoneInfo(y["timezone"])
    used = used if used is not None else set(state().get("used_slots", []))
    now = dt.datetime.now(tz) + dt.timedelta(hours=1)
    day = now.date()
    for _ in range(90):
        for hhmm in y["slots"]:
            h, m = map(int, hhmm.split(":"))
            t = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            if t > now and t.isoformat() not in used:
                return t
        day += dt.timedelta(days=1)
    raise RuntimeError("sem horários livres")


def upload(folder: Path):
    from googleapiclient.http import MediaFileUpload
    mf = folder / "meta.json"
    meta = json.loads(mf.read_text(encoding="utf-8"))
    slot = reserve_slot()
    title = meta["title"][:95]  # sem #shorts/hashtags: as primeiras palavras do título é que aparecem no feed
    body = {"snippet": {"title": title, "description": meta["description"], "tags": meta.get("tags", [])[:15],
                        "categoryId": CFG["youtube"]["category_id"]},
            "status": {"privacyStatus": "private",
                       "publishAt": slot.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "selfDeclaredMadeForKids": False, "containsSyntheticMedia": False}}
    try:
        req = yt().videos().insert(part="snippet,status", body=body,
                                   media_body=MediaFileUpload(str(folder / "clip.mp4"), resumable=True))
        res = None
        while res is None:
            _, res = req.next_chunk()
    except Exception:
        release_slot(slot)
        raise
    cover = folder / "cover.jpg"
    if cover.exists():
        try:
            from googleapiclient.http import MediaFileUpload as MF
            yt().thumbnails().set(videoId=res["id"], media_body=MF(str(cover), mimetype="image/jpeg")).execute()
        except Exception as e:
            log.warning(f"capa não enviada (canal precisa estar verificado): {str(e)[:150]}")
    meta.update(status="scheduled", youtube_id=res["id"], publish_at=slot.isoformat())
    mf.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    if meta.get("series"):
        from . import compilations
        compilations.record_upload(meta)
    log.info(f"agendado no YouTube: {meta['title']} -> {slot:%d/%m %H:%M}")
    return meta


# ------------------------------------------------------------------ dados públicos (chave de API)
def _get(endpoint, **params):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY não configurada")
    params["key"] = key
    r = requests.get(f"https://www.googleapis.com/youtube/v3/{endpoint}", params=params, timeout=60)
    r.raise_for_status()
    return r.json().get("items", [])


def _chunks(xs, n=50):
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def research():
    """Segunda: Shorts de GTA 6 que fizeram muito mais views que a média do próprio canal."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queries = ["gta 6 streamer clip", "gta 6 shorts stream"] + \
              [f"{s['name']} gta 6" for s in CFG["streamers"].values() if s.get("priority") == 1]
    ids = set()
    for q in queries:
        ids |= {i["id"]["videoId"] for i in _get("search", part="id", q=q, type="video", videoDuration="short",
                                                 publishedAfter=since, order="viewCount", maxResults=50)}
    vids = [v for c in _chunks(list(ids)) for v in _get("videos", part="snippet,statistics", id=",".join(c))]
    chans = {c["id"]: c["statistics"] for ch in _chunks(list({v["snippet"]["channelId"] for v in vids}))
             for c in _get("channels", part="statistics", id=",".join(ch))}
    rows = []
    for v in vids:
        views = int(v["statistics"].get("viewCount", 0))
        cs = chans.get(v["snippet"]["channelId"], {})
        avg = int(cs.get("viewCount", 0)) / max(1, int(cs.get("videoCount", 1)))
        if views >= 20000:
            rows.append((views / max(avg, 1000), views, v["snippet"]["title"], v["snippet"]["channelTitle"], v["id"]))
    rows.sort(reverse=True)
    top = rows[:25]
    rep = ["# Outliers de GTA 6 Shorts (últimos 7 dias)", "", "| x média | views | título | canal |", "|---|---|---|---|"]
    rep += [f"| {r:.1f}x | {v:,} | [{t}](https://youtube.com/shorts/{i}) | {c} |" for r, v, t, c, i in top]
    (HOME / "relatorio_pesquisa.md").write_text("\n".join(rep), encoding="utf-8")
    log.info(f"pesquisa: {len(top)} outliers")
    return top


def retention(ids):
    """% assistido e duração média por vídeo (YouTube Analytics). Meta do artigo: 75%+ assistido."""
    from googleapiclient.discovery import build
    try:
        ya = build("youtubeAnalytics", "v2", credentials=_creds(), static_discovery=False)
        end = dt.date.today().isoformat()
        start = (dt.date.today() - dt.timedelta(days=60)).isoformat()
        out = {}
        for c in _chunks(list(ids), 40):
            r = ya.reports().query(ids="channel==MINE", startDate=start, endDate=end, dimensions="video",
                                   metrics="views,averageViewDuration,averageViewPercentage",
                                   filters="video==" + ",".join(c)).execute()
            for vid, views, avd, avp in r.get("rows", []):
                out[vid] = {"avd": avd, "avp": avp}
        return out
    except Exception as e:
        log.warning(f"retenção indisponível (reconecte o YouTube para liberar o Analytics): {str(e)[:150]}")
        return {}


def review_week():
    """Sexta: ranking dos seus cortes publicados por views e por streamer."""
    metas = [json.loads(f.read_text(encoding="utf-8")) for f in DIRS["output"].glob("*/meta.json")]
    metas = {m["youtube_id"]: m for m in metas if m.get("youtube_id")}
    if not metas:
        return []
    stats = {v["id"]: v["statistics"] for c in _chunks(list(metas)) for v in _get("videos", part="statistics", id=",".join(c))}
    rows = sorted(((int(stats.get(i, {}).get("viewCount", 0)), m) for i, m in metas.items()), key=lambda x: -x[0])
    avg = sum(v for v, _ in rows) / len(rows)
    ret = retention(metas)
    rep = [f"# Seus cortes (média {avg:,.0f} views)", "", "| views | x média | % assistido | categoria | layout | gancho | título |",
           "|---|---|---|---|---|---|---|"]
    rep += [f"| {v:,} | {v / max(avg, 1):.1f}x | {ret.get(m['youtube_id'], {}).get('avp', '?')} | {m.get('category', '')} | "
            f"{m.get('layout', '')} | {m['hook']} | {m['title']} |" for v, m in rows]
    (HOME / "relatorio_semana.md").write_text("\n".join(rep), encoding="utf-8")
    log.info("revisão semanal gerada")
    return rows


LEARN_SYSTEM = ("You maintain the playbook a clip-selection AI follows for a YouTube Shorts channel of GTA 6 "
                "streamer clips. Rewrite the playbook using the new evidence. Keep what still works, drop what "
                "the data contradicts, add concrete patterns (hook wording, title formulas, lengths, topics, "
                "which streamers perform). Max 2500 characters, plain text bullet points, English.")


def learn():
    """Sexta: o Sonnet lê os resultados e reescreve insights.txt (a seleção da semana seguinte melhora sozinha)."""
    from . import ai
    parts = [f"CURRENT PLAYBOOK:\n{(HOME / 'insights.txt').read_text(encoding='utf-8')}"]
    for name, label in (("relatorio_semana.md", "OUR CLIPS' RESULTS"), ("relatorio_pesquisa.md", "OUTLIERS IN THE NICHE THIS WEEK")):
        f = HOME / name
        if f.exists():
            parts.append(f"{label}:\n{f.read_text(encoding='utf-8')[:6000]}")
    if len(parts) == 1:
        return
    schema = {"type": "object", "properties": {"playbook": {"type": "string"}, "changes": {"type": "string"}},
              "required": ["playbook", "changes"]}
    out = ai.ask_claude(LEARN_SYSTEM, "\n\n".join(parts), schema)
    pb = out["playbook"].strip()[:3000]
    if len(pb) > 300:
        (HOME / "insights.txt").write_text(pb, encoding="utf-8")
        update_state(lambda s: s.update(last_learn=dt.date.today().isoformat(), last_learn_changes=out["changes"][:800]))
        log.info(f"padrões atualizados pela IA: {out['changes'][:200]}")
