"""Row-version seals for the existing bounded, governed native SQLite bank."""
from datetime import datetime, timezone
import hashlib
from pathlib import Path

from core.runtime.capture import CaptureUnavailable, MAX_RECORD_BYTES, decode, encode
from core.runtime.captured_log import canonical


class CapturedMemory:
    def __init__(self, scope, path, principal, skill):
        self.scope = scope
        relative = str(Path(path).relative_to(scope.root))
        self.bank_id = hashlib.sha256(("native.memory/1\0" + relative).encode()).hexdigest()
        self.partition = (principal, skill)

    def _live(self):
        from core.runtime.capture_scope import active_capture
        if active_capture() is not self.scope:
            raise CaptureUnavailable()
        self.scope.budget.require_live()

    def _frame(self, kind, record):
        identity = record["label"] if kind == "block" else str(record["id"])
        item_id = hashlib.sha256(canonical({"partition": list(self.partition),
            "kind": kind, "identity": identity})).hexdigest()
        return {"kind": kind, "bank_id": self.bank_id, "item_id": item_id, "record": record}

    def save(self, kind, record, *, delete=False):
        self._live()
        try:
            frame = self._frame(kind, record)
            if delete:
                frame["record"] = None
            clean = self.scope.project("native.memory", frame,
                                      preserve=("kind", "bank_id", "item_id"))
            if len(canonical(clean)) > MAX_RECORD_BYTES:
                raise ValueError
            if not delete and (not isinstance(clean["record"], dict)
                    or set(clean["record"]) != set(record)
                    or any(clean["record"][k] != record[k] for k in
                           (("id", "label") if kind == "block" else ("id",)))):
                raise ValueError
            digest = hashlib.sha256(canonical(clean)).hexdigest()
            seal = {k: clean[k] for k in ("kind", "bank_id", "item_id")}
            seal["sha256"] = digest
            if self.scope.port.seal("native.memory", seal) != {"sha256": digest}:
                raise ValueError
            self._live()
            return clean["record"]
        except Exception:
            raise CaptureUnavailable() from None

    def read(self, kind, record):
        self._live()
        try:
            result = decode(encode(self.scope.port.read("native.memory", self._frame(kind, record))))
            if set(result) != {"record", "expires_at"} or not isinstance(result["record"], dict):
                raise ValueError
            if set(result["record"]) != set(record) or result["record"]["id"] != record["id"]:
                raise ValueError
            until = datetime.fromisoformat(result["expires_at"])
            if until.tzinfo is None or until.timestamp() <= datetime.now(timezone.utc).timestamp():
                raise ValueError
            old = self.scope.budget.deadline
            self.scope.budget.deadline = min(old, until.timestamp()) if old is not None else until.timestamp()
            self._live()
            return result["record"]
        except Exception:
            raise CaptureUnavailable() from None
