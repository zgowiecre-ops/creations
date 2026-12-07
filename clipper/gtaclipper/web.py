"""Painel local em http://localhost:8765 - tudo do app passa por aqui."""
import html
import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import yaml

from . import ai, analysis, pipeline, youtube
from .core import CFG, CONFIG_FILE, DIRS, HOME, IS_WIN, LOG_BUFFER, log, save_env, save_streamers, state

E = html.escape

CSS = """
:root{--bg:#0f1115;--card:#181b22;--line:#262b36;--fg:#e8eaf0;--mut:#8b93a7;--acc:#7c5cff;--ok:#22a06b;--bad:#c9372c;--warn:#d97706}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:14px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:2}
h1{font-size:18px;margin:0 12px 0 0}h2{font-size:16px;margin:28px 0 12px}main{padding:0 20px 40px;max-width:1400px;margin:auto}
.pill{padding:4px 10px;border-radius:99px;background:var(--card);border:1px solid var(--line);color:var(--mut);font-size:13px}
.pill.run{color:#fff;background:var(--acc);border-color:var(--acc)}
button,.btn{background:var(--acc);color:#fff;border:0;text-decoration:none;display:inline-block;border-radius:8px;padding:8px 14px;font:inherit;cursor:pointer}
button.sec{background:var(--card);border:1px solid var(--line);color:var(--fg)}button.no{background:var(--bad)}button.ok{background:var(--ok)}
input,textarea,select{width:100%;background:#0c0e12;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:8px;font:inherit}
textarea{font-family:ui-monospace,Consolas,monospace;font-size:13px}label{display:block;color:var(--mut);font-size:13px;margin:8px 0 4px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px}
.card video{width:100%;aspect-ratio:9/16;background:#000;border-radius:8px}
.meta{color:var(--mut);font-size:13px;margin:6px 0}.score{font-weight:700;color:#fff}
.setup{display:grid;gap:8px}.step{display:flex;justify-content:space-between;gap:12px;align-items:center;background:var(--card);border:1px solid var(--line);border-left:4px solid var(--warn);border-radius:8px;padding:10px 12px}
.step.done{border-left-color:var(--ok);color:var(--mut)}.row{display:flex;gap:8px;flex-wrap:wrap}.row>*{flex:1;min-width:180px}
pre{background:#0c0e12;border:1px solid var(--line);border-radius:8px;padding:10px;max-height:300px;overflow:auto;font-size:12px;white-space:pre-wrap}
ul{padding-left:18px}a{color:#a99bff}
@media (max-width:600px){main,header{padding-left:16px;padding-right:16px}}
"""

JS = """
async function tick(){try{const r=await fetch('/status');const s=await r.json();
document.getElementById('st').textContent=s.running?('⚙️ '+s.step):'parado';
document.getElementById('st').className='pill'+(s.running?' run':'');
document.getElementById('log').textContent=s.log;
if(s.pending!==window.__p&&window.__p!==undefined&&!document.activeElement.closest('form.card'))location.reload();window.__p=s.pending;}catch(e){}}
setInterval(tick,4000);tick();
"""


def _metas():
    out = []
    for f in DIRS["output"].glob("*/meta.json"):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            pass
    return out


def _setup_steps():
    cs = ai.claude_status()
    nvidia = bool(shutil.which("nvidia-smi"))
    steps = [
        ("Claude Code instalado", cs["installed"], '<form method=post action=/claude_install><button>Instalar</button></form>'),
        ("Claude logado na sua assinatura", cs.get("loggedIn"), '<form method=post action=/claude_login><button>Fazer login</button></form>'),
        ("Chave da ElevenLabs", bool(os.environ.get("ELEVENLABS_API_KEY")), '<a class=btn href="#cfg">Configurar</a>'),
        ("client_secret.json do YouTube", youtube.SECRET.exists(), '<a class=btn href="#cfg">Colar</a>'),
        ("Canal do YouTube conectado", youtube.yt_ready(), '<form method=post action=/yt_auth><button>Conectar</button></form>'),
        ("Chave de API do YouTube (pesquisa semanal)", bool(os.environ.get("YOUTUBE_API_KEY")), '<a class=btn href="#cfg">Configurar</a>'),
    ]
    if IS_WIN and nvidia:
        steps.append(("GPU NVIDIA ativada para o Whisper (opcional, ~1 GB)", analysis.has_gpu(),
                      '<form method=post action=/gpu><button>Ativar</button></form>'))
    return steps


