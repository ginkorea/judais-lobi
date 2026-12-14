"""Record a mission beside the work, never in front of it.

``--capture fd:N`` hands this process one end of a private Unix socket the host
already holds.  Everything the model was sent, everything it answered and every
tool call goes to the host over it, in the frames :mod:`core.runtime.capture`
defines.  The host masks and stores; nothing is written here.

The mission does not wait for any of it.  :meth:`BesideCapture.offer` copies the
record and returns; one background thread sends it and reads the host's answer.
A channel that is missing, slow, closed or that refuses a record costs the
recording and nothing else: the record is counted as not recorded, with the
reason, and the count is reported when the mission ends.
"""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Mapping
import json
import os
import re
import socket
import threading
import time
from typing import Any

from core.runtime.capture import MAX_RECORD_BYTES, SCHEMA, receive, send

#: Records waiting in memory for the host, at most.  Past it a record is
#: counted as not recorded; the mission is never held to make room.
MAX_WAITING_BYTES = 64 * 1024 * 1024
#: How long the background thread waits for one answer from the host.
ANSWER_S = 60.0
#: How long a finished mission waits for the last records to leave.  The answer
#: has already been delivered by then.
DRAIN_S = 2.0

_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")


class _Closed(Exception):
    pass


class BesideCapture:
    """One mission's recording.  No method raises and none waits on the host."""

    def __init__(self, descriptor: str, *, answer_s: float = ANSWER_S,
                 max_waiting: int = MAX_WAITING_BYTES) -> None:
        self._waiting: deque = deque()
        self._size = 0
        self._max = max_waiting
        self._ready = threading.Condition()
        self._recorded = 0
        self._missed: Counter = Counter()
        self._requests: dict = {}
        self._ending = False
        self._settled = False
        self._busy_since = 0.0
        self._lost = ""
        self._seq = 0
        self._socket = None
        self._worker = None
        try:
            number = int(descriptor[3:]) if re.fullmatch(r"fd:[0-9]{1,9}", descriptor) else 0
            if number <= 2:
                raise ValueError("not an inherited descriptor")
            os.set_inheritable(number, False)     # a tool's child must not hold it
            if not _is_unix_stream(number):
                raise ValueError("not a Unix stream socket")
            self._socket = socket.socket(fileno=number)
            self._socket.settimeout(answer_s)
            self._worker = threading.Thread(target=self._run, name="capture-beside", daemon=True)
            self._worker.start()
        except Exception:                        # noqa: BLE001 - never the mission's problem
            self._lose("channel_unavailable")

    # ── the mission's side ──────────────────────────────────────────────

    def offer(self, family: str, payload: Mapping[str, Any]) -> None:
        """Copy *payload* for the background thread and return."""
        try:
            wire = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":"), default=str).encode("utf-8")
        except Exception:                        # noqa: BLE001
            return self._miss("not_json")
        if len(wire) > MAX_RECORD_BYTES:
            return self._miss("too_large")
        with self._ready:
            if self._lost or self._ending:
                self._missed[self._lost or "mission_ended"] += 1
            elif self._size + len(wire) > self._max:
                self._missed["host_too_slow"] += 1
            else:
                self._waiting.append((family, wire))
                self._size += len(wire)
                self._ready.notify()

    def facts(self) -> dict[str, Any]:
        with self._ready:
            return {"recorded": self._recorded,
                    "not_recorded": sum(self._missed.values()),
                    "waiting": len(self._waiting),
                    "channel": self._lost or "open",
                    "reasons": dict(sorted(self._missed.items()))}

    def close(self, drain_s: float = DRAIN_S) -> dict[str, Any]:
        """Let the last records leave, for at most *drain_s*, then report."""
        worker = self._worker
        with self._ready:
            self._ending = True
            stalled = self._busy_since and time.monotonic() - self._busy_since > drain_s
            self._ready.notify()
        if worker is not None and worker.is_alive() and not stalled:
            worker.join(drain_s)
        self._lose("mission_ended")
        with self._ready:
            if self._busy_since:
                # Sent, and the host never answered for it.
                self._missed["mission_ended"] += 1
                self._busy_since, self._settled = 0.0, True
        return self.facts()

    # ── the background thread ───────────────────────────────────────────

    def _miss(self, reason: str) -> None:
        with self._ready:
            self._missed[reason] += 1

    def _lose(self, reason: str) -> None:
        """The channel is gone: count what was waiting and let go of it."""
        with self._ready:
            if not self._lost:
                self._lost = reason
            if self._waiting:
                self._missed[reason] += len(self._waiting)
                self._waiting.clear()
            self._size = 0
            held, self._socket = self._socket, None
            self._ready.notify()
        if held is not None:
            try:
                held.shutdown(socket.SHUT_RDWR)   # wakes a thread still reading
            except OSError:
                pass
            held.close()

    def _run(self) -> None:
        while True:
            with self._ready:
                while not self._waiting and not self._ending and not self._lost:
                    self._ready.wait()
                if self._lost or not self._waiting:
                    return
                family, wire = self._waiting.popleft()
                self._size -= len(wire)
                held = self._socket
                self._busy_since = time.monotonic()
            reason = ""
            try:
                reason = self._send(held, family, self._prepare(family, json.loads(wire)))
            except _Closed:
                reason = "channel_closed"
            except Exception:                    # noqa: BLE001
                reason = "not_json"
            with self._ready:
                if self._settled:
                    return
                self._busy_since = 0.0
                if reason:
                    self._missed[reason] += 1
                else:
                    self._recorded += 1
            if reason == "channel_closed":
                self._lose(reason)

    def _prepare(self, family: str, record: dict[str, Any]) -> dict[str, Any]:
        """Take credentials out, and give a reply the request it answers.

        The request is sent once by the caller and kept here, so a reply and
        its request are the same bytes however long the call took.
        """
        from core.runtime.replay import without_credentials
        record = without_credentials(record)
        content = {key: record[key] for key in ("request", "arguments") if key in record}
        identity = record.get("capture_id", "")
        if family.endswith(".request"):
            self._requests[identity] = content
        elif family.endswith((".reply", ".failed")):
            kept = self._requests.pop(identity, None)
            if kept and family.endswith(".reply"):
                record.update(kept)
        return record

    def _send(self, held: Any, family: str, record: dict[str, Any]) -> str:
        """``""`` when the host has it, else why not."""
        size = len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > MAX_RECORD_BYTES:
            return "too_large"
        self._seq += 1
        try:
            send(held, {"schema": SCHEMA, "seq": self._seq, "operation": "record",
                        "family": family, "payload": record})
            answer = receive(held)
        except Exception:                        # noqa: BLE001
            raise _Closed() from None
        if answer.get("schema") != SCHEMA or answer.get("seq") != self._seq:
            raise _Closed()
        if answer.get("status") == "saved":
            return ""
        payload = answer.get("payload")
        reason = payload.get("reason") if isinstance(payload, Mapping) else None
        return reason if isinstance(reason, str) and _REASON.fullmatch(reason) else "host_refused"


def _is_unix_stream(number: int) -> bool:
    """Looked at through a copy, so a wrong descriptor is left as it was."""
    probe = socket.socket(fileno=os.dup(number))
    try:
        return (probe.family == socket.AF_UNIX and probe.getsockopt(
            socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM)
    finally:
        probe.close()


def report(facts: Mapping[str, Any]) -> str:
    """The one line a host reads from stderr when the mission ends."""
    return "[capture] " + json.dumps(dict(facts), sort_keys=True)
