# core/durable.py — writes that survive the process that made them

"""Durability, as three functions and one store.

Everything this harness knows about a run it has just done is in memory
until something writes it down, and until now the writing down was done
four different careless ways: ``path.write_text(...)`` in the session
manager, in the campaign session, in two caches and in the patch
worktree — a plain truncate-then-write that leaves a *half* file behind
when the process dies between the two — and a bare buffered ``append``
in :mod:`core.policy.audit`, which returns long before the bytes are on
a disk.  Neither is a bug you can find by reading the happy path.  Both
are the same bug: the record of what happened is less durable than the
thing that happened.

So there is one module, it imports nothing this repo owns (like
:mod:`core.bounding` and :mod:`core.redact`, and for the same reason —
every direction has to stay open), and it owns three decisions.

**Replacing a file is atomic or it is not done.**
:func:`atomic_write_text` and :func:`atomic_write_json` write a
temporary file *in the same directory*, flush it, ``fsync`` it, and
``os.replace`` it over the target.  A reader either sees the whole old
file or the whole new one, never a prefix, and a crash mid-write leaves
the old file intact rather than a truncated one.  The temporary file is
in the same directory because ``os.replace`` is only atomic within a
filesystem.

**Appending a line is durable or it is not recorded.**
:func:`fsync_append` opens for append, writes one line, flushes and
``fsync``s.  Append to a JSONL is the one write that does not need the
tempfile dance — a torn line is detectable and only the last line can
tear — but it does need the ``fsync``, because "the audit log said so"
is a claim about a disk and not about a buffer.

**A run is a numbered, append-only log plus a small metadata file.**
:class:`RunStore` is the primitive the mission's transcript is written
through.  One directory per run, one ``events.jsonl`` of envelopes, one
``meta.json`` replaced atomically.  Every envelope carries a ``seq``
that is monotonic per run, so a reader can say where it got to and be
replayed from there — which is what resume, orphan reconciliation and
"show me that mission again" all need and none of them can have from a
stream that was only ever a pipe.

**The reused-sequence bug, carried in on purpose.**  The reference
platform this primitive is ported from paid for one lesson the hard
way, and :data:`RunStore.CALLER_OWNED` is the shape of it: a caller read
the metadata, did some work, and wrote the whole object back — stamping
a ``last_seq`` that had moved on in the meantime, so the next append
reused numbers a reader had already seen and skipped past.  The reader
resumes with ``seq > cursor``; it therefore dropped every one of them,
and showed a blank transcript for a run whose records were on disk the
whole time.  :meth:`RunStore.save` writes back only the caller's own
fields onto the record *as it is now*, and ``last_seq`` is never the
caller's.  Whitelisted rather than fixed by asking callers to re-read
first: "remember to re-read before you save" is a rule that holds until
the next caller.

**Where the runs go, and how to turn them off.**  ``JUDAIS_LOBI_RUNS``
is either a path (used verbatim) or one of ``none``/``off``, which
disables persistence *explicitly* — deliberately the same two words and
the same shape as ``JUDAIS_LOBI_AUDIT`` in :mod:`core.policy.audit`, so
that a deployment learns one convention rather than two.  Unset is the
default directory, never disabled: silence is not a setting anybody
chose.  See :func:`runs_root`, which is to this module what
:func:`core.policy.audit.audit_path` is to that one, and
:func:`open_run_store`, which is :func:`~core.policy.audit
.default_audit_logger`.

**A run being run is a run somebody is holding.**  :meth:`RunStore.hold`
takes an ``flock`` on ``<run>/lock`` and keeps it for the life of the
process, and :meth:`RunStore.held` asks the kernel whether anybody is.
That is the one liveness signal that cannot be wrong: the kernel drops
the lock when the process ends however it ended, and no amount of silence
drops it while the process lives.  What it replaced was a clock — "the
metadata has not moved for sixty seconds, so it must be dead" — which
read a run waiting at a gate, or on a cold model, or inside a long
sandboxed tool as a corpse and closed its log underneath it.  A claim
also carries a **watermark**, and a terminal record arriving after it is
somebody else's ending: see :class:`RunClosed`.

Nothing here knows what a mission is, with exactly one word of exception
— :data:`RunStore.TERMINAL_EVENT`, because "a log has at most one ending"
is a fact about logs and something has to be able to say which record the
ending is.  Everything else: it stores records, and what a record means
is :mod:`core.runtime.contract`'s to say.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any, Dict, Iterator, List, Mapping, Optional, Tuple, Union,
)

try:                                            # pragma: no cover - POSIX
    import fcntl
except ImportError:                             # pragma: no cover - Windows
    fcntl = None                                # type: ignore[assignment]

__all__ = [
    "RUNS_ENV", "RUNS_DIRNAME", "DISABLE_WORDS", "POLL_S", "HEARTBEAT_S",
    "LOCKS", "LOCK_FILENAME",
    "atomic_write_text", "atomic_write_json", "fsync_append",
    "new_run_id", "valid_run_id", "runs_root", "open_run_store",
    "Run", "RunStore", "RunHold", "NoSuchRun", "RunClosed",
]

#: The variable a deployment moves or silences the run store with.  Named
#: like :data:`core.policy.audit.AUDIT_ENV` because it does the same job.
RUNS_ENV = "JUDAIS_LOBI_RUNS"

#: Where the runs go by default, relative to the current directory —
#: beside ``.judais-lobi/audit/``, which is the other thing this harness
#: writes down about itself.
RUNS_DIRNAME = Path(".judais-lobi") / "runs"

#: The two words that mean "keep nothing", case-insensitively.  The same
#: two :data:`core.policy.audit.DISABLE_WORDS` uses: one convention.
DISABLE_WORDS = frozenset({"none", "off"})

#: How long :meth:`RunStore.follow` waits for a record before yielding
#: control so a transport can send a heartbeat and notice a reader that
#: has gone away.  A follower blocked forever on a mission that is
#: thinking is indistinguishable from one blocked on a mission that died.
POLL_S = 1.0

#: How often a process that is **holding** a run touches its metadata, in
#: seconds.  Fifteen: short enough that four heartbeats fit inside
#: :data:`~core.runtime.resume.ORPHAN_STALE_S`, long enough that a run
#: thinking for an hour writes 240 tiny files rather than 3,600.
#:
#: The heartbeat exists for the machine that has no :func:`fcntl.flock` and
#: therefore no lock to read.  Where there is one, liveness is the lock and
#: this is belt and braces; where there is not, this is the only thing that
#: tells a sibling process that a run standing at a gate for five minutes,
#: or waiting on a cold model, is alive rather than dead.
HEARTBEAT_S = 15.0

#: Whether this platform can answer "is somebody running this?" by asking
#: the kernel.  ``fcntl.flock`` on POSIX; ``False`` on Windows, where
#: :class:`RunHold` still keeps the metadata warm and
#: :func:`~core.runtime.resume.reconcile_orphans` falls back to the clock.
#:
#: ``flock`` and not ``lockf``: the lock belongs to the open file
#: description and the kernel drops it when the process dies **however** it
#: died — a crash, a ``SIGKILL``, a machine that went down — which is the
#: only kind of liveness signal worth having here.  A stale lock file left
#: on disk is not a held lock.
LOCKS = fcntl is not None

#: The file a :class:`RunHold` locks, inside the run's own directory.  A
#: file and not the directory: a directory cannot be flocked portably, and
#: the log must stay appendable by the process that holds the claim.
LOCK_FILENAME = "lock"

#: A run id that is safe as a path segment, checked as a **whitelist**
#: rather than by escaping what is dangerous.  An id this harness did not
#: mint must never become a directory: ``..`` and ``/`` are not merely
#: escaped here, they cannot match.
_RUN_ID = re.compile(r"^run_[0-9A-Za-z]{1,32}(?:-[0-9A-Za-z]{1,32})?$")

_PathLike = Union[str, os.PathLike]


def now() -> str:
    """UTC, to the second, ISO-8601.  One spelling of "when"."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    """``run_20260815T131102-9f3a1c04`` — sortable, unique, path-safe.

    The same shape as :func:`core.policy.audit.audit_run_id` and for the
    same two reasons: a directory listing stays chronological, and the
    random tail keeps two runs started in the same second apart.  The
    ``run_`` prefix is what :func:`valid_run_id` recognises, so an id
    from somewhere else cannot be mistaken for one of ours.
    """
    return (f"run_{datetime.now().strftime('%Y%m%dT%H%M%S')}"
            f"-{uuid.uuid4().hex[:8]}")


def valid_run_id(run_id: Any) -> bool:
    """Whether *run_id* is one this store will touch the disk for."""
    return bool(isinstance(run_id, str) and _RUN_ID.match(run_id))


# ── the two writes ───────────────────────────────────────────────────────────


def atomic_write_text(path: _PathLike, text: str, *,
                      encoding: str = "utf-8") -> Path:
    """Replace *path* with *text*, all of it or none of it.

    Signature deliberately shaped like ``Path.write_text`` — the call it
    replaces reads ``path.write_text(payload, encoding="utf-8")``
    everywhere in this repo, so adopting this is a one-line change at
    each site and not a rewrite of the caller.

    The staging file is a sibling (``os.replace`` is atomic within a
    filesystem and not across one) and it is removed if the replace
    fails, so a failure leaves the directory as it found it rather than
    strewn with ``tmpXXXX`` files nothing will ever collect.  The parent
    directory is created here rather than at the caller, because every
    caller was creating it and one of them will forget.
    """
    from core.runtime.capture_scope import active_capture
    scope = active_capture()
    if scope is not None:
        if encoding != "utf-8":
            from core.runtime.capture import CaptureUnavailable
            raise CaptureUnavailable()
        scope.budget.write(Path(path), text.encode("utf-8"))
        return Path(path)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = ""
    try:
        with tempfile.NamedTemporaryFile(
                "w", dir=str(target.parent), prefix=f".{target.name}.",
                suffix=".tmp", delete=False, encoding=encoding) as handle:
            staged = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, target)
    except BaseException:
        if staged:
            try:
                os.unlink(staged)
            except OSError:                     # pragma: no cover - raced
                pass
        raise
    return target


def atomic_write_at(directory: int, name: str, wire: bytes) -> None:
    """Replace *name* in the open *directory* with *wire*, all or none of it.

    :func:`atomic_write_text` for a caller that holds its directory by
    descriptor, so no path is looked up again between the check and the write.
    The file is private to its owner, and the directory is synced as well.
    """
    staged = ".staged-" + uuid.uuid4().hex
    handle = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o600, dir_fd=directory)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(wire)
            out.flush()
            os.fsync(out.fileno())
        os.replace(staged, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(staged, dir_fd=directory)
        raise
    os.fsync(directory)


def atomic_write_json(path: _PathLike, obj: Any, *,
                      indent: Optional[int] = None) -> Path:
    """:func:`atomic_write_text` of ``json.dumps(obj)``.

    ``default=str`` for the same reason the event sink has it: a record
    holding a ``Path`` or a ``datetime`` must be written down as
    something, and refusing to write the metadata of a run because one
    field was not a primitive is the failure mode worth avoiding.
    """
    return atomic_write_text(
        path, json.dumps(obj, ensure_ascii=False, default=str, indent=indent))


def fsync_append(path: _PathLike, line: str) -> Path:
    """Append one *line* (a newline is added) and put it on the disk.

    The parent directory is created on this write and not before: a log
    nobody has written to must not leave a directory behind — which is
    exactly what a test suite constructing a default audit logger would
    otherwise scatter through a checkout.
    """
    from core.runtime.capture_scope import active_capture
    scope = active_capture()
    if scope is not None:
        scope.budget.write(Path(path), (line + "\n").encode("utf-8"), append=True)
        return Path(path)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return target


# ── where the runs live ──────────────────────────────────────────────────────


def runs_root(env: Optional[str] = None) -> Optional[Path]:
    """Where runs are recorded, or ``None`` for explicitly disabled.

    *env* is the raw value of :data:`RUNS_ENV`; ``None`` reads the
    environment.  Unset or blank is the default directory — the absence
    of a setting is not a request to keep no records.  Written to mirror
    :func:`core.policy.audit.audit_path` line for line, because a
    deployment that has learned how to move the audit log has thereby
    learned how to move this.
    """
    raw = os.getenv(RUNS_ENV) if env is None else env
    value = (raw or "").strip()
    if not value:
        return Path.cwd() / RUNS_DIRNAME
    if value.lower() in DISABLE_WORDS:
        return None
    return Path(value).expanduser()


def open_run_store(env: Optional[str] = None, *, capture: Any = None) -> Optional["RunStore"]:
    """The store a run is recorded in, or ``None`` when told not to.

    :func:`core.policy.audit.default_audit_logger`'s counterpart: the
    disable word is read *here* and answered by returning nothing at
    all, so a :class:`RunStore` that exists is always a store something
    writes to.
    """
    root = runs_root(env)
    if root is None:
        return None
    return RunStore(root) if capture is None else RunStore(root, capture=capture)


class NoSuchRun(KeyError):
    """No run by that id — and the same answer for an id we never minted.

    One exception for both, so a caller cannot distinguish "not there"
    from "not a name this store would ever use"; the second is a
    traversal attempt and it deserves no more information than the
    first.
    """


class RunClosed(RuntimeError):
    """Somebody else already wrote this run's ending.

    Raised by :meth:`RunStore.append` when a process that **claimed** a run
    (:meth:`RunStore.hold`) tries to append the terminal record and finds
    that a terminal record has arrived since the claim was taken.  That is
    one specific accident and it is worth its own exception: a sibling
    process decided this run was an orphan and closed its log, and the run
    is now about to append a *second* ending with a different outcome.  A
    follower reading the log — or the SSE stream built from it — would see
    two terminal records and have to guess which one the run meant.

    The refusal is the store's rather than the loop's because the store is
    the one thing that can see the whole log.  What the loop does about it
    is the loop's business: its ``finally`` catches this and carries on, so
    the transcript it returns and the stream it wrote are unchanged and
    only the duplicate on disk is prevented.
    """


class RunHold:
    """One process's claim on one run, for as long as it is running it.

    **Liveness by lock, not by clock.**  A run's log with no terminal
    record is either a mission that died or a mission that is running right
    now, and until this object the only evidence available was how long ago
    the metadata was written — so a live run standing at a gate for five
    minutes, or waiting on a cold model, or inside a long sandboxed tool,
    read as dead to any sibling process that started meanwhile and had its
    log closed underneath it.  A held ``flock`` cannot be wrong about that:
    the kernel releases it when the process ends, however it ended, and no
    amount of silence releases it while the process lives.

    Two things, then, for as long as the claim is held:

    * the lock, taken non-blockingly on ``<run>/lock`` and kept for the
      lifetime of this object.  :meth:`RunStore.held` asks the kernel about
      it and gets a yes or a no rather than an estimate;
    * a **heartbeat** — a daemon thread touching the run's ``updated_at``
      every :data:`HEARTBEAT_S` — which is what a platform with no
      ``flock`` has instead, and what makes the fallback clock honest about
      a run that is thinking rather than merely quiet.

    Also the **claim watermark**: the sequence number the log stood at when
    the claim was taken.  A terminal record appearing after it is one this
    process did not write, and :meth:`RunStore.append` refuses to add a
    second one on top of it.  See :class:`RunClosed`.

    Idempotent to release, and released on process exit whether or not
    anybody remembered: the file descriptor goes when the process does.
    Never raises on the way up — a filesystem that will not take a lock
    (an NFS mount without ``flock``, a read-only bind) leaves
    :attr:`locked` ``False`` and the run carries on, because a mission must
    not fail to start because a claim could not be recorded.
    """

    def __init__(self, store: "RunStore", run_id: str, *,
                 heartbeat_s: float = HEARTBEAT_S) -> None:
        self.store = store
        self.run_id = run_id
        #: The log's last seq when this claim was taken.  See the class
        #: docstring.
        self.since_seq = 0
        self._fd: Optional[int] = None
        self._stop = threading.Event()
        self._beat: Optional[threading.Thread] = None
        try:
            self.since_seq = int(store.meta(run_id).last_seq)
        except Exception:                       # pragma: no cover - defensive
            self.since_seq = 0
        self._take()
        if heartbeat_s > 0:
            self._beat = threading.Thread(
                target=self._pulse, args=(float(heartbeat_s),),
                name=f"runhold-{run_id}", daemon=True)
            self._beat.start()

    @property
    def locked(self) -> bool:
        """Whether the kernel is holding this claim for us."""
        return self._fd is not None

    def _take(self) -> None:
        if fcntl is None:                       # pragma: no cover - Windows
            return
        try:
            path = self.store.lock_path(self.run_id)
            from core.runtime.capture_scope import active_capture
            scope = active_capture()
            if scope is not None:
                scope.budget.ensure_file(path)
                fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
                scope.budget.file_info(fd)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:                         # pragma: no cover - defensive
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return
        self._fd = fd

    def _pulse(self, every: float) -> None:
        """Keep ``updated_at`` warm until released.  Never raises."""
        while not self._stop.wait(every):
            try:
                self.store.touch(self.run_id)
            except Exception:                   # pragma: no cover - defensive
                return

    def release(self) -> None:
        """Stop the heartbeat and let the lock go.  Idempotent."""
        self._stop.set()
        self.store.forget(self.run_id)
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)                    # closing releases the flock
            except OSError:                     # pragma: no cover - defensive
                pass

    def __enter__(self) -> "RunHold":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


@dataclass
class Run:
    """One run's metadata: the store's half, then the caller's.

    ``last_seq`` is the store's and is persisted for the reason the
    whole module exists — a restart must not hand out a number a reader
    has already seen and skipped past.  :attr:`meta` is the caller's
    half, whatever it wants to be able to read back without replaying
    the log: the objective, the tool catalogue, the flags the run was
    spawned with.  **Not the credential it was spawned with** — see
    :meth:`RunStore.create`.
    """

    run_id: str
    created_at: str = field(default_factory=now)
    updated_at: str = field(default_factory=now)
    #: Monotonic; the last seq assigned.
    last_seq: int = 0
    #: The caller's own facts.  See :data:`RunStore.CALLER_OWNED`.
    meta: Dict[str, Any] = field(default_factory=dict)
    #: Captured-only integrity frontier, owned by the store rather than callers.
    log_head: Optional[Dict[str, Any]] = None

    def to_json(self) -> Dict[str, Any]:
        value=asdict(self)
        if self.log_head is None:value.pop("log_head")
        return value


class RunStore:
    """Durable runs and their event logs.

    On disk::

        <root>/run_<stamp>-<hex>/meta.json      the Run record, replaced atomically
        <root>/run_<stamp>-<hex>/events.jsonl   one envelope per line, fsync'd

    An **envelope** is ``{"seq": n, "at": iso, "record": {...}}``.  The
    numbering is the store's and the record is the caller's, kept apart
    on purpose: a mission's records are governed by
    :mod:`core.runtime.contract`, and a store that added a field to them
    would be a second author of a document that has one.  So ``seq``
    does not travel on the wire — a consumer reading the NDJSON stream
    sees exactly what it saw before this module existed — and a consumer
    replaying from disk gets the cursor it needs in the envelope around
    it.

    Thread-safe by one lock over the whole store rather than one per
    run: the operations are short and a single lock is the version whose
    ordering is obvious.
    """

    def __init__(self, root: _PathLike, *, capture: Any = None) -> None:
        from core.runtime.capture_scope import active_capture
        scope = active_capture()
        if scope is not None:
            from core.runtime.capture import CaptureUnavailable
            if (not isinstance(root, (str, Path))
                    or capture is not None and capture is not scope.port):
                raise CaptureUnavailable()
            # A captured process has one host-owned run namespace. No source
            # path supplied through an ambient CLI setting imports old history.
            root, capture = scope.directory("runs"), scope.port
        self.root = Path(root)
        self.capture = capture
        self.root.mkdir(mode=0o700 if capture is not None else 0o777,
                        parents=True, exist_ok=True)
        if capture is not None:
            import stat
            from core.runtime.capture import CaptureUnavailable
            info = self.root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise CaptureUnavailable()
        self._budget = None
        if capture is not None:
            if scope is not None:self._budget=scope.budget
            else:
                from core.runtime.capture_budget import CaptureBudget
                from core.runtime import capture_scope
                self._budget=CaptureBudget(self.root,limit=lambda:capture_scope.MAX_NATIVE_BYTES,
                    file_limit=lambda:capture_scope.MAX_FILE_BYTES)
        self._lock = threading.RLock()
        #: Woken on every append; followers wait on it rather than
        #: polling the filesystem to learn that something arrived.
        self._arrived = threading.Condition(self._lock)
        #: ``run_id -> the log's last seq when this process claimed it``.
        #: Empty for a store that has never been asked to :meth:`hold`
        #: anything, and that is the store this class has always been.
        self._claimed: Dict[str, int] = {}

    def _validate_namespace(self):
        from core.runtime.capture_scope import active_capture
        from core.runtime.capture import CaptureUnavailable
        scope=active_capture()
        if scope is not None and (scope.port is not self.capture or scope.budget is not self._budget):
            raise CaptureUnavailable()
        return scope

    def project_native(self, family: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Project native persistence/readback without inventing a session event.

        The host may record model/tool I/O because the agent received it. Native
        metadata and checkpoints are projected only, so internal bookkeeping is
        not promoted into an agent-visible trace. No default=str precedes this.
        """
        self._validate_namespace()
        if self.capture is None:
            return dict(payload)
        from core.runtime.capture import CaptureUnavailable, decode, encode
        try:
            raw = decode(encode(payload))
            projected = decode(encode(self.capture.project(family, raw)))
            if set(projected) != set(raw):
                raise CaptureUnavailable()
            # Native identity/frontiers are generated by this store. A masking
            # collision must refuse rather than silently address another run.
            for key in ("run_id", "source_run_id", "scope", "seq", "at", "created_at", "updated_at", "last_seq", "version", "log_head", "previous_sha256"):
                if key in raw and projected.get(key) != raw[key]:
                    raise CaptureUnavailable()
            return projected
        except Exception:
            raise CaptureUnavailable() from None

    @contextmanager
    def _transaction(self):
        """Serialize a captured run mutation/read through existing fsync locks."""
        self._validate_namespace()
        if self._budget is None:
            yield
            return
        fault=None
        with self._budget.guard():
            try:yield
            except (ValueError,RunClosed) as error:fault=error
        if fault is not None:raise fault

    def read_native_file(self, path: Path, maximum: int, *, expected_size=None) -> bytes:
        """Use existing private-file guards; reject an unsealed tail before read."""
        with self._transaction():
            if self.capture is None:
                with path.open('rb') as source:return source.read(maximum+1)
            from core.runtime.capture_budget import read_private
            return read_private(self._budget.root,path,maximum,
                live=self._budget.require_live,expected_size=expected_size)

    def seal_native(self, family: str, run_id: str, digest: str, *, slot: str) -> None:
        """Bind only a host-projected digest before publishing an original."""
        self._validate_namespace()
        if self.capture is None:
            return
        from core.runtime.capture import CaptureUnavailable, decode, encode
        try:
            result = decode(encode(self.capture.seal(family,
                {"run_id":run_id, "slot":slot, "sha256":digest})))
            if result != {"sha256":digest}:
                raise CaptureUnavailable()
        except Exception:
            raise CaptureUnavailable() from None

    def authorize_native(self, family: str, run_id: str, digest: str, *, slot: str) -> str:
        """Ask before opening an older original; never infer access from a hash."""
        self._validate_namespace()
        if self.capture is None:
            return digest
        from core.runtime.capture import CaptureUnavailable, decode, encode
        try:
            result = decode(encode(self.capture.authorize(family,
                {"run_id":run_id, "slot":slot, "sha256":digest})))
        except Exception:
            raise CaptureUnavailable() from None
        if result == {"allowed":False}:
            raise ValueError("Prior native checkpoint unavailable; no original was read.")
        try:
            from datetime import datetime
            import re
            if (set(result)!={"allowed","sha256","expires_at"} or result["allowed"] is not True
                    or not isinstance(result["sha256"],str) or not re.fullmatch("[0-9a-f]{64}",result["sha256"])
                    or digest and result["sha256"]!=digest or not isinstance(result["expires_at"],str)):
                raise CaptureUnavailable()
            until=datetime.fromisoformat(result["expires_at"])
            if until.tzinfo is None or until.timestamp()<=datetime.now(timezone.utc).timestamp():
                raise CaptureUnavailable()
            from core.runtime.capture_scope import active_capture
            scope=active_capture()
            if scope is not None and scope.port is not self.capture:
                raise CaptureUnavailable()
            previous=self._budget.deadline
            self._budget.deadline=min(previous,until.timestamp()) if previous is not None else until.timestamp()
            self._budget.require_live()
            return result["sha256"]
        except Exception:
            raise CaptureUnavailable() from None

    # ── layout ──────────────────────────────────────────────────────────

    def directory(self, run_id: str) -> Path:
        """This run's directory.  The traversal check lives here."""
        if not valid_run_id(run_id):
            raise NoSuchRun(run_id)
        return self.root / run_id

    def meta_path(self, run_id: str) -> Path:
        return self.directory(run_id) / "meta.json"

    def log_path(self, run_id: str) -> Path:
        return self.directory(run_id) / "events.jsonl"

    def lock_path(self, run_id: str) -> Path:
        """The file a :class:`RunHold` flocks.  See :data:`LOCK_FILENAME`."""
        return self.directory(run_id) / LOCK_FILENAME

    # ── who is running this ─────────────────────────────────────────────

    def hold(self, run_id: str,
             heartbeat_s: float = HEARTBEAT_S) -> "RunHold":
        """Claim *run_id* for this process until the claim is released.

        Called by whoever is about to **run** the run — the CLI once per
        mission, a library caller that opened a store of its own — and it
        is what makes :meth:`held` able to answer.  A store that never
        holds anything behaves exactly as it did before this existed.

        The claim is also the watermark the terminal-record refusal is
        measured from; see :class:`RunClosed` and :meth:`append`.
        """
        hold = RunHold(self, run_id, heartbeat_s=heartbeat_s)
        with self._lock:
            self._claimed[run_id] = hold.since_seq
        return hold

    def forget(self, run_id: str) -> None:
        """Drop this process's claim watermark.  :meth:`RunHold.release`'s."""
        with self._lock:
            self._claimed.pop(run_id, None)

    def held(self, run_id: str) -> bool:
        """Whether **some** process is holding *run_id* right now.

        Asked of the kernel, which is the only party that knows: the lock
        goes when the process that took it goes, whatever it died of.  A
        platform with no ``flock`` (:data:`LOCKS` ``False``) answers
        ``False`` — there is nothing to read — and the caller falls back to
        the clock, which is what :func:`~core.runtime.resume
        .reconcile_orphans` documents itself as doing.

        Probed by taking the lock and dropping it again, non-blockingly.
        ``flock`` treats two descriptors on one file as two lockers even
        inside one process, so this answers correctly about a run this
        process is itself holding.
        """
        if fcntl is None:                       # pragma: no cover - Windows
            return False
        try:
            path = self.lock_path(run_id)
        except NoSuchRun:
            return False
        if not path.exists():
            return False
        try:
            fd = os.open(str(path), os.O_RDWR)
        except OSError:                         # pragma: no cover - defensive
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    def claimed(self, run_id: str) -> bool:
        """Whether this run has ever been claimed by a lock-aware process.

        The lock file is created by :meth:`hold` and never removed, so its
        presence says "a process that knows about locks ran this" and its
        absence says "nobody who did".  That distinction is what lets
        :func:`~core.runtime.resume.reconcile_orphans` trust a free lock:
        a claimed run whose lock is free is a run whose process is gone,
        while an unclaimed run's silence means only that whoever wrote it
        never told us it was alive.
        """
        try:
            return self.lock_path(run_id).exists()
        except NoSuchRun:                       # pragma: no cover - defensive
            return False

    def touch(self, run_id: str) -> None:
        """Say "still here" without saying anything else.

        Rewrites the metadata as it is, which moves ``updated_at`` and
        nothing else.  The heartbeat's one call; see :class:`RunHold`.
        """
        with self._arrived, self._transaction():
            self._write_meta(self._read_meta(run_id))

    # ── the run ─────────────────────────────────────────────────────────

    def create(self, run_id: Optional[str] = None,
               meta: Optional[Mapping[str, Any]] = None) -> Run:
        """Mint (or adopt) a run id and lay out its directory.

        The store hands the id out — that is what makes it the one owner
        of it, and why a caller never has to guess a directory name to
        find a run again.  An explicit *run_id* is for the caller that
        already has one (a resumed run, a test), and it is validated the
        same way every other id is.

        *meta* is the caller's index over the log: enough to list runs
        without replaying them.  **A credential is never one of those
        facts.**  A run directory outlives the process, and the value of
        ``MCP_TOKEN`` written into ``meta.json`` is a token on somebody's
        disk long after the mission that was handed it has finished.
        """
        run = Run(run_id=run_id or new_run_id(), meta=dict(meta or {}))
        if not valid_run_id(run.run_id):
            raise NoSuchRun(run.run_id)
        with self._lock, self._transaction():
            from core.runtime.capture_scope import active_capture
            scope = active_capture()
            if self.capture is not None and self.meta_path(run.run_id).exists():
                raise ValueError("Captured run already exists.")
            if self.capture is not None:run.log_head={"sha256":"","bytes":0}
            if scope is not None:
                scope.budget.ensure_directory(self.directory(run.run_id))
                scope.budget.ensure_file(self.log_path(run.run_id))
            else:
                self.directory(run.run_id).mkdir(mode=0o700 if self.capture is not None else 0o777,
                                                 parents=True, exist_ok=True)
                self.log_path(run.run_id).touch(mode=0o600 if self.capture is not None else 0o666)
            self._write_meta(run)
        return run

    def _write_meta(self, run: Run) -> None:
        """Atomic replace, so a reader never sees half a record."""
        run.updated_at = now()
        record = self.project_native("native.meta", run.to_json())
        if self.capture is None:
            atomic_write_json(self.meta_path(run.run_id), record)
            return
        import hashlib
        raw = json.dumps(record, ensure_ascii=False, allow_nan=False,
                         sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        self.seal_native("native.meta", run.run_id, digest, slot="current")
        atomic_write_text(self.meta_path(run.run_id), raw.decode("utf-8"))

    def _read_meta(self, run_id: str) -> Run:
        path = self.meta_path(run_id)
        if self.capture is None:
            if not path.exists():
                raise NoSuchRun(run_id)
            return Run(**json.loads(path.read_text(encoding="utf-8")))
        import hashlib
        from core.runtime.capture import MAX_FRAME_BYTES, decode
        digest = self.authorize_native("native.meta", run_id, "", slot="current")
        raw = self.read_native_file(path, MAX_FRAME_BYTES)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("Prior native metadata unavailable.")
        document=decode(raw)
        self._log_head(Run(**document))
        record = self.project_native("native.meta.read", document)
        if record.get("run_id") != run_id:
            raise ValueError("Prior native metadata unavailable.")
        return Run(**record)

    def meta(self, run_id: str) -> Run:
        """This run's record as it is on disk."""
        with self._lock, self._transaction():
            return self._read_meta(run_id)

    #: The fields a caller holding a :class:`Run` may write back.
    #:
    #: **This split is load-bearing and it was written after the bug** —
    #: see the module docstring.  A caller reads the record, works, and
    #: saves; ``append`` has moved ``last_seq`` on in between; writing
    #: the whole object back puts the stale counter on disk and the next
    #: append reuses numbers a reader has already passed.  Everything
    #: outside this tuple is re-read from disk on every save.
    CALLER_OWNED: Tuple[str, ...] = ("meta",)

    def save(self, run: Run) -> Run:
        """Persist the caller's fields onto the record as it is NOW."""
        with self._arrived, self._transaction():
            fresh = self._read_meta(run.run_id)
            for name in self.CALLER_OWNED:
                setattr(fresh, name, getattr(run, name))
            self._write_meta(fresh)
            return fresh

    def update_meta(self, run_id: str, **facts: Any) -> Run:
        """Merge *facts* into this run's ``meta``, read-modify-write.

        The safe half of the pair: the record is read inside the lock
        and written back in the same breath, so a caller that only wants
        to add one fact never has to hold a :class:`Run` across the work
        that would make it stale.  :meth:`save` exists for the caller
        that is already holding one.
        """
        with self._arrived, self._transaction():
            fresh = self._read_meta(run_id)
            fresh.meta.update(facts)
            self._write_meta(fresh)
            return fresh

    def list(self) -> List[Run]:
        """Every run this store holds, newest first.

        A directory it cannot read is skipped rather than fatal: one
        run's torn metadata must not make the other hundred unlistable.
        """
        found: List[Run] = []
        with self._lock, self._transaction():
            for entry in sorted(self.root.glob("run_*")):
                if self.capture is not None and not re.fullmatch(r"run_[0-9]{8}T[0-9]{6}-[0-9a-f]{8}", entry.name):
                    continue
                if not (entry / "meta.json").exists():
                    continue
                try:
                    found.append(self._read_meta(entry.name))
                except (ValueError, OSError, TypeError, NoSuchRun):
                    continue
        return sorted(found, key=lambda r: r.created_at, reverse=True)

    # ── the log ─────────────────────────────────────────────────────────

    #: The one word this module knows out of the record vocabulary, and the
    #: only place it is allowed to know one.
    #:
    #: The module docstring says nothing here knows what a mission is, and
    #: that is still nearly true: this is not a mission, it is the shape of
    #: a **log** — a log has at most one ending, and a store that cannot
    #: say which record is the ending cannot enforce that.  The alternative
    #: was every writer checking for itself, which is the second author the
    #: rest of this module exists to avoid.  Overridable per store, so a
    #: caller logging something else through this primitive names its own
    #: terminal record (or ``""`` for a log that has no ending).
    TERMINAL_EVENT: str = "mission_finished"

    def append(self, run_id: str, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Number it, write it, then wake the followers.  In that order.

        Numbered inside the lock so two threads writing to one run
        cannot collide, and written before the wake so a follower that
        reads the file rather than the notification cannot observe a
        gap.  ``last_seq`` is stamped from the envelope that was just
        written and never from an object somebody was holding.

        **One ending per claim.**  A process that :meth:`hold` s a run and
        then tries to append :data:`TERMINAL_EVENT` after somebody else has
        already appended one *since the claim was taken* is refused with
        :class:`RunClosed` rather than allowed to write a second ending
        with a different outcome.  Refusing and not silently dropping: the
        caller is the only one who can decide what a run whose log was
        closed underneath it should say, and a store that swallowed the
        write would tell it nothing happened.  A run nobody claimed is
        appended to exactly as it always was — including a ``--resume``,
        which legitimately writes a second ending onto a log an earlier
        stretch closed as ``incomplete``, because that ending was there
        before this process claimed the run.
        """
        with self._arrived, self._transaction():
            self._refuse_second_ending(run_id, record)
            run = self._read_meta(run_id)
            value={"seq":run.last_seq+1,"at":now(),"record":dict(record)}
            if self.capture is not None:
                head=self._log_head(run)
                value.update(run_id=run_id,previous_sha256=head["sha256"])
            envelope=self.project_native("native.event",value)
            if self.capture is None:
                fsync_append(self.log_path(run_id),json.dumps(envelope,ensure_ascii=False,
                    allow_nan=False,default=str))
            else:
                import hashlib
                raw=json.dumps(envelope,ensure_ascii=False,allow_nan=False,
                    sort_keys=True,separators=(",", ":")).encode("utf-8")
                self._budget.write(self.log_path(run_id),raw+b"\n",append=True,
                    expected_size=head["bytes"])
                run.log_head={"sha256":hashlib.sha256(raw).hexdigest(),
                    "bytes":head["bytes"]+len(raw)+1}
            run.last_seq=int(envelope["seq"])
            self._write_meta(run)
            self._arrived.notify_all()
            return {key:envelope[key] for key in ("seq","at","record")}

    def _refuse_second_ending(self, run_id: str,
                              record: Mapping[str, Any]) -> None:
        """Raise :class:`RunClosed` if this ending would be the second one.

        Costs a read of the log only on the record that ends it, which
        happens once per run.  Silent for an unclaimed run — see
        :meth:`append`.
        """
        if not self.TERMINAL_EVENT:
            return
        if record.get("event") != self.TERMINAL_EVENT:
            return
        watermark = self._claimed.get(run_id)
        if watermark is None:
            return
        for envelope in self.since(run_id, watermark):
            other = dict(envelope.get("record") or {})
            if other.get("event") == self.TERMINAL_EVENT:
                raise RunClosed(
                    f"{run_id}: another process already wrote this run's "
                    f"`{self.TERMINAL_EVENT}` (outcome "
                    f"{other.get('outcome', '?')!r}) while it was running. "
                    f"This ending is refused rather than appended second.")

    def since(self, run_id: str, cursor: int = 0) -> List[Dict[str, Any]]:
        """Every envelope after *cursor*, oldest first.

        A line that will not parse is skipped rather than fatal.  Only
        the last line can tear — a process killed between the write and
        the fsync — and the alternative is a transcript that will not
        open again, ever.
        """
        with self._lock, self._transaction():
            if self.capture is not None:
                return self._captured_since(run_id,cursor)
            path = self.log_path(run_id)
            if not path.exists():
                raise NoSuchRun(run_id)
            out: List[Dict[str, Any]] = []
            with path.open(encoding="utf-8") as log:
                for line in log:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        envelope = json.loads(line)
                    except ValueError:
                        continue
                    if int(envelope.get("seq", 0)) > cursor:
                        out.append(self.project_native("native.event", envelope))
            return out

    @staticmethod
    def _log_head(run):
        from core.runtime.capture_scope import MAX_FILE_BYTES
        head=run.log_head
        if (not isinstance(head,dict) or set(head)!={"sha256","bytes"}
                or type(head["bytes"]) is not int or not 0<=head["bytes"]<=MAX_FILE_BYTES
                or not isinstance(head["sha256"],str) or type(run.last_seq) is not int or run.last_seq<0
                or run.last_seq==0 and head!={"sha256":"","bytes":0}
                or run.last_seq>0 and (head["bytes"]==0 or not re.fullmatch("[0-9a-f]{64}",head["sha256"]))):
            raise ValueError("Prior native transcript unavailable.")
        return head

    def _captured_since(self,run_id,cursor,*,project=True):
        import hashlib
        from core.runtime.capture import decode
        from core.runtime.capture_scope import MAX_FILE_BYTES
        if type(cursor) is not int:raise ValueError("Invalid transcript cursor.")
        run=self._read_meta(run_id)  # Current canonical authority before log open.
        head=self._log_head(run)
        raw=self.read_native_file(self.log_path(run_id),MAX_FILE_BYTES,expected_size=head["bytes"])
        previous="";seq=0;selected=[]
        for line in raw.splitlines(keepends=True):
            if not line.endswith(b"\n"):raise ValueError("Prior native transcript unavailable.")
            body=line[:-1];envelope=decode(body)
            if (set(envelope)!={"seq","at","record","run_id","previous_sha256"}
                    or envelope["run_id"]!=run_id or type(envelope["seq"]) is not int
                    or envelope["seq"]!=seq+1 or envelope["previous_sha256"]!=previous
                    or not isinstance(envelope["record"],dict)
                    or json.dumps(envelope,ensure_ascii=False,allow_nan=False,sort_keys=True,
                        separators=(",", ":")).encode("utf-8")!=body):
                raise ValueError("Prior native transcript unavailable.")
            seq+=1;previous=hashlib.sha256(body).hexdigest()
            if seq>cursor:selected.append(envelope)
        if seq!=run.last_seq or previous!=head["sha256"]:
            raise ValueError("Prior native transcript unavailable.")
        # No unverified frame reaches either projection or a consumer.
        return [self._public_native_event(value) for value in selected] if project else selected

    def _public_native_event(self,envelope):
        clean=self.project_native("native.event.read",envelope)
        return {key:clean[key] for key in ("seq","at","record")}

    def _captured_follow(self,run_id,cursor,stop,poll_s):
        while stop is None or not stop.is_set():
            with self._lock,self._transaction():
                batch=self._captured_since(run_id,cursor,project=False)
            for envelope in batch:
                if stop is not None and stop.is_set():return
                with self._lock,self._transaction():
                    # A cached, verified batch is not a cached permission or mask.
                    self._read_meta(run_id)
                    current=self._public_native_event(envelope)
                cursor=current["seq"]
                yield current
            if batch:continue
            with self._arrived:
                if stop is not None and stop.is_set():return
                self._arrived.wait(poll_s)
            yield None

    def records(self, run_id: str, cursor: int = 0) -> List[Dict[str, Any]]:
        """:meth:`since`, unwrapped — the records as they were emitted.

        What a replay hands to something that speaks the event
        vocabulary and has no business knowing this module exists.
        """
        return [dict(e.get("record") or {}) for e in self.since(run_id, cursor)]

    def follow(self, run_id: str, cursor: int = 0, *,
               stop: Optional[threading.Event] = None,
               poll_s: float = POLL_S) -> Iterator[Optional[Dict[str, Any]]]:
        """Replay from *cursor*, then block for what comes next.

        Yields envelopes, and a ``None`` whenever the wait times out so
        the caller can send a heartbeat and notice a reader that has
        gone away.  The wake is a :class:`threading.Condition` rather
        than a directory poll — a writer in this process notifies
        directly, and the timeout is a bound on how long a *reader*
        waits, not the mechanism by which it learns.

        Ends when *stop* is set.  Without one it never ends, which is
        correct for a subscriber the caller drives and closes.
        """
        if self.capture is not None:
            yield from self._captured_follow(run_id,cursor,stop,poll_s)
            return
        for envelope in self.since(run_id, cursor):
            cursor = max(cursor, int(envelope.get("seq", 0)))
            yield envelope
        while stop is None or not stop.is_set():
            with self._arrived:
                self._arrived.wait(poll_s)
            fresh = self.since(run_id, cursor)
            if not fresh:
                yield None
                continue
            for envelope in fresh:
                cursor = max(cursor, int(envelope.get("seq", 0)))
                yield envelope
