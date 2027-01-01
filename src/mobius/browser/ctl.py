"""Tiny CLI bridge: reads JSON from stdin, forwards to browser daemon Unix socket, prints JSON."""

from __future__ import annotations

import os
import socket
import sys

SOCKET_PATH = os.environ.get("MOBIUS_BROWSER_SOCK", "/tmp/mobius-browser.sock")  # noqa: S108


def main() -> None:
    payload = sys.stdin.buffer.read()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(60.0)
        sock.connect(SOCKET_PATH)
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    sys.stdout.buffer.write(b"".join(chunks))


if __name__ == "__main__":
    main()
