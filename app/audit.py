"""Append-only audit log. Records who/what/when only; never document contents or field values."""
import json
import threading
from datetime import datetime, timezone

from . import config

_lock = threading.Lock()


def log(user: str, action: str, **meta) -> None:
    # Only allow non-sensitive metadata types.
    safe = {k: v for k, v in meta.items() if isinstance(v, (int, float, bool)) or k in _SAFE_STR_KEYS}
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "user": user, "action": action, **safe}
    with _lock:
        config.AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(config.AUDIT_LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")


# String metadata that is known not to contain PII.
_SAFE_STR_KEYS = {"result", "file_type"}