def page():
    st = state()
    metas = _metas()
    pend = sorted([m for m in metas if m["status"] == "pending"], key=lambda m: (-m["score"], m["id"]))
    sched = sorted([m for m in metas if m["status"] == "scheduled"], key=lambda m: m.get("publish_at", ""))
    steps = _setup_steps()
    todo = [s for s in steps if not s[1]]
    setup = "".join(f'<div class="step{" done" if ok else ""}"><span>{"✅" if ok else "⚠️"} {E(n)}</span>{"" if ok else b}</div>'
                    for n, ok, b in steps)
    cards = "".join(f"""<form class=card method=post action=/act>
<video src="/v/{m['id']}" poster="/t/{m['id']}" controls preload=none></video>
<div class=meta><span class=score>{m['score']:.0f}</span> · {E(m['streamer'])} · {E(m.get('why', ''))}</div>
<input type=hidden name=id value="{E(m['id'])}"><label>Título</label><input name=title value="{E(m['title'])}">
<label>Descrição</label><textarea name=desc rows=3>{E(m['description'])}</textarea>
<div class=row style="margin-top:8px"><button class=ok name=a value=ok>Aprovar e agendar</button><button class=no name=a value=no>Rejeitar</button></div></form>"""
                    for m in pend) or "<p class=meta>Nada pendente. Os cortes aparecem aqui sozinhos.</p>"
    sch = "".join(f"<li>{E(m['publish_at'][:16].replace('T', ' '))} — {E(m['title'])}"
                  + (f" <form method=post action=/part style=display:inline><input type=hidden name=series value=\"{E(m['series'])}\">"
                     f"<button class=sec>Fazer Part {m.get('part', 1) + 1}</button></form>" if m.get("series") else "")
                  + "</li>" for m in sched) or "<li class=meta>nenhum</li>"
    opts = "".join(f'<option value="{k}">{E(v["name"])}</option>' for k, v in CFG["streamers"].items())
    streamers_yaml = yaml.safe_dump(CFG["streamers"], allow_unicode=True, sort_keys=False, width=200)
    learn = st.get("last_learn_changes")
    return f"""<!doctype html><html lang=pt-br><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>GTA Clipper</title><style>{CSS}</style><header><h1>🎬 GTA Clipper</h1><span id=st class=pill>…</span>
<span class=pill>último ciclo: {E(st.get('last_run', 'nunca').replace('T', ' '))}</span>
<form method=post action=/run><button>Rodar agora</button></form>
<form method=post action=/comp><button class=sec>Gerar compilado</button></form>
{f'<span class=pill style="color:#fff;background:var(--bad)">{E(pipeline.STATUS["last_error"] or "")}</span>' if pipeline.STATUS.get("last_error") else ''}</header>
<main>
{f'<h2>Configuração ({len(steps) - len(todo)}/{len(steps)})</h2><div class=setup>{setup}</div>' if todo else ''}
<h2>Cortes para aprovar ({len(pend)})</h2><div class=grid>{cards}</div>
<h2>Agendados</h2><ul>{sch}</ul>
<h2>Adicionar VOD agora</h2><form method=post action=/add class=row>
<input name=url placeholder="cole o link do VOD (Twitch, Kick ou YouTube)" required>
<select name=streamer><option value="">detectar pelo link</option>{opts}</select><button>Processar</button></form>
<p class=meta>Ou coloque o arquivo baixado em <b>{E(str(DIRS['inbox']))}</b> com o nome <code>chave__qualquer.mp4</code> (ex.: <code>xqc__live.mp4</code>). Ele é processado sozinho.</p>
{f'<h2>O que a IA aprendeu nesta semana</h2><p class=meta>{E(learn)}</p>' if learn else ''}
<h2>Atividade</h2><pre id=log></pre>
<h2 id=cfg>Configurações</h2><form method=post action=/settings>
<div class=row><div><label>Chave da ElevenLabs</label><input name=ELEVENLABS_API_KEY type=password placeholder="{'configurada ✓' if os.environ.get('ELEVENLABS_API_KEY') else 'cole aqui'}"></div>
<div><label>Chave de API do YouTube (pesquisa)</label><input name=YOUTUBE_API_KEY type=password placeholder="{'configurada ✓' if os.environ.get('YOUTUBE_API_KEY') else 'cole aqui'}"></div></div>
<label>client_secret.json (OAuth do YouTube: conteúdo do arquivo)</label><textarea name=client_secret rows=3 placeholder="{'já salvo ✓' if youtube.SECRET.exists() else '{&quot;installed&quot;: ...}'}"></textarea>
<label>Streamers (facecam: auto, ou x/y/w/h fixos)</label><textarea name=streamers rows=16>{E(streamers_yaml)}</textarea>
<p class=meta>Outras opções avançadas: {E(str(CONFIG_FILE))}</p><button>Salvar</button></form>
</main><script>{JS}</script></html>"""


