"""Capability token of one CLI container running on a relay host.

The container presents it to PawFlow (through the reverse runtime tunnel) to
mount its session view (``/ws/runtime-fs``). It names exactly one runtime:
its owner, conversation, agent, execution relay, the session view it may
mount (``VIEWS``) and an expiry. A runtime that is stopped is revoked, so a
copied token dies with its container.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from dataclasses import dataclass
from typing import Optional, Set

_TOKEN_DOMAIN = "pawflow-cli-runtime-token-v1"  # nosec B105 - key-derivation label.
_TOKEN_VERSION = "rt1"  # nosec B105 - token format version, not a secret.
DEFAULT_TTL_SECONDS = 7 * 24 * 3600

# Session views a runtime may mount. The server maps each name to fixed
# roots (services.runtime_fs_endpoint); no path ever comes from the token.
#   sessions    - union of the Claude/Codex/Gemini CLI session slots
#   antigravity - the Antigravity pool's session tree
#   opencode    - one OpenCode auth home + one runtime directory (scope
#                 "<home digest>:<runtime digest>")
#   native-acp  - one native ACP CLI home (scope "<home digest>")
VIEWS = ("sessions", "antigravity", "opencode", "native-acp")

_revoked: Set[str] = set()
_revoked_lock = threading.Lock()


@dataclass(frozen=True)
class RuntimeClaims:
    runtime_id: str
    user_id: str
    conv_id: str
    agent_name: str
    relay_id: str
    expires_at: float
    view: str = "sessions"
    # View-specific, signed selector of the directories served (digests).
    scope: str = ""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signing_key() -> bytes:
    from core.secrets import get_secrets_manager
    return get_secrets_manager().derive_subkey(_TOKEN_DOMAIN)


def mint_runtime_token(*, runtime_id: str, user_id: str, conv_id: str,
                       agent_name: str, relay_id: str,
                       view: str = "sessions",
                       scope: str = "",
                       ttl_seconds: float = DEFAULT_TTL_SECONDS,
                       now: Optional[float] = None) -> str:
    for name, value in (("runtime_id", runtime_id), ("user_id", user_id),
                        ("relay_id", relay_id)):
        if not value:
            raise ValueError(f"runtime token requires {name}")
    if view not in VIEWS:
        raise ValueError(f"unknown runtime session view: {view!r}")
    expires = (time.time() if now is None else now) + float(ttl_seconds)
    body = _b64(json.dumps({
        "i": runtime_id, "u": user_id, "c": conv_id or "",
        "a": agent_name or "", "r": relay_id, "v": view, "e": int(expires),
        "s": scope or "",
    }, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signed = f"{_TOKEN_VERSION}.{body}"
    sig = hmac.new(_signing_key(), signed.encode("ascii"), hashlib.sha256)
    return f"{signed}.{_b64(sig.digest())}"


def verify_runtime_token(token: str, *, runtime_id: str = "",
                         now: Optional[float] = None
                         ) -> Optional[RuntimeClaims]:
    """Claims of a valid, unexpired, unrevoked token, else None.

    ``runtime_id``, when given, must match the token's runtime (the id in
    the URL the token is presented on).
    """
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
    if not isinstance(data, dict) or not data.get("i") or not data.get("u"):
        return None
    view = str(data.get("v") or "")
    if view not in VIEWS:
        return None
    claims = RuntimeClaims(
        runtime_id=str(data["i"]), user_id=str(data["u"]),
        conv_id=str(data.get("c") or ""), agent_name=str(data.get("a") or ""),
        relay_id=str(data.get("r") or ""), expires_at=float(data.get("e") or 0),
        view=view, scope=str(data.get("s") or ""))
    if claims.expires_at <= (time.time() if now is None else now):
        return None
    if runtime_id and claims.runtime_id != runtime_id:
        return None
    with _revoked_lock:
        if claims.runtime_id in _revoked:
            return None
    return claims


def revoke_runtime(runtime_id: str) -> None:
    """Refuse every token of ``runtime_id`` from now on (container stopped)."""
    if runtime_id:
        with _revoked_lock:
            _revoked.add(runtime_id)
