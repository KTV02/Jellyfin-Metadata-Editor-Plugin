"""Container health check: GET /healthz over the configured socket or TCP port.

Used by the Docker HEALTHCHECK so it works in both listening modes.
"""
from __future__ import annotations

import http.client
import os
import socket
import sys


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def main() -> int:
    path = os.environ.get("JME_SOCKET")
    if path:
        conn = _UnixConnection(path)
    else:
        port = int(os.environ.get("JME_LISTEN_PORT") or 0)
        if not port:
            return 1
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/healthz", headers={"Host": "health"})
        return 0 if conn.getresponse().status == 200 else 1
    except OSError:
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
