"""LLM egress through a user's relay: service settings, tokens, proxy URLs.

An LLM service may name an *egress relay*. Every outbound connection of that
service -- the CLI in its container (inference, OAuth, telemetry, web fetch),
the interactive MITM's upstream, and the server-side Python providers -- then
goes through PawFlow's CONNECT proxy (``services.llm_egress_proxy``), which
asks the relay to open the TCP connection from the user's machine. TLS stays
end to end; DNS resolution happens on the relay side.

Service config keys:
  egress_relay         relay id, or an expression such as the conversation's
                       relay (``core.relay_proxy_url.CONV_RELAY_EXPR``).
                       Empty = off.
  egress_relay_local   true (default): connect from the relay's host;
                       false: from the relay container.
  egress_fallback      false (default): when the relay cannot open the
                       connection, the call fails. true: it goes out directly
                       from the PawFlow server instead.

The proxy credential is a stateless HMAC token binding user, conversation,
relay and mode. CLI containers outlive server restarts, so an in-memory token
would stop working after one; a signed one keeps working and rotates with the
master key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, Optional

_TOKEN_DOMAIN = b"llm-egress-proxy"
_TOKEN_VERSION = "v1"  # nosec B105 - token format version, not a secret.
PROXY_USERNAME = "pawflow"


@dataclass(frozen=True)
class EgressSettings:
    """Resolved egress configuration of one LLM service."""

    relay_id: str
    via_host: bool = True
    fallback: bool = False


@dataclass(frozen=True)
class EgressClaims:
    """What a verified proxy token grants."""

    user_id: str
    conv_id: str
    relay_id: str
    via_host: bool
    fallback: bool


def _as_bool(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off"}


def settings_from_config(get: Callable[[str, object], object], *,
                         user_id: str = "",
                         conversation_id: str = "") -> Optional[EgressSettings]:
    """Read the egress keys through ``get(key, default)``; None when off."""
    raw = get("egress_relay", "")
    # Only a real string configures egress (test doubles return mocks).
    raw = raw.strip() if isinstance(raw, str) else ""
    if not raw:
        return None
    if "${" in raw:
        from core.expression import resolve_expression
        raw = str(resolve_expression(
            raw, owner=user_id or None,
            conversation_id=conversation_id or None) or "").strip()
        if not raw or "${" in raw:
            raise ValueError(
                "egress_relay did not resolve to a relay id for this "
                "conversation")
    return EgressSettings(
        relay_id=raw,
        via_host=_as_bool(get("egress_relay_local", None), True),
        fallback=_as_bool(get("egress_fallback", None), False),
    )


def settings_for_client(client, *, user_id: str = "",
                        conversation_id: str = "") -> Optional[EgressSettings]:
    """Egress settings of an LLMClient-like object (``_cfg``), or None."""
    getter = getattr(client, "_cfg", None)
    if not callable(getter):
        return None
    return settings_from_config(
        getter,
        user_id=user_id or getattr(client, "_user_id", "") or "",
        conversation_id=(conversation_id
                         or getattr(client, "_conversation_id", "") or ""))


def signature(settings: Optional[EgressSettings]) -> str:
    """Stable string identifying an egress setup ("" when off).

    A live CLI session launched with another signature must be recreated:
    its proxy environment is fixed at launch.
    """
    if settings is None:
        return ""
    return (f"{settings.relay_id}|host={int(settings.via_host)}"
            f"|fallback={int(settings.fallback)}")


def settings_for_service(service_id: str, *, user_id: str = "",
                         conversation_id: str = "") -> Optional[EgressSettings]:
    """Egress settings of a service definition (LLM service or OAuth pool).

    Used where only a service id is known, e.g. a token refresh: it follows
    the egress of the service it names, the LLM service or the credential
    pool itself.
    """
    if not service_id:
        return None
    from services.llm_credential_oauth import get_service_def
    sdef = get_service_def(service_id, user_id=user_id, conv_id=conversation_id)
    config = getattr(sdef, "config", None) or {}
    return settings_from_config(
        lambda key, default=None: config.get(key, default),
        user_id=user_id, conversation_id=conversation_id)


def server_proxy_url_for_service(service_id: str, *, user_id: str = "",
                                 conversation_id: str = "") -> str:
    """Loopback proxy URL for server-side calls of a service ("" = direct)."""
    settings = settings_for_service(
        service_id, user_id=user_id, conversation_id=conversation_id)
    if settings is None:
        return ""
    return proxy_url(user_id, conversation_id, settings, for_container=False)


def refresh_egress_kwargs(service_id: str, *, user_id: str = "",
                          conversation_id: str = "") -> Dict[str, str]:
    """``{"egress_proxy": url}`` for a token refresh, or ``{}`` when direct."""
    url = server_proxy_url_for_service(
        service_id, user_id=user_id, conversation_id=conversation_id)
    return {"egress_proxy": url} if url else {}


def https_connection(host: str, port: int = 443, *, egress_proxy: str = "",
                     timeout: float = 15):
    """``http.client.HTTPSConnection`` to host, tunnelled when egress is set.

    TLS (and certificate verification for ``host``) stays end to end: the
    proxy only carries the CONNECT tunnel.
    """
    import http.client
    import ssl
    from urllib.parse import unquote, urlsplit
    context = ssl.create_default_context()
    if not egress_proxy:
        return http.client.HTTPSConnection(host, port, context=context,
                                           timeout=timeout)
    parts = urlsplit(egress_proxy)
    conn = http.client.HTTPSConnection(parts.hostname, parts.port,
                                       context=context, timeout=timeout)
    conn.set_tunnel(host, port, headers=_tunnel_headers(parts, unquote))
    return conn


def _tunnel_headers(parts, unquote) -> Dict[str, str]:
    credentials = base64.b64encode(
        f"{unquote(parts.username or '')}:{unquote(parts.password or '')}"
        .encode("utf-8")).decode("ascii")
    return {"Proxy-Authorization": f"Basic {credentials}"}


def _is_local_target(host: str) -> bool:
    """Targets that never go through egress: loopback, LAN, PawFlow itself.

    A relay-proxy base URL points at PawFlow's private listener; the relay
    refuses non-public egress targets anyway.
    """
    import ipaddress
    host = (host or "").strip("[]").lower()
    if (host in {"localhost", "host.docker.internal"}
            or host.endswith(".localhost")):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_reserved or addr.is_unspecified)


def api_connection(client, scheme: str, host: str, port: Optional[int], *,
                   timeout=None, context=None, user_id: str = "",
                   conversation_id: str = ""):
    """HTTP(S) connection of an API provider, tunnelled when egress is set.

    Same objects as before (``http.client``) so callers keep their streaming
    code; with egress the connection CONNECTs through the loopback proxy and
    TLS still verifies ``host`` end to end.
    """
    import http.client
    from urllib.parse import unquote, urlsplit
    https = scheme == "https"
    egress_proxy = ""
    if not _is_local_target(host):
        user_id = user_id or getattr(client, "_user_id", "") or ""
        conversation_id = (conversation_id
                           or getattr(client, "_conversation_id", "") or "")
        settings = settings_for_client(
            client, user_id=user_id, conversation_id=conversation_id)
        if settings is not None:
            egress_proxy = proxy_url(user_id, conversation_id, settings,
                                     for_container=False)
    if not egress_proxy:
        if https:
            return http.client.HTTPSConnection(host, port, timeout=timeout,
                                               context=context)
        return http.client.HTTPConnection(host, port, timeout=timeout)
    parts = urlsplit(egress_proxy)
    if https:
        conn = http.client.HTTPSConnection(parts.hostname, parts.port,
                                           timeout=timeout, context=context)
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port,
                                          timeout=timeout)
    conn.set_tunnel(host, port or (443 if https else 80),
                    headers=_tunnel_headers(parts, unquote))
    return conn


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signing_key() -> bytes:
    from core.secrets import get_secrets_manager
    return get_secrets_manager().derive_subkey(_TOKEN_DOMAIN)


def mint_token(user_id: str, conv_id: str, settings: EgressSettings) -> str:
    """Sign a proxy token for (user, conversation, relay, mode)."""
    if not user_id:
        raise ValueError("egress token requires user_id")
    if not settings or not settings.relay_id:
        raise ValueError("egress token requires a relay id")
    body = _b64(json.dumps({
        "u": user_id, "c": conv_id or "", "r": settings.relay_id,
        "h": bool(settings.via_host), "f": bool(settings.fallback),
    }, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signed = f"{_TOKEN_VERSION}.{body}"
    sig = hmac.new(_signing_key(), signed.encode("ascii"), hashlib.sha256)
    return f"{signed}.{_b64(sig.digest())}"


def verify_token(token: str) -> Optional[EgressClaims]:
    """Return the claims of a valid token, else None."""
    try:
        version, body, sig = str(token or "").split(".")
    except ValueError:
        return None
    if version != _TOKEN_VERSION:
        return None
    expected = hmac.new(_signing_key(), f"{version}.{body}".encode("ascii"),
                        hashlib.sha256).digest()
    try:
        if not hmac.compare_digest(expected, _unb64(sig)):
            return None
        data = json.loads(_unb64(body))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not data.get("u") or not data.get("r"):
        return None
    return EgressClaims(
        user_id=str(data["u"]), conv_id=str(data.get("c") or ""),
        relay_id=str(data["r"]), via_host=bool(data.get("h")),
        fallback=bool(data.get("f")))


def _listener_port() -> int:
    """Port of the main HTTP listener, which also serves CONNECT."""
    from services import http_listener_service as _hl_mod
    instances = getattr(_hl_mod, "_instances", None) or {}
    if not instances:
        raise RuntimeError("No HTTP listener running -- egress proxy unavailable")
    public = [port for port in instances if port != 19895]
    return int(public[0] if public else next(iter(instances)))


def proxy_url(user_id: str, conv_id: str, settings: EgressSettings, *,
              for_container: bool) -> str:
    """``http://pawflow:<token>@<host>:<port>`` for HTTP(S)_PROXY.

    ``for_container``: reached from a CLI container (Docker host address);
    otherwise from the PawFlow process itself (loopback).
    """
    if for_container:
        from core.docker_utils import get_host_ip
        host = get_host_ip()
    else:
        host = "127.0.0.1"
    token = mint_token(user_id, conv_id, settings)
    return f"http://{PROXY_USERNAME}:{token}@{host}:{_listener_port()}"


def no_proxy_hosts(extra: Iterable[str] = ()) -> str:
    """NO_PROXY for a CLI container: PawFlow's own endpoints stay direct."""
    from core.docker_utils import get_host_ip
    hosts = ["localhost", "127.0.0.1", "::1", "host.docker.internal",
             get_host_ip()]
    for host in extra:
        host = str(host or "").strip()
        if host:
            hosts.append(host)
    seen = []
    for host in hosts:
        if host not in seen:
            seen.append(host)
    return ",".join(seen)


