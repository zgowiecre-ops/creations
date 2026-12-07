"""Monta o Short 1080x1920 no formato que os dados do Virlo apontaram como vencedor.

Layouts:
  pip   (padrão) gameplay em tela cheia + facecam GRANDE sobreposta em cima (formato dominante nos outliers)
  split facecam em cima / gameplay embaixo
  full  sem webcam: jogo inteiro no meio com fundo desfocado
Extras: cortes rápidos (remove pausas), zoom no rosto no pico da reação, legenda palavra a palavra.
"""
from pathlib import Path

from .core import CFG, ffmpeg, log, run, video_encoder


def _t(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _esc(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def remap(t, segs):
    """Tempo no corte original -> tempo depois dos cortes rápidos (None se caiu numa pausa removida)."""
    if not segs:
        return t
    acc = 0.0
    for a, b in segs:
        if a <= t <= b:
            return acc + t - a
        acc += b - a
    return None


def build_ass(words, dur, hook, path: Path, hook_y, cap_y, segs=None, cta=None):
    r = CFG["render"]
    W, H = r["width"], r["height"]
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{r['font']},88,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,8,3,5,50,50,0,1
Style: Hook,{r['font']},70,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,18,0,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = [f"Dialogue: 2,{_t(0)},{_t(r['hook_seconds'])},Hook,,0,0,0,,"
          f"{{\\pos({W // 2},{hook_y})\\fscx70\\fscy70\\t(0,140,\\fscx100\\fscy100)}}{_esc(hook.upper())}"]
    if cta and dur > 8:  # pedir 1 palavra nos comentários no fim (no meio do vídeo derruba a retenção)
        ev.append(f"Dialogue: 2,{_t(dur - 2.5)},{_t(dur)},Hook,,0,0,0,,"
                  f"{{\\pos({W // 2},{hook_y})\\fscx70\\fscy70\\t(0,140,\\fscx100\\fscy100)}}{_esc(cta.upper())}")
    seg = []
    for w in words:
        s, e = remap(w["s"], segs), remap(min(w["e"], w["s"] + 1.2), segs)
        if s is not None and 0 <= s < dur and w["t"].strip():
            seg.append({"t": w["t"], "s": s, "e": e if e is not None else s + 0.3})
    seg.sort(key=lambda w: w["s"])
    n = r["caption_words"]
    caps = []  # (início, fim, texto); um bloco só na tela por vez
    for i in range(0, len(seg), n):
        grp = seg[i:i + n]
        for j, w in enumerate(grp):
            txt = " ".join(("{\\c&H00FFFF&\\fscx112\\fscy112}" + _esc(x["t"]).upper() + "{\\c&HFFFFFF&\\fscx100\\fscy100}")
                           if k == j else _esc(x["t"]).upper() for k, x in enumerate(grp))
            caps.append([w["s"], w["e"] + 0.15, txt])
    for k, c in enumerate(caps):
        nxt = caps[k + 1][0] if k + 1 < len(caps) else dur
        c[1] = nxt if nxt - c[1] < 0.4 else c[1]  # segura a palavra até a próxima se a pausa é curta
        c[1] = min(c[1], nxt, dur)               # nunca sobrepõe a próxima
        if c[1] - c[0] >= 0.04:
            ev.append(f"Dialogue: 1,{_t(c[0])},{_t(c[1])},Cap,,0,0,0,,{{\\pos({W // 2},{cap_y})}}{c[2]}")
    path.write_text(head + "\n".join(ev) + "\n", encoding="utf-8")


def _game_x(fc, src_w=1920, src_h=1080):
    """Recorte vertical do jogo sem pegar a webcam de novo."""
    cw = int(src_h * 9 / 16)
    x = (src_w - cw) // 2
    if fc and fc["x"] < x + cw and fc["x"] + fc["w"] > x:
        x = fc["x"] + fc["w"] if fc["x"] + fc["w"] / 2 < src_w / 2 else fc["x"] - cw
    return max(0, min(src_w - cw, x))


def render(src: Path, offset: float, dur: float, folder: Path, words, hook, facecam=None,
           narration_mp3=None, segs=None, zoom_at=None, src_size=(1920, 1080), cta=None, title=None):
    """src: trecho baixado; offset: início do corte nele; words: tempo relativo ao corte;
    segs: trechos mantidos [(a,b)] relativos ao corte (cortes rápidos); zoom_at: segundo do pico (já remapeado)."""
    r = CFG["render"]
    W, H = r["width"], r["height"]
    layout = r.get("layout", "pip") if facecam else "full"
    # 1) cortes rápidos: junta só os pedaços com fala/ação
    if segs and len(segs) > 1:
        k = len(segs)
        pre = f"[0:v]split={k}" + "".join(f"[vs{i}]" for i in range(k)) + ";"
        pre += f"[0:a]asplit={k}" + "".join(f"[as{i}]" for i in range(k)) + ";"
        for i, (a, b) in enumerate(segs):
            pre += (f"[vs{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}];"
                    f"[as{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}];")
        pre += "".join(f"[v{i}][a{i}]" for i in range(k)) + f"concat=n={k}:v=1:a=1[vc][ac];"
        dur = sum(b - a for a, b in segs)
    else:
        pre, segs = "[0:v]null[vc];[0:a]anull[ac];", None
    zoom = ""
    if zoom_at is not None and r.get("punch_zoom", True):
        z0, z1 = max(0.0, zoom_at - 0.15), zoom_at + 0.75
        zoom = f"'(1+0.16*between(t,{z0:.2f},{z1:.2f}))'"
    # 2) layout
    if layout == "pip":
        fc = facecam
        cam_w = int(W * 0.9) // 2 * 2
        cam_h = int(cam_w * fc["h"] / fc["w"]) // 2 * 2
        cam_y = 150
        gx = _game_x(fc, *src_size)
        cw = int(src_size[1] * 9 / 16)
        camf = f"crop={fc['w']}:{fc['h']}:{fc['x']}:{fc['y']},scale={cam_w}:{cam_h}"
        if zoom:
            camf += f",scale=w='{cam_w}*{zoom[1:-1]}':h=-2:eval=frame,crop={cam_w}:{cam_h}"
        vf = (f"[vc]split[a][b];[b]crop={cw}:ih:{gx}:0,scale={W}:{H},setsar=1[bg];"
              f"[a]{camf},pad={cam_w + 12}:{cam_h + 12}:6:6:white,setsar=1[cam];"
              f"[bg][cam]overlay=(W-w)/2:{cam_y},ass=subs.ass[v]")
        hook_y, cap_y = cam_y + cam_h + 90, int(H * 0.66)
    elif layout == "split":
        fc, cam = facecam, r["facecam_height"]
        gh = H - cam
        camf = f"crop={fc['w']}:{fc['h']}:{fc['x']}:{fc['y']},scale={W}:{cam}:force_original_aspect_ratio=increase,crop={W}:{cam}"
        if zoom:
            camf += f",scale=w='{W}*{zoom[1:-1]}':h=-2:eval=frame,crop={W}:{cam}"
        vf = (f"[vc]split[a][b];[a]{camf},setsar=1[cam];"
              f"[b]crop='min(iw,ih*{W}/{gh})':ih,scale={W}:{gh},setsar=1[game];[cam][game]vstack,ass=subs.ass[v]")
        hook_y, cap_y = cam, cam + gh * 2 // 3
    else:
        vf = (f"[vc]split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
              f"boxblur=30:3,eq=brightness=-0.15[bg];[b]scale={W}:-2[fg];[bg][fg]overlay=0:(H-h)/2,setsar=1,ass=subs.ass[v]")
        hook_y, cap_y = H // 2 - W * 9 // 32 - 90, H // 2 + W * 9 // 32 + 150
    build_ass(words, dur, hook, folder / "subs.ass", hook_y, cap_y, segs, cta)
    inputs = ["-ss", f"{offset:.2f}", "-t", f"{(segs[-1][1] if segs else dur) + 0.05:.2f}", "-i", str(Path(src).resolve())]
    if narration_mp3:
        hs = r["hook_seconds"]
        inputs += ["-i", str(Path(narration_mp3).resolve())]
        af = (f";[ac]volume='if(lt(t,{hs}),0.3,1)':eval=frame[o];[1:a]volume=1.6[n];"
              f"[o][n]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5[aout]")
    else:
        af = ";[ac]loudnorm=I=-14:TP=-1.5[aout]"
    enc, enc_args = video_encoder()
    run([ffmpeg(), "-y", "-v", "error", *inputs, "-filter_complex", pre + vf + af, "-map", "[v]", "-map", "[aout]",
         "-c:v", enc, *enc_args, "-r", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", "clip.mp4"], cwd=folder)
    run([ffmpeg(), "-y", "-v", "error", "-ss", "1", "-i", "clip.mp4", "-frames:v", "1", "-vf", "scale=360:-2,format=yuvj420p",
         "thumb.jpg"], cwd=folder)
    try:  # capa é opcional: falhar aqui não derruba o corte
        make_cover(folder, title or hook, (zoom_at or 1.0) + 0.3)
    except Exception as e:
        log.warning(f"capa não gerada: {str(e)[:150]}")
    return dur


def make_cover(folder: Path, text, at):
    """Capa (aba Shorts, busca, sugeridos): frame do pico da reação + 2 linhas de texto, template fixo."""
    words = "".join(ch for ch in text.upper() if ord(ch) < 0x2000).split()  # sem emoji (a fonte não tem)
    half = (len(words) + 1) // 2
    lines = [" ".join(words[:half]), " ".join(words[half:])]
    font = CFG["render"]["font"]
    fs = min(110, int(1350 / max(len(max(lines, key=len)), 1)))  # cabe na largura
    txt = ",".join(f"drawtext=text='{_esc(l).replace(chr(39), '').replace(':', '')}':font='{font}':fontsize={fs}:fontcolor=white:"
                   f"borderw=8:bordercolor=black:x=(w-tw)/2:y=h*0.745+{i * int(fs * 1.2)}" for i, l in enumerate(lines) if l)
    run([ffmpeg(), "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", "clip.mp4", "-frames:v", "1",
         "-vf", f"drawbox=y=ih*0.72:w=iw:h=ih*0.2:color=0x5b2bd6@0.85:t=fill,{txt},scale=720:1280,format=yuvj420p",
         "-q:v", "3", "cover.jpg"], cwd=folder)


def compile_ranked(clips, out: Path, hook):
    """Compilação estilo ranking (#3 -> #1) a partir de cortes já renderizados."""
    r = CFG["render"]
    W = r["width"]
    k = len(clips)
    parts, labels = "", ""
    for i, c in enumerate(clips):
        rank = k - i
        parts += (f"[{i}:v]scale={W}:{r['height']},setsar=1,fps=30,drawbox=x=40:y=40:w=170:h=120:color=black@0.75:t=fill,"
                  f"drawtext=text='#{rank}':x=60:y=52:fontsize=92:fontcolor=yellow:font='{r['font']}'[v{i}];"
                  f"[{i}:a]aresample=48000[a{i}];")
        labels += f"[v{i}][a{i}]"
    fc = parts + labels + f"concat=n={k}:v=1:a=1[vc][ac];[vc]ass=subs.ass[v];[ac]loudnorm=I=-14:TP=-1.5[aout]"
    total = sum(c["dur"] for c in clips)
    build_ass([], total, hook, out / "subs.ass", r["height"] // 2, r["height"] - 300)
    inputs = sum((["-i", str(Path(c["path"]).resolve())] for c in clips), [])
    enc, enc_args = video_encoder()
    run([ffmpeg(), "-y", "-v", "error", *inputs, "-filter_complex", fc, "-map", "[v]", "-map", "[aout]",
         "-c:v", enc, *enc_args, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
         "clip.mp4"], cwd=out)
    run([ffmpeg(), "-y", "-v", "error", "-ss", "1", "-i", "clip.mp4", "-frames:v", "1", "-vf", "scale=360:-2,format=yuvj420p",
         "thumb.jpg"], cwd=out)
    return total
