"""Metadata-only JSONL event sink for the ingress proxy.

Fixed schema, one JSON object per line: ts, kind, session, server, port,
method, rpc_method, tool, rpc_id, job_id, status, permission, permission_id,
exit, latency_ms, bytes, truncated, unparsed, payload. Only these keys are
ever persisted; free-form payload fields (args, output, tokens, file contents)
are dropped on emit, and every string value is masked through
rdm.redact.redact_text before encoding. The payload key carries the action
result dict, pre-redacted and size-capped by the emitter (rdm.ui.control).
Best-effort: OS and encode errors are swallowed, never raised into the proxy.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import pathlib
import tempfile
import time
from typing import Any

from rdm.proxy import access_log
from rdm.redact import redact_text

_log = logging.getLogger("rdm.events.sink")

# In-memory fallback ring: every emitted event lands here before the disk
# write is attempted, so a dead/full/unwritable events file never erases the
# feedback trail entirely.  ``degraded()`` flips True on the first disk
# failure and stays latched for the process lifetime; callers surface it as
# ``eventsDegraded`` so the UI can warn instead of silently showing nothing.
_FALLBACK: collections.deque[dict[str, Any]] = collections.deque(maxlen=200)
_degraded = False
_warned = False


def degraded() -> bool:
    """True once any disk write of the event log has failed in this process."""
    return _degraded


def fallback_events() -> list[dict[str, Any]]:
    """Recent events held in memory, oldest first (survives disk failure)."""
    return list(_FALLBACK)

_FIELDS = frozenset(
    (
        "ts",
        "kind",
        "session",
        "server",
        "port",
        "method",
        "rpc_method",
        "tool",
        "rpc_id",
        "job_id",
        "status",
        "permission",
        "permission_id",
        "exit",
        "latency_ms",
        "bytes",
        "truncated",
        "unparsed",
        "payload",
    )
)


def default_events_path() -> pathlib.Path:
    override = os.environ.get("RDM_EVENTS_PATH")
    if override:
        return pathlib.Path(override)
    return pathlib.Path(tempfile.gettempdir()) / "rdm-ingress" / "events.jsonl"


def emit(event: dict[str, Any]) -> None:
    global _degraded, _warned
    event.setdefault("ts", time.time())
    try:
        clean = {
            key: redact_text(value) if isinstance(value, str) else value
            for key, value in event.items()
            if key in _FIELDS
        }
    except (OSError, UnicodeError):
        return
    _FALLBACK.append(clean)
    try:
        access_log.append_text(default_events_path(), json.dumps(clean, ensure_ascii=False) + "\n")
    except (OSError, UnicodeError) as exc:
        _degraded = True
        if not _warned:
            _warned = True
            _log.warning("event log disk write failed; events degraded to memory-only: %s", exc)


def cleanup(days: int = access_log.RETENTION_DAYS) -> list[str]:
    return access_log.apply_retention(default_events_path(), days)
