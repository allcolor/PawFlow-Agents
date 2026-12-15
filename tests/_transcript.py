"""Test-only reader of a small test conversation's whole transcript.

ConversationStore deliberately has no whole-transcript loader (a 13 GB
conversation OOM-killed the server on 2026-12-15). Tests still need to
assert on every message of their tiny fixtures; this walks the same bounded
windows production code uses and is never imported outside ``tests/``.
"""

from typing import Any, Dict, List, Optional


def transcript(store: Any, cid: str, user_id: str = "") -> Optional[List[Dict[str, Any]]]:
    """Every display message of ``cid``, or None when it is missing or not
    readable by ``user_id`` (the contract of the removed loader)."""
    if not store.readable_by(cid, user_id):
        return None
    return [message for _start, window in store.iter_display_windows(cid)
            for message in window]
