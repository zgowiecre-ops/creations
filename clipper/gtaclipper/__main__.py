"""GTA Clipper: abre o painel e roda o agendador. Uso: GTAClipper [serve|--background|run|selftest]."""
import socket
import sys
import threading
import webbrowser


def _port_busy(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv and not argv[0].startswith("-") else "serve"
    if cmd == "selftest":
        from .selftest import main as st
        return st()
    from .core import CFG, log
    port = CFG["server"]["port"]
    if cmd == "run":  # um ciclo e sai (útil para testes/tarefas agendadas externas)
        from . import pipeline
        pipeline.run_jobs(pipeline.daily_jobs())
        return 0
    if _port_busy(port):  # já está aberto: só mostra o painel
        webbrowser.open(f"http://localhost:{port}")
        return 0
    from . import pipeline, web
    threading.Thread(target=pipeline.scheduler, daemon=True).start()
    if "--background" not in argv:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    log.info("GTA Clipper iniciado")
    web.serve(port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