def client_proxy_env(client, *, for_container: bool, user_id: str = "",
                     conversation_id: str = "",
                     extra_no_proxy: Iterable[str] = ()) -> Dict[str, str]:
    """Proxy environment for a CLI process of ``client``; empty when off.

    ``for_container``: the process runs in a CLI container; otherwise it runs
    on the PawFlow host itself (generic ACP command) and uses loopback.
    """
    user_id = user_id or getattr(client, "_user_id", "") or ""
    conversation_id = (conversation_id
                       or getattr(client, "_conversation_id", "") or "")
    settings = settings_for_client(
        client, user_id=user_id, conversation_id=conversation_id)
    if settings is None:
        return {}
    if for_container:
        return container_proxy_env(user_id, conversation_id, settings,
                                   extra_no_proxy=extra_no_proxy)
    url = proxy_url(user_id, conversation_id, settings, for_container=False)
    no_proxy = ",".join(["localhost", "127.0.0.1", "::1",
                         *[h for h in extra_no_proxy if h]])
    return {
        "HTTPS_PROXY": url, "https_proxy": url,
        "HTTP_PROXY": url, "http_proxy": url,
        "NO_PROXY": no_proxy, "no_proxy": no_proxy,
    }


def container_proxy_env(user_id: str, conv_id: str,
                        settings: Optional[EgressSettings], *,
                        extra_no_proxy: Iterable[str] = ()) -> Dict[str, str]:
    """Proxy environment for a CLI container; empty when egress is off."""
    if settings is None:
        return {}
    url = proxy_url(user_id, conv_id, settings, for_container=True)
    no_proxy = no_proxy_hosts(extra_no_proxy)
    return {
        "HTTPS_PROXY": url, "https_proxy": url,
        "HTTP_PROXY": url, "http_proxy": url,
        "NO_PROXY": no_proxy, "no_proxy": no_proxy,
    }
