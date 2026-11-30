"""Run the web service: python -m jme"""
from __future__ import annotations

import signal
import sys
import threading

from .config import Config
from .jellyfin import Jellyfin
from .server import log, make_server
from .service import Service
from .sessions import SessionStore
from .store import Store


def build(cfg: Config):
    store = Store(cfg.data_dir)
    jf = Jellyfin(cfg.jellyfin_url, cfg.read_api_key(), concurrency=cfg.jellyfin_concurrency)
    sessions = SessionStore(cfg.session_idle_seconds, cfg.session_absolute_seconds)
    return Service(cfg, jf, store, sessions, log)


def main():
    cfg = Config.from_env()
    svc = build(cfg)
    server, _app = make_server(cfg, svc)
    stop = threading.Event()

    def maintenance():
        ticks = 0
        while not stop.wait(60):
            ticks += 1
            try:
                if ticks % 1440 == 1:  # daily retention purge (first run one minute after start)
                    removed = svc.maintenance()
                    log("maintenance", purged_audit_rows=removed)
                else:
                    for s in svc.sessions.sweep():
                        svc.jf.logout(s.token, s.device_id)
            except Exception as exc:  # never let maintenance kill the service
                log("maintenance_error", error=type(exc).__name__)

    threading.Thread(target=maintenance, name="maintenance", daemon=True).start()

    def shutdown(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log("start", version=__import__("jme").__version__,
        listen=cfg.socket_path or f"{cfg.listen_host}:{server.server_address[1]}",
        review_required=sorted(cfg.review_required_operations), identity_required=cfg.require_tailscale_identity)
    server.serve_forever(poll_interval=1.0)
    for s in svc.sessions.all():  # end Jellyfin sessions on clean shutdown
        svc.jf.logout(s.token, s.device_id)
    svc.store.close()
    log("stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
