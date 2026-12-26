"""
Remembers a scheduling request that is waiting for the sender's timezone.

When the assistant doesn't know someone's timezone it asks instead of guessing. The
original email is kept here (on the persistent disk) until they answer, then the
request is picked up and booked. Each sender has at most one waiting request, it
expires after 7 days, and it is deleted the moment it is used.
"""

import json
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

PENDING_TTL_SECONDS = 7 * 24 * 3600
MAX_BODY_CHARS = 5000
_lock = threading.Lock()


def _file() -> str:
    return os.path.join(os.environ.get("DATA_DIR", "/opt/render/project/src/data"), "pending_requests.json")


def _load() -> dict:
    try:
        with open(_file()) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Could not read pending requests: {e}")
        return {}


def _save(data: dict):
    path = _file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, default=str)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _fresh(entry: dict) -> bool:
    return time.time() - entry.get("saved_at", 0) < PENDING_TTL_SECONDS


def save_pending(email: str, parsed: dict, kind: str = "timezone"):
    """Keep this sender's request until they answer our question (replaces an older one).
    `kind` is what we asked: "timezone" or "holiday"."""
    parsed = dict(parsed)
    if isinstance(parsed.get("body"), str):
        parsed["body"] = parsed["body"][:MAX_BODY_CHARS]
    with _lock:
        data = {k: v for k, v in _load().items() if _fresh(v)}
        data[email.lower()] = {"saved_at": time.time(), "parsed": parsed, "kind": kind}
        _save(data)


def pop_pending(email: str, kind: str = "timezone"):
    """Return and delete this sender's waiting request of this kind (None if there isn't a fresh one)."""
    with _lock:
        data = _load()
        entry = data.get(email.lower())
        if entry is not None and entry.get("kind", "timezone") != kind:
            return None
        data.pop(email.lower(), None)
        if entry is not None:
            _save({k: v for k, v in data.items() if _fresh(v)})
    if entry and _fresh(entry):
        return entry["parsed"]
    return None