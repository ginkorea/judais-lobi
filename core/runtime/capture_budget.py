"""A single bounded, private namespace for all captured native stores.

One process/thread and cross-process lock covers admission through fsync. The
budget includes atomic staging files and reserves SQLite's rollback journal.
No caller text, identity or transport credential is a quota record.
"""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import threading
import time
import uuid

from core.runtime.capture import CaptureUnavailable

MAX_ENTRIES = 4096
MAX_DEPTH = 16
LOCK_NAME = '.capture-budget.lock'


def read_private(root, path, maximum, *, live=None, expected_size=None):
    """A bounded immutable read of an existing owner-private namespace."""
    if (type(maximum) is not int or maximum<1
            or expected_size is not None and (type(expected_size) is not int or not 0<=expected_size<=maximum)):
        raise CaptureUnavailable()
    descriptors=[]
    try:
        parts=Path(path).relative_to(root).parts
        if not parts or len(parts)>MAX_DEPTH or any(p in {'','.','..'} for p in parts):
            raise CaptureUnavailable()
        if live is not None:live()
        parent=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
        descriptors.append(parent)
        def directory(fd):
            info=os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
                raise CaptureUnavailable()
        directory(parent)
        for part in parts[:-1]:
            parent=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=parent)
            descriptors.append(parent)
            directory(parent)
        fd=os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=parent)
        descriptors.append(fd)
        before=os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid!=os.geteuid()
                or before.st_mode&0o077 or before.st_nlink!=1 or before.st_size>maximum
                or expected_size is not None and before.st_size!=expected_size):
            raise CaptureUnavailable()
        data=bytearray()
        while True:
            if live is not None:live()
            chunk=os.read(fd,min(65536,maximum+1-len(data)))
            if not chunk:break
            data.extend(chunk)
            if len(data)>maximum:raise CaptureUnavailable()
        def identity(info):
            return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_nlink)
        if (identity(before)!=identity(os.fstat(fd))
                or identity(before)!=identity(os.stat(parts[-1],dir_fd=parent,follow_symlinks=False))):
            raise CaptureUnavailable()
        if live is not None:live()
        return bytes(data)
    except Exception:
        raise CaptureUnavailable() from None
    finally:
        for fd in reversed(descriptors):os.close(fd)


