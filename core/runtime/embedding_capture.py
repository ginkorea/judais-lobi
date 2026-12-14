"""Observe the bounded embedding projection MemoryBank actually consumes.

The existing host capture channel stores the request and first vector; no SDK
client, response object, credential or parallel local transcript is persisted.
The supplied client is independent of the selected chat backend, so its model
identity remains unobserved until a host-owned selection receipt is available.
"""
from datetime import datetime, timezone
import time
import uuid

from core.runtime.capture import CaptureUnavailable, decode, encode


def _live(scope):
    from core.runtime.capture_scope import active_capture
    if active_capture() is not scope:
        raise CaptureUnavailable()
    scope.budget.require_live()


def _save(scope, family, payload):
    try:
        _live(scope)
        raw = decode(encode(payload))
        clean = decode(encode(scope.port.record(family, raw)))
        _live(scope)
        if set(clean) != set(raw) or any(clean[k] != raw[k] for k in
                ("capture_id", "at", "kind") if k in raw):
            raise CaptureUnavailable()
        return clean
    except Exception:
        raise CaptureUnavailable() from None


def embedding(scope, client, *, text, model):
    """One request, one execution; capture faults never become lexical fallback."""
    _live(scope)
    if not isinstance(text, str) or not text.strip() or not isinstance(model, str):
        raise CaptureUnavailable()
    # Mask the complete input before slicing: a cut through a credential or a
    # protected name must not turn its otherwise-recognizable suffix into data.
    projected = scope.project("embedding.input", {"input": text})
    if not isinstance(projected["input"], str) or not projected["input"].strip():
        raise CaptureUnavailable()
    request = {"input": projected["input"][:8000], "model": model}
    identity = uuid.uuid4().hex
    def envelope():
        return {"capture_id": identity, "at": datetime.now(timezone.utc).isoformat(),
                "kind": "embedding"}
    _save(scope, "embedding.request", {**envelope(), "request": request})
    began = time.monotonic()
    try:
        response = client.embeddings.create(**request)
    except BaseException:
        _save(scope, "embedding.failed", {**envelope(), "outcome": "failed"})
        raise
    _live(scope)
    try:
        # This is the whole result projection this consumer reads. Never inspect
        # __dict__, private transport fields or an object's printable rendering.
        vector = decode(encode({"embedding": response.data[0].embedding}))["embedding"]
        if (not isinstance(vector, list) or not vector
                or any(type(v) not in (int, float) for v in vector)):
            raise CaptureUnavailable()
    except Exception:
        _save(scope, "embedding.failed", {**envelope(), "outcome": "failed"})
        raise CaptureUnavailable() from None
    clean = _save(scope, "embedding.reply", {**envelope(), "request": request,
        "reply": {"embedding": vector}, "complete": True,
        "elapsed_ms": max(0, int((time.monotonic() - began) * 1000))})
    try:
        result = clean["reply"]["embedding"]
        if not isinstance(result, list) or not result or any(type(v) not in (int, float) for v in result):
            raise CaptureUnavailable()
        return result
    except Exception:
        raise CaptureUnavailable() from None
