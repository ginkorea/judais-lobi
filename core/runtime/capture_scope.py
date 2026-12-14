"""One host-owned native namespace, shared by a mission's existing stores.

Only the CLI installs this scope. Producers retain their scope, so a late worker
cannot silently fall back to ungoverned persistence after the process channel
closes. This is not a Principal system; all authority stays with the host port.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime
import time
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any, Iterator

from core.runtime.capture import CapturePort, CaptureUnavailable, decode, encode

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_NATIVE_BYTES = 64 * 1024 * 1024
_ACTIVE: CaptureScope | None = None
_REQUIRED = False
_LOCK = threading.Lock()
_CATEGORY = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _directory(path: Path) -> Path:
    try:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise CaptureUnavailable()
        return path
    except Exception:
        raise CaptureUnavailable() from None


def _file_info(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o077
            or info.st_size > MAX_FILE_BYTES):
        raise CaptureUnavailable()
    return info


class MissionBootstrapMemory:
    """The unused chat-history seam while a captured mission boots.

    Missions use Run history and MemoryBank. Agent construction must not read a
    separate, ungoverned home chat database before those stores are bound.
    Any unexpected use beyond bootstrap refuses instead of losing that work.
    """
    def load_short(self, n=100):
        return []

    def __bool__(self):
        return False

    def __getattr__(self, name):
        raise CaptureUnavailable()


class CaptureScope:
    def __init__(self, port: CapturePort, root: Any, *, expires_at: str | None = None) -> None:
        try:
            if (not callable(getattr(port, "record", None))
                    or not callable(getattr(port, "project", None))
                    or not isinstance(root, (str, Path)) or not str(root)
                    or not Path(root).is_absolute()):
                raise CaptureUnavailable()
            deadline = None
            if expires_at is not None:
                if not isinstance(expires_at,str): raise CaptureUnavailable()
                until = datetime.fromisoformat(expires_at)
                if until.tzinfo is None: raise CaptureUnavailable()
                deadline = until.timestamp()
                if deadline <= time.time(): raise CaptureUnavailable()
            protocol={"schema":"judais.capture.sources/8"}
            if port.project("native.protocol",protocol)!=protocol:
                raise CaptureUnavailable()
            self.root = _directory(Path(root))
            self.port = port
            from core.runtime.capture_budget import CaptureBudget
            self.budget = CaptureBudget(self.root, limit=lambda: MAX_NATIVE_BYTES,
                                        file_limit=lambda: MAX_FILE_BYTES, deadline=deadline)
            with self.budget.guard(): pass
        except Exception:
            raise CaptureUnavailable() from None

    def project(self, family: str, payload: Mapping[str, Any], *,
                preserve: tuple[str, ...] = ()) -> dict[str, Any]:
        try:
            self.budget.require_live()
            original = decode(encode(payload))
            projected = decode(encode(self.port.project(family, original)))
            if set(projected) != set(original) or any(
                    projected.get(key) != original.get(key) for key in preserve):
                raise CaptureUnavailable()
            return projected
        except Exception:
            raise CaptureUnavailable() from None

    def directory(self, category: str) -> Path:
        if not isinstance(category, str) or not _CATEGORY.fullmatch(category):
            raise CaptureUnavailable()
        return self.budget.ensure_directory(self.root / category)

    def file(self, category: str, label: str, suffix: str) -> Path:
        if (not isinstance(label, str) or len(label) > 4096
                or suffix not in {".db", ".json", ".jsonl"}):
            raise CaptureUnavailable()
        identity = hashlib.sha256((category + "\0" + label).encode()).hexdigest()
        return self.directory(category) / (identity + suffix)

    def _parent(self, path: Path) -> int:
        try:
            # All names were made by file()/directory(); no caller path can
            # escape the host's namespace, nor follow a symlink leaf directory.
            path = Path(path)
            if path.parent.parent != self.root or not _CATEGORY.fullmatch(path.parent.name):
                raise CaptureUnavailable()
            _directory(path.parent)
            return os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except Exception:
            raise CaptureUnavailable() from None

    def read(self, path: Path) -> bytes:
        self.budget.require_live()
        parent = fd = -1
        try:
            parent = self._parent(path)
            fd = os.open(Path(path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                         dir_fd=parent)
            _file_info(fd)
            result = bytearray()
            while True:
                part = os.read(fd, 65536)
                if not part:
                    return bytes(result)
                result.extend(part)
                if len(result) > MAX_FILE_BYTES:
                    raise CaptureUnavailable()
        except FileNotFoundError:
            raise
        except Exception:
            raise CaptureUnavailable() from None
        finally:
            if fd >= 0: os.close(fd)
            if parent >= 0: os.close(parent)

    def append(self, path: Path, payload: Mapping[str, Any]) -> None:
        self.budget.write(path, encode(payload) + b"\n", append=True)

    def atomic(self, path: Path, payload: Mapping[str, Any]) -> None:
        self.budget.write(path, encode(payload))

    def opaque(self, kind: str, value: str) -> str:
        if not isinstance(value, str) or len(value) > 4096:
            raise CaptureUnavailable()
        return hashlib.sha256(("native-scope/1\0" + kind + "\0" + value).encode()).hexdigest()

    def connect_sqlite(self, path: Path):
        return self.budget.connect_sqlite(path)

    def sqlite_file(self, category: str, label: str) -> Path:
        path = self.file(category, label, ".db")
        try:
            self.read(path)
        except FileNotFoundError:
            self.budget.write(path, b"")
        return path


def active_capture() -> CaptureScope | None:
    with _LOCK:
        if _REQUIRED and _ACTIVE is None:
            raise CaptureUnavailable()
        return _ACTIVE


@contextmanager
def bind_capture(port: CapturePort, root: Any, *, expires_at: str | None = None) -> Iterator[CaptureScope]:
    global _ACTIVE, _REQUIRED
    scope = CaptureScope(port, root, expires_at=expires_at)
    with _LOCK:
        if _ACTIVE is not None:
            raise CaptureUnavailable()
        _ACTIVE = scope
        _REQUIRED = True
    try:
        yield scope
    finally:
        with _LOCK:
            if _ACTIVE is scope:
                _ACTIVE = None
