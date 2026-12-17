"""CONNECT through PawFlow's LLM egress proxy (stdlib only).

Copied into CLI containers next to the MITM proxies
(``cc_interactive_proxy.py``, ``ag_observer_proxy.py``). When the service
routes its traffic through the user's relay (docs/LLM_EGRESS_RELAY.md), the
proxy's upstream connection is a CONNECT tunnel: the relay resolves and
connects, this side never resolves the vendor name.
"""

import base64
import socket
from urllib.parse import unquote, urlsplit


def connect_via_egress_proxy(proxy_url: str, host: str, port: int,
                             timeout: float = 30):
    """Return a raw socket tunnelled to host:port, or raise ConnectionError.

    A refusal (relay down without fallback, non-public target) raises with
    the proxy's explanation so it reaches the CLI as an upstream error.
    """
    parts = urlsplit(proxy_url)
    if parts.scheme != "http" or not parts.hostname or not parts.port:
        raise ConnectionError("invalid PAWFLOW_EGRESS_PROXY")
    raw = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
    try:
        credentials = base64.b64encode(
            f"{unquote(parts.username or '')}:{unquote(parts.password or '')}"
            .encode("utf-8")).decode("ascii")
        raw.sendall((
            f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Proxy-Authorization: Basic {credentials}\r\n\r\n").encode("latin-1"))
        head = b""
        # Byte by byte: what follows the head is the tunnel itself.
        while not head.endswith(b"\r\n\r\n"):
            chunk = raw.recv(1)
            if not chunk:
                raise ConnectionError("egress proxy closed during CONNECT")
            head += chunk
            if len(head) > 65536:
                raise ConnectionError("egress proxy response too large")
        status = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        if status.split(" ")[1:2] != ["200"]:
            detail = b""
            try:
                raw.settimeout(2)
                detail = raw.recv(4096)
            except OSError:
                pass
            raise ConnectionError(
                f"egress proxy refused {host}:{port}: {status} "
                f"{detail.decode('utf-8', errors='replace')}".strip())
        raw.settimeout(None)
        return raw
    except Exception:
        raw.close()
        raise
