"""Required host capture over an explicitly inherited private Unix socket.

The host owns identity, governance, durable publication and acknowledgement.
The harness sends JSON content, never authority or a transport credential.
There is no file, network listener, fallback store or optional-on-error path.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import os
import re
import socket
import struct
import threading
from typing import Any, Protocol

SCHEMA = "judais.capture/1"
MAX_FRAME_BYTES = 1024 * 1024
MAX_RECORD_BYTES = MAX_FRAME_BYTES - 4096
_CAPTURE_CALL: ContextVar[str] = ContextVar("capture_call", default="")
_CAPTURE_INPUT: ContextVar[dict | None] = ContextVar("capture_input", default=None)


def current_capture_call() -> str:
    return _CAPTURE_CALL.get()


def current_capture_input() -> dict | None:
    value = _CAPTURE_INPUT.get()
    return dict(value) if value is not None else None


@contextmanager
def capture_invocation(call_id: str, reference=None):
    if call_id and re.fullmatch("[0-9a-f]{32}", call_id) is None:
        raise CaptureUnavailable()
    if reference is not None:
        if (not isinstance(reference, Mapping) or set(reference) != {"session_id", "event_id"}
                or not isinstance(reference["session_id"], str)
                or re.fullmatch("as_[0-9a-f]{40}", reference["session_id"]) is None
                or not isinstance(reference["event_id"], str)
                or re.fullmatch("thread:[1-9][0-9]*", reference["event_id"]) is None):
            raise CaptureUnavailable()
        reference = dict(reference)
    input_token = _CAPTURE_INPUT.set(reference)
    token = _CAPTURE_CALL.set(call_id)
    try:
        yield
    finally:
        _CAPTURE_CALL.reset(token)
        _CAPTURE_INPUT.reset(input_token)


class CaptureUnavailable(RuntimeError):
    """Fixed diagnostic: neither payload nor peer exception is printable."""

    def __init__(self) -> None:
        super().__init__("Required session capture is unavailable; no further work may execute.")


class CapturePort(Protocol):
    def record(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...
    def project(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...
    def seal(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...
    def authorize(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...
    def read(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...


def _value(value: Any) -> Any:
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise CaptureUnavailable()
        return {key: _value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_value(item) for item in value]
    if type(value) is str and len(value) > MAX_FRAME_BYTES:
        raise CaptureUnavailable()
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise CaptureUnavailable()


def encode(value: Mapping[str, Any]) -> bytes:
    """Strict bounded JSON, before any default=str can erase secret keys."""
    try:
        wire = json.dumps(_value(value), ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
        if not 1 <= len(wire) <= MAX_FRAME_BYTES:
            raise CaptureUnavailable()
        return wire
    except Exception:
        raise CaptureUnavailable() from None


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise CaptureUnavailable()
        result[key] = value
    return result


def _constant(_value):
    raise CaptureUnavailable()


def decode(wire: bytes) -> dict[str, Any]:
    try:
        if not 1 <= len(wire) <= MAX_FRAME_BYTES:
            raise CaptureUnavailable()
        value = json.loads(wire, object_pairs_hook=_pairs, parse_constant=_constant)
        if not isinstance(value, dict):
            raise CaptureUnavailable()
        encode(value)
        return value
    except Exception:
        raise CaptureUnavailable() from None


def _read(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        piece = sock.recv(size - len(chunks))
        if not piece:
            raise CaptureUnavailable()
        chunks.extend(piece)
    return bytes(chunks)


def receive(sock: socket.socket) -> dict[str, Any]:
    size = struct.unpack("!I", _read(sock, 4))[0]
    if not 1 <= size <= MAX_FRAME_BYTES:
        raise CaptureUnavailable()
    return decode(_read(sock, size))


def send(sock: socket.socket, value: Mapping[str, Any]) -> None:
    wire = encode(value)
    sock.sendall(struct.pack("!I", len(wire)) + wire)


class SocketCapture:
    """One serial, required acknowledgement channel; failure permanently fuses it.

    An fd is passed by the host with pass_fds, never found by scanning a process
    or environment. The host attaches the verified caller to this one turn.
    A record acknowledgement means durably saved. A project acknowledgement
    means redacted only; its caller remains responsible for native persistence.
    """

    def __init__(self, descriptor: str, *, timeout_s: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._failed = False
        self._socket = None
        try:
            if (not isinstance(descriptor, str)
                    or re.fullmatch(r"fd:[0-9]{1,9}", descriptor) is None
                    or int(descriptor[3:]) <= 2
                    or not 0 < timeout_s <= 60):
                raise CaptureUnavailable()
            descriptor = int(descriptor[3:])
            # Own the inherited descriptor. It must not reach tools' children.
            os.set_inheritable(descriptor, False)
            self._socket = socket.socket(fileno=descriptor)
            if (self._socket.family != socket.AF_UNIX
                    or self._socket.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM):
                raise CaptureUnavailable()
            self._socket.getpeername()
            self._socket.settimeout(timeout_s)
        except Exception:
            self.close()
            raise CaptureUnavailable() from None

    def _exchange(self, operation: str, family: str,
                  payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            try:
                if (self._failed or self._socket is None
                        or not isinstance(family, str)
                        or re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", family) is None
                        or not isinstance(payload, Mapping)):
                    raise CaptureUnavailable()
                self._seq += 1
                send(self._socket, {"schema": SCHEMA, "seq": self._seq,
                    "operation": operation, "family": family, "payload": payload})
                reply = receive(self._socket)
                if (set(reply) != {"schema", "seq", "status", "payload"}
                        or reply["schema"] != SCHEMA
                        or type(reply["seq"]) is not int or reply["seq"] != self._seq
                        or reply["status"] != {"record":"saved", "project":"projected",
                                               "seal":"sealed", "authorize":"authorized", "read":"read"}[operation]
                        or not isinstance(reply["payload"], dict)):
                    raise CaptureUnavailable()
                return reply["payload"]
            except Exception:
                self.close()
                raise CaptureUnavailable() from None

    def record(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._exchange("record", family, payload)

    def project(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._exchange("project", family, payload)

    def seal(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._exchange("seal", family, payload)

    def authorize(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._exchange("authorize", family, payload)

    def read(self, family: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._exchange("read", family, payload)

    def close(self) -> None:
        self._failed = True
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None
