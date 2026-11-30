"""Monta o Short 1080x1920: facecam em cima + gameplay embaixo (ou tela cheia com fundo desfocado)."""
from pathlib import Path

from .core import CFG, ffmpeg, run, video_encoder


def _t(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _esc(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def build_ass(words, dur, hook, path: Path, hook_y):
    r = CFG["render"]
    W, H = r["width"], r["height"]
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{r['font']},86,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,3,5,60,60,0,1
Style: Hook,{r['font']},74,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,18,0,5,70,70,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = [f"Dialogue: 2,{_t(0)},{_t(r['hook_seconds'])},Hook,,0,0,0,,"
          f"{{\\pos({W // 2},{hook_y})\\fscx70\\fscy70\\t(0,160,\\fscx100\\fscy100)}}{_esc(hook.upper())}"]
    seg = [w for w in words if 0 <= w["s"] < dur and w["t"].strip()]
    n = r["caption_words"]
    ypos = hook_y + (H - hook_y) * 2 // 3
    for i in range(0, len(seg), n):
        grp = seg[i:i + n]
        for j, w in enumerate(grp):
            s = w["s"]
            e = min(dur, grp[j + 1]["s"] if j + 1 < len(grp) else w["e"] + 0.15)
            txt = " ".join(("{\\c&H00FFFF&}" + _esc(x["t"]).upper() + "{\\c&HFFFFFF&}") if k == j
                           else _esc(x["t"]).upper() for k, x in enumerate(grp))
            ev.append(f"Dialogue: 1,{_t(s)},{_t(e)},Cap,,0,0,0,,{{\\pos({W // 2},{ypos})}}{txt}")
    path.write_text(head + "\n".join(ev) + "\n", encoding="utf-8")


def render(src: Path, offset: float, dur: float, folder: Path, words, hook, facecam=None, narration_mp3=None):
    """src: trecho baixado; offset: início do corte dentro dele; words com tempo relativo ao corte."""
    r = CFG["render"]
    W, H, cam = r["width"], r["height"], r["facecam_height"]
    gh = H - cam
    if facecam:
        fc = facecam
        hook_y = cam
        vf = (f"[0:v]split[a][b];"
              f"[a]crop={fc['w']}:{fc['h']}:{fc['x']}:{fc['y']},scale={W}:{cam}:force_original_aspect_ratio=increase,"
              f"crop={W}:{cam},setsar=1[cam];"
              f"[b]crop='min(iw,ih*{W}/{gh})':ih,scale={W}:{gh},setsar=1[game];"
              f"[cam][game]vstack,ass=subs.ass[v]")
    else:  # sem webcam: jogo inteiro no meio, fundo desfocado
        hook_y = H // 2 - W * 9 // 32 - 80
        vf = (f"[0:v]split[a][b];"
              f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=30:3,eq=brightness=-0.15[bg];"
              f"[b]scale={W}:-2[fg];[bg][fg]overlay=0:(H-h)/2,setsar=1,ass=subs.ass[v]")
    build_ass(words, dur, hook, folder / "subs.ass", hook_y)
    inputs = ["-ss", f"{offset:.2f}", "-t", f"{dur:.2f}", "-i", str(Path(src).resolve())]
    if narration_mp3:
        hs = r["hook_seconds"]
        inputs += ["-i", str(Path(narration_mp3).resolve())]
        af = (f";[0:a]volume='if(lt(t,{hs}),0.3,1)':eval=frame[o];[1:a]volume=1.6[n];"
              f"[o][n]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5[aout]")
    else:
        af = ";[0:a]loudnorm=I=-14:TP=-1.5[aout]"
    enc, enc_args = video_encoder()
    run([ffmpeg(), "-y", "-v", "error", *inputs, "-filter_complex", vf + af, "-map", "[v]", "-map", "[aout]",
         "-c:v", enc, *enc_args, "-r", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", "clip.mp4"], cwd=folder)
    run([ffmpeg(), "-y", "-v", "error", "-ss", "1", "-i", "clip.mp4", "-frames:v", "1", "-vf", "scale=360:-2",
         "thumb.jpg"], cwd=folder)
