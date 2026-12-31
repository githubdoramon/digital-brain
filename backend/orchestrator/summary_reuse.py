"""Short-lived reuse of a successful generation, never a source of readable summaries."""

import hashlib
import json
import threading
import time
from collections import OrderedDict

_lock = threading.Lock()
_recent = OrderedDict()


def fingerprint(facts, pins, rules):
    # Manifests may change without changing the model input. The publisher
    # must validate the newly loaded manifests and pin them in its transaction.
    data = [facts, [pin[:3] for pin in pins], rules]
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).digest()


def _key(row):
    return row["user_email"], row["subject_node"]


def lookup(row, digest):
    with _lock:
        now = time.monotonic()
        for key in [key for key, entry in _recent.items() if entry[0] <= now]:
            del _recent[key]
        item = _recent.get(_key(row))
        if item:
            _, version, previous, text = item
            if version == row["rendered_version"] and previous == digest:
                return text
    return None


def published(row, digest, text, *, reused):
    """Call only after commit. Re-publication never extends the original lifetime."""
    _remember(_key(row), row["version"], digest, text, reused)


def deferred(row, digest, text):
    """Keep generated text private until a new claim can verify and publish it."""
    _remember(_key(row), row["rendered_version"], digest, text, False)


def _remember(key, version, digest, text, reused):
    with _lock:
        old = _recent.get(key)
        if old and old[1] > version:
            return
        _recent.pop(key, None)
        now = time.monotonic()
        if reused and not old:
            return
        expiry = old[0] if reused else now + 900
        if text and expiry > now:
            _recent[key] = (expiry, version, digest, text)
        while len(_recent) > 256:
            _recent.popitem(last=False)