class CaptureBudget:
    def __init__(self, root, *, limit, file_limit, deadline=None):
        self.root = Path(root)
        self.limit, self.file_limit = limit, file_limit
        self._lock = threading.RLock()
        self._local = threading.local()
        self._reserved = 0
        self.deadline = deadline

    def require_live(self):
        if self.deadline is not None and time.time() >= self.deadline:
            raise CaptureUnavailable()

    @staticmethod
    def directory(fd):
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CaptureUnavailable()
        return info

    def file_info(self, fd):
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > self.file_limit()):
            raise CaptureUnavailable()
        return info

    def usage(self):
        root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        count = 0
        total = 0
        try:
            def walk(fd, depth):
                nonlocal count, total
                self.directory(fd)
                if depth > MAX_DEPTH:
                    raise CaptureUnavailable()
                with os.scandir(fd) as entries:
                    for entry in entries:
                        info = entry.stat(follow_symlinks=False)
                        count += 1
                        if count > MAX_ENTRIES:
                            raise CaptureUnavailable()
                        if stat.S_ISDIR(info.st_mode):
                            child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                            try: walk(child, depth + 1)
                            finally: os.close(child)
                        elif stat.S_ISREG(info.st_mode):
                            if (info.st_uid != os.geteuid() or info.st_mode & 0o077
                                    or info.st_nlink != 1 or info.st_size > self.file_limit()):
                                raise CaptureUnavailable()
                            total += info.st_size
                            if total > self.limit():
                                raise CaptureUnavailable()
                        else:
                            raise CaptureUnavailable()
            walk(root, 0)
            return total, count
        finally:
            os.close(root)

    @contextmanager
    def guard(self, growth=0, *, new_entries=0):
        if type(growth) is not int or growth < 0 or type(new_entries) is not int or new_entries < 0:
            raise CaptureUnavailable()
        with self._lock:
            self.require_live()
            fd = -1
            depth = getattr(self._local, 'depth', 0)
            try:
                if depth == 0:
                    root = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        self.directory(root)
                        fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=root)
                        self.file_info(fd)
                        if os.fstat(fd).st_size != 0: raise CaptureUnavailable()
                        fcntl.flock(fd, fcntl.LOCK_EX)
                        self.require_live()
                    finally: os.close(root)
                self._local.depth = depth + 1
                used, entries = self.usage()
                if used + self._reserved + growth > self.limit() or entries + new_entries > MAX_ENTRIES:
                    raise CaptureUnavailable()
                yield self.limit() - used - self._reserved
            except Exception:
                raise CaptureUnavailable() from None
            finally:
                self._local.depth = depth
                if fd >= 0: os.close(fd)

    def parent(self, path):
        path = Path(path)
        try:
            parts = path.relative_to(self.root).parts
        except ValueError:
            raise CaptureUnavailable() from None
        if not parts or len(parts) > MAX_DEPTH or any(p in {'', '.', '..'} or len(p) > 255 for p in parts):
            raise CaptureUnavailable()
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            self.directory(fd)
            for part in parts[:-1]:
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except FileNotFoundError:
                    with self.guard(new_entries=1):
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                self.directory(child)
                os.close(fd); fd = child
            return fd, parts[-1]
        except BaseException:
            os.close(fd)
            raise

    def ensure_directory(self, path):
        with self.guard():
            fd, _ = self.parent(Path(path) / '.directory-probe')
            os.close(fd)
        return Path(path)

    def ensure_file(self, path):
        self.write(path, b'', append=True)
        return Path(path)

    def write(self, path, wire, *, append=False, expected_size=None):
        if (not isinstance(wire, bytes) or len(wire) > self.file_limit()
                or expected_size is not None and (not append or type(expected_size) is not int or expected_size<0)):
            raise CaptureUnavailable()
        parent = fd = -1
        temporary = ''
        try:
            with self.guard():
                parent, leaf = self.parent(path)
                try:
                    existing = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
                except FileNotFoundError:
                    new = 1
                else:
                    try: self.file_info(existing)
                    finally: os.close(existing)
                    new = 0
                # Atomic replacement accounts for both old and staged bytes.
                with self.guard(len(wire), new_entries=new if append else 1):
                    if append:
                        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
                        if expected_size is None:flags |= os.O_CREAT
                        fd = os.open(leaf, flags, 0o600, dir_fd=parent)
                        size=self.file_info(fd).st_size
                        if (size + len(wire) > self.file_limit()
                                or expected_size is not None and size!=expected_size):raise CaptureUnavailable()
                    else:
                        temporary = '.capture-' + uuid.uuid4().hex
                        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
                    left = memoryview(wire)
                    while left:
                        written = os.write(fd, left)
                        if written <= 0: raise CaptureUnavailable()
                        left = left[written:]
                    os.fsync(fd)
                    os.close(fd); fd = -1
                    if not append:
                        os.replace(temporary, leaf, src_dir_fd=parent, dst_dir_fd=parent)
                        temporary = ''
                    os.fsync(parent)
        except Exception:
            raise CaptureUnavailable() from None
        finally:
            if fd >= 0: os.close(fd)
            if temporary:
                try: os.unlink(temporary, dir_fd=parent)
                except OSError: pass
            if parent >= 0: os.close(parent)

    def connect_sqlite(self, path):
        import sqlite3
        lease = self.guard(new_entries=1)  # at most one transient DELETE journal
        connection = None
        reserved = 0
        lease.__enter__()
        try:
            parent, leaf = self.parent(path)
            try:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
                try: size = self.file_info(fd).st_size
                finally: os.close(fd)
            finally: os.close(parent)
            budget = self
            class Cursor(sqlite3.Cursor):
                def execute(self, *args, **kwargs):
                    budget.require_live()
                    return super().execute(*args, **kwargs)
                def executemany(self, *args, **kwargs):
                    budget.require_live()
                    return super().executemany(*args, **kwargs)
                def executescript(self, *args, **kwargs):
                    budget.require_live()
                    return super().executescript(*args, **kwargs)
                def fetchone(self):
                    budget.require_live()
                    return super().fetchone()
                def fetchmany(self, *args, **kwargs):
                    budget.require_live()
                    return super().fetchmany(*args, **kwargs)
                def fetchall(self):
                    budget.require_live()
                    return super().fetchall()
                def __next__(self):
                    budget.require_live()
                    return super().__next__()
            class Connection(sqlite3.Connection):
                def execute(self, *args, **kwargs):
                    budget.require_live()
                    return self.cursor().execute(*args, **kwargs)
                def executemany(self, *args, **kwargs):
                    budget.require_live()
                    return self.cursor().executemany(*args, **kwargs)
                def executescript(self, *args, **kwargs):
                    budget.require_live()
                    return self.cursor().executescript(*args, **kwargs)
                def cursor(self, *args, **kwargs):
                    budget.require_live()
                    if args or kwargs:
                        raise CaptureUnavailable()
                    return super().cursor(factory=Cursor)
                def commit(self):
                    budget.require_live()
                    return super().commit()
                def close(self):
                    if getattr(self, '_budget_closed', False): return
                    self._budget_closed = True
                    try: super().close()
                    finally:
                        budget._reserved -= reserved
                        lease.__exit__(None, None, None)
                def __exit__(self, *args):
                    try:
                        if args[0] is None: budget.require_live()
                        return super().__exit__(*args)
                    finally: self.close()
            connection = sqlite3.connect(path, factory=Connection)
            connection.execute('PRAGMA journal_mode=DELETE')
            connection.execute('PRAGMA cache_spill=OFF')
            connection.execute('PRAGMA temp_store=MEMORY')
            page = connection.execute('PRAGMA page_size').fetchone()[0]
            free = self.limit() - self.usage()[0] - self._reserved
            # Space for database growth, every original page in a DELETE
            # journal, page headers and one generous sector/header margin.
            pages = (free + size - 65536) // (2 * page + 16)
            if pages < 1 or pages * page < size: raise CaptureUnavailable()
            pages = min(pages, self.file_limit() // page)
            actual = connection.execute(f'PRAGMA max_page_count={pages}').fetchone()[0]
            if actual > pages: raise CaptureUnavailable()
            reserved = max(0, pages * page - size) + pages * (page + 16) + 65536
            self._reserved += reserved
            return connection
        except Exception:
            if connection is not None:
                # close() owns the lease, including early setup failure.
                connection.close()
            else: lease.__exit__(None, None, None)
            raise CaptureUnavailable() from None
