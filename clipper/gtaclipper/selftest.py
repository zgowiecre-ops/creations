"""Autoteste do app empacotado: GTAClipper.exe selftest (usado no build e para diagnóstico)."""
import json
import os
import time
import traceback
from pathlib import Path


def main():
    from .core import DIRS, HOME, ensure_ffmpeg, ffmpeg, run, video_encoder, duration
    results, ok = [], True

    def check(name, fn):
        nonlocal ok
        t = time.time()
        try:
            info = fn()
            results.append(f"OK   {name} ({time.time() - t:.1f}s) {info or ''}")
        except Exception:
            ok = False
            results.append(f"FAIL {name}\n{traceback.format_exc()[-1500:]}")

    work = DIRS["work"] / "selftest"
    work.mkdir(parents=True, exist_ok=True)
    src = work / "src.mp4"

    check("ffmpeg", lambda: (ensure_ffmpeg(), ffmpeg())[1])
    check("encoder", lambda: video_encoder()[0])
    check("video de teste", lambda: run([ffmpeg(), "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=12",
                                          "-f", "lavfi", "-i", "sine=f=440:d=12", "-c:v", "libx264", "-preset", "ultrafast",
                                          "-c:a", "aac", "-shortest", str(src)]))

    def imports():
        import cv2, ctranslate2, faster_whisper, yt_dlp, googleapiclient.discovery, google_auth_oauthlib  # noqa
        from googleapiclient.discovery import build
        build("youtube", "v3", developerKey="x", static_discovery=True)
        return f"cv2 {cv2.__version__}, ct2 {ctranslate2.__version__}, yt-dlp {yt_dlp.version.__version__}"
    check("bibliotecas", imports)

    def face():
        from . import analysis
        analysis._faces(analysis._frames(src, n=4))
        return "YuNet carregado"
    check("detector de rosto", face)

    def loud():
        from . import analysis
        return f"{len(analysis.loudness(src))}s de áudio"
    check("análise de volume", loud)

    def whisper():
        from . import analysis
        from .core import CFG
        CFG["local_ai"]["cpu_model"] = os.environ.get("SELFTEST_WHISPER", "tiny.en")
        return f"{len(analysis.transcribe_local(src, 0, 5))} palavras"
    check("Whisper local", whisper)

    def render_both():
        from . import render
        words = [{"t": w, "s": i * 0.4, "e": i * 0.4 + 0.3} for i, w in enumerate("no way bro the cops".split())]
        clips = []
        for name, fc, segs in (("pip", {"x": 0, "y": 356, "w": 424, "h": 240}, [(0, 3.0), (4.0, 8.0)]),
                               ("full", None, None), ("pip2", {"x": 1500, "y": 0, "w": 420, "h": 236}, None)):
            out = work / name
            out.mkdir(exist_ok=True)
            d = render.render(src, 1.0, 8.0, out, words, "HE DIDNT EXPECT THIS", fc, segs=segs, zoom_at=2.0)
            assert duration(out / "clip.mp4") > d - 0.5
            clips.append({"path": out / "clip.mp4", "dur": d})
        rk = work / "ranking"
        rk.mkdir(exist_ok=True)
        render.compile_ranked(clips, rk, "RANKING THE CRAZIEST MOMENTS")
        assert duration(rk / "clip.mp4") > 15
        return "pip + cortes rápidos + zoom, tela cheia, ranking"
    check("render", render_both)

    def comp():
        from zoneinfo import ZoneInfo
        from . import compilations as C
        ZoneInfo("America/Sao_Paulo")
        w = [{"t": x, "s": 1 + j * 0.4, "e": 1.3 + j * 0.4} for j, x in enumerate("no way bro".split())]
        items = [{"id": f"t{i}", "streamer": "kaicenat", "name": "Test", "file": str(src), "dur": 12, "views": 10,
                  "label": f"Item {i}", "pov": "POV: test", "peak": 1.0, "end": 10, "words": w, "intensity": 8}
                 for i in range(3)]
        out = work / "comp"
        out.mkdir(exist_ok=True)
        C.build({"theme": "rage", "scope": "all", "series": "rage:all", "format": "top3", "items": items,
                 "order": "out_of_order", "title_tpl": C.TITLES[1], "palette": C.PALETTES[1]}, out, part=2)
        assert duration(out / "clip.mp4") > 20
        return "compilado top3 + Part 2 + fuso horário"
    check("compilados", comp)

    def claude():
        from . import ai
        return json.dumps(ai.claude_status())
    check("Claude Code (informativo)", claude)

    report = "\n".join(results)
    (DIRS["logs"] / "selftest.txt").write_text(report, encoding="utf-8")
    print(report)
    print("SELFTEST", "PASSED" if ok else "FAILED", "home:", HOME)
    return 0 if ok else 1