def _open_console(args):
    if IS_WIN:
        subprocess.Popen(["cmd", "/c", "start", "GTA Clipper", "cmd", "/k", *args])
    else:
        subprocess.Popen(args)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, to="/"):
        self._send(303, headers={"Location": to})

    def _file(self, path, ctype):
        if not path.exists():
            return self._send(404, b"not found", "text/plain")
        size = path.stat().st_size
        rng = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        with open(path, "rb") as f:
            if rng:  # o player de vídeo do navegador pede pedaços
                a = int(rng.group(1) or 0)
                b = int(rng.group(2)) if rng.group(2) else size - 1
                f.seek(a)
                data = f.read(b - a + 1)
                return self._send(206, data, ctype, {"Content-Range": f"bytes {a}-{b}/{size}", "Accept-Ranges": "bytes"})
            return self._send(200, f.read(), ctype, {"Accept-Ranges": "bytes"})

    def do_GET(self):
        u = urlparse(self.path)
        cid = re.sub(r"[^\w-]", "", u.path[3:])
        if u.path.startswith("/v/"):
            return self._file(DIRS["output"] / cid / "clip.mp4", "video/mp4")
        if u.path.startswith("/t/"):
            return self._file(DIRS["output"] / cid / "thumb.jpg", "image/jpeg")
        if u.path == "/status":
            pend = sum(1 for m in _metas() if m["status"] == "pending")
            body = json.dumps({**pipeline.STATUS, "pending": pend, "log": "\n".join(list(LOG_BUFFER)[-80:])})
            return self._send(200, body.encode(), "application/json")
        self._send(200, page().encode())

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        q = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8"), keep_blank_values=True).items()}
        p = urlparse(self.path).path
        try:
            if p == "/act":
                folder = DIRS["output"] / re.sub(r"[^\w-]", "", q["id"])
                mf = folder / "meta.json"
                m = json.loads(mf.read_text(encoding="utf-8"))
                m["title"], m["description"] = q.get("title") or m["title"], q.get("desc") or m["description"]
                if q.get("a") == "ok":
                    mf.write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
                    threading.Thread(target=self._upload, args=(folder,), daemon=True).start()
                else:
                    m["status"] = "rejected"
                    mf.write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
                    (folder / "clip.mp4").unlink(missing_ok=True)
            elif p in ("/comp", "/part"):
                from . import compilations
                sk = q.get("series") or None
                threading.Thread(target=lambda: compilations.make(series_key=sk), daemon=True).start()
                log.info("gerando compilado" + (f" (próxima parte de {sk})" if sk else ""))
            elif p == "/run":
                pipeline.run_now()
            elif p == "/add":
                job = pipeline.add_url(q["url"], q.get("streamer") or None)
                log.info(f"VOD adicionado à fila: {job['src']}")
                pipeline.run_now()
            elif p == "/settings":
                save_env(ELEVENLABS_API_KEY=q.get("ELEVENLABS_API_KEY"), YOUTUBE_API_KEY=q.get("YOUTUBE_API_KEY"))
                if q.get("client_secret", "").strip():
                    json.loads(q["client_secret"])
                    youtube.SECRET.write_text(q["client_secret"].strip(), encoding="utf-8")
                if q.get("streamers", "").strip():
                    save_streamers(q["streamers"])
                log.info("configurações salvas")
            elif p == "/claude_install":
                _open_console(["powershell", "-NoExit", "-Command", "irm https://claude.ai/install.ps1 | iex"] if IS_WIN
                              else ["sh", "-c", "curl -fsSL https://claude.ai/install.sh | bash"])
            elif p == "/claude_login":
                exe = ai.claude_exe()
                if not exe:
                    raise RuntimeError("instale o Claude Code primeiro")
                _open_console([exe, "auth", "login", "--claudeai"])
            elif p == "/yt_auth":
                threading.Thread(target=lambda: youtube.yt(interactive=True), daemon=True).start()
            elif p == "/gpu":
                threading.Thread(target=analysis.install_cuda, daemon=True).start()
        except Exception as e:
            log.error(f"painel: {e}")
            pipeline.STATUS["last_error"] = str(e)[:300]
        self._redirect()

    @staticmethod
    def _upload(folder):
        try:
            youtube.upload(folder)
        except Exception as e:
            log.error(f"upload falhou: {e}")
            pipeline.STATUS["last_error"] = f"upload: {e}"[:300]


def serve(port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    log.info(f"painel em http://localhost:{port}")
    srv.serve_forever()
