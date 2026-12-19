"""Crash-durable persistence: a checksummed append-only journal with group commit.

Every accepted mutation and every first response (refusals included, so retries can be
replayed) is one journal record. `append` only queues the record (the caller holds the engine
lock, so queue order is the order the state changed) and the engine lock is released before any
file I/O. Before a response is sent, its request calls `wait`, which writes everything queued so
far with one `write` (whichever waiting request gets the file first writes for all of them, so a
burst of 50 shares a few writes instead of queueing 50 behind the engine lock). A syncer thread
flushes to the device (see `Journal` and `_flush_pages`). A SIGKILL never loses an answer the service has given.

Durability levels: see `Journal`.

File format: records `[length u32][crc32 u32][JSON payload]`; a zero length ends the log. The
file is preallocated in large chunks so a flush needs no filesystem metadata work. A torn
final record (killed mid-write, never acknowledged) fails its checksum and is discarded at
startup, which also zeroes everything after the last good record. A reset or an import
replaces the whole file atomically (write a new file, fsync, rename, fsync the directory).
"""
from __future__ import annotations

import json
import os
import struct
import sys
import threading
import time
import zlib
from typing import Optional

HEADER = struct.Struct("<II")
CHUNK = 4 << 20            # allocation step as the log grows
FIRST = 1 << 20            # room allocated after a reset or an import
MAX_RECORD = 1 << 30
_SYNC = getattr(os, "fdatasync", os.fsync)
PAGE = 4096
SYNC_INTERVAL = 0.02       # seconds the syncer sleeps between looks at the journal
# A flush to the device costs 0.1-0.9 s on a virtual disk, and a write that lands on a page the
# kernel is writing out waits for it (measured: a request in several hundred stalled 0.2-1.1 s).
# Records are in the kernel's page cache the moment they are written, which is all a killed
# process or container needs, so the flush only guards against losing power. It therefore waits
# for a quiet moment (or `SYNC_LATEST`), and the space ahead of the log is zero-filled and flushed
# by the syncer *before* the log reaches it, so no write ever lands on a page the kernel writes.
# The page the log is being appended to is left out of those flushes too (see `_flush_pages`):
# a write that lands on it while it is on its way to the device waits for the device, which was
# measured at up to 8 s on a virtual disk. It is flushed whole once the log is idle.
SYNC_QUIET = 0.5           # flush once no record has been written for this long ...
SYNC_LATEST = 30.0         # ... or when the oldest unflushed record is this old
SYNC_IDLE = 3.0            # flush the page being appended to once nothing is written for this long


_COMPACT = json.JSONEncoder(separators=(",", ":")).encode     # built once: not per record


def dumps(value) -> bytes:
    """Compact ASCII JSON, as a record payload."""
    return _COMPACT(value).encode("ascii")


def encode(value) -> bytes:
    """One framed record."""
    payload = dumps(value)
    return HEADER.pack(len(payload), zlib.crc32(payload)) + payload


def decode(blob: bytes) -> tuple:
    """`(records, end offset)` of the valid prefix of a journal file's bytes."""
    records, at = [], 0
    while at + HEADER.size <= len(blob):
        length, crc = HEADER.unpack_from(blob, at)
        if length == 0 or length > MAX_RECORD:
            break
        payload = blob[at + HEADER.size: at + HEADER.size + length]
        if len(payload) < length or zlib.crc32(payload) != crc:
            break
        try:
            records.append(json.loads(payload))
        except ValueError:
            break
        at += HEADER.size + length
    return records, at


def _write_at(fd: int, data: bytes, offset: int) -> None:
    """Write all of `data` at `offset` (`os.pwrite` where it exists)."""
    if hasattr(os, "pwrite"):
        view = memoryview(data)
        while view:
            written = os.pwrite(fd, view, offset)
            view, offset = view[written:], offset + written
    else:  # pragma: no cover - development on platforms without pwrite
        os.lseek(fd, offset, os.SEEK_SET)
        os.write(fd, data)


def _load_sync_file_range():
    """`sync_file_range(2)` through libc, or None where there is none (not Linux)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes  # pylint: disable=import-outside-toplevel
        function = ctypes.CDLL(None, use_errno=True).sync_file_range
        function.argtypes = [ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_uint]
        function.restype = ctypes.c_int
        return function
    except (OSError, AttributeError, ImportError):
        return None


_RANGE_SYNC = _load_sync_file_range()
_WAIT_BEFORE, _WRITE, _WAIT_AFTER = 1, 2, 4


def _flush_pages(fd: int, start: int, stop: int) -> int:
    """Flush the whole pages of `[start, stop)` to the device without touching the page that
    holds `stop` (the one the log is still being appended to), so that a write to the log never
    waits for a flush. The space is already allocated and zero-filled, so there is no file
    metadata to commit. Returns the offset up to which the file is now flushed. Where there is
    no `sync_file_range`, or it fails, this is a plain `fdatasync` of everything."""
    stop -= stop % PAGE
    start -= start % PAGE
    if stop <= start:
        return start
    if _RANGE_SYNC is not None and _RANGE_SYNC(fd, start, stop - start,
                                               _WAIT_BEFORE | _WRITE | _WAIT_AFTER) == 0:
        return stop
    _SYNC(fd)
    return stop


_ZEROS = bytes(1 << 20)


def _extend(fd: int, size: int) -> None:
    """Make the file at least `size` bytes, as zeros that have really been written. (Space that
    is only reserved is turned into data by the file system when the first record lands, and
    that bookkeeping is what a later device flush makes the writers wait for.)"""
    at = os.fstat(fd).st_size
    while at < size:
        piece = min(len(_ZEROS), size - at)
        _write_at(fd, _ZEROS if piece == len(_ZEROS) else _ZEROS[:piece], at)
        at += piece


class Journal:  # pylint: disable=too-many-instance-attributes
    """The journal file. `append` and `replace` are called with the engine lock held, so the
    file order is the order the state changed.

    Every record is `write()`n to the file before its response is sent, so it lives in the
    kernel's page cache and survives any death of the process (SIGKILL, OOM, `docker kill`)
    or of the container. A background syncer thread flushes the file to the device in the
    next quiet moment (or within `SYNC_LATEST`), coalescing everything written meanwhile (group
    commit); flushing is kept rare because a flush stalls the writes made during it. With
    `strict=True` (`EXPOSURE_FSYNC=ack`) a response additionally waits for that flush, which
    also covers losing power at the cost of one device flush per response batch.
    """

    def __init__(self, path: str, strict: Optional[bool] = None):
        self.path = path
        self.strict = (os.environ.get("EXPOSURE_FSYNC", "") == "ack") if strict is None \
            else strict
        self._dir = os.path.dirname(os.path.abspath(path))
        os.makedirs(self._dir, exist_ok=True)
        self._cond = threading.Condition()     # syncer wake-ups and strict-mode waiters
        self._fd_lock = threading.Lock()       # the file: its descriptor, end and writes
        self._queue_lock = threading.Lock()    # the queue of records not yet written
        self._sync_lock = threading.Lock()     # the syncer's descriptor (never taken by a write)
        self._grow_lock = threading.Lock()     # the file's allocated size (a write may take it to grow)
        self._pending: list = []
        self._queued = 0                       # tickets issued
        self._written = 0                      # tickets whose records are in the file
        self._synced = 0                       # tickets flushed to the device
        self._last_write = time.monotonic()
        self._tail_dirty = False               # the page being appended to is not flushed yet
        try:
            os.unlink(path + ".new")           # a replacement that never became the journal
        except FileNotFoundError:
            pass
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(os.dup(self._fd), "rb", closefd=True) as handle:
            records, self._end = decode(handle.read())
        self._loaded = self._split(records)
        os.ftruncate(self._fd, self._end)      # drop a torn tail and any stale bytes after it
        self._allocated = 0
        self._room(CHUNK)
        _SYNC(self._fd)
        self._flushed = self._end              # the syncer's: the file is flushed up to here
        self._sync_fd = os.dup(self._fd)       # the syncer flushes through its own descriptor
        self._sync_directory()
        threading.Thread(target=self._syncer, name="journal-sync", daemon=True).start()

    @staticmethod
    def _split(records: list) -> tuple:
        reset, rows, floor, inherited = None, [], 0, 0
        for record in records:
            if record.get("t") == "reset":
                reset, rows = record["reset"], []
                floor, inherited = record.get("floor", 0), record.get("inherited", 0)
            else:
                rows.append(record["row"])
        return reset, rows, floor, inherited

    def _sync_directory(self) -> None:
        if not hasattr(os, "O_DIRECTORY"):
            return
        fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _room(self, extra: int) -> None:
        """Keep at least `extra` allocated bytes after the end of the log. (The syncer normally
        stays ahead of the log, see `_grow`; this is the fallback and the start.)"""
        if self._end + extra > self._allocated:
            with self._grow_lock:
                if self._end + extra > self._allocated:
                    target = -(-(self._end + extra + CHUNK) // PAGE) * PAGE
                    _extend(self._fd, target)
                    self._allocated = target

    def _grow(self) -> None:
        """Syncer: zero-fill and flush `CHUNK` more bytes ahead of the log once less than that is
        left, so the log never writes into pages that are dirty from the fill."""
        if self._allocated - self._end >= CHUNK or not hasattr(os, "pwrite"):
            return                 # (without `pwrite`, writes move the shared file position)
        with self._sync_lock:
            with self._grow_lock:
                first, target = self._allocated, -(-(self._allocated + CHUNK) // PAGE) * PAGE
                _extend(self._sync_fd, target)
            _flush_pages(self._sync_fd, first, target)
            with self._grow_lock:
                self._allocated = max(self._allocated, target)

    # --- reading (startup only) ------------------------------------------------------------

    def load(self) -> tuple:
        """`(reset body or None, [journal rows as dicts], earliest readable day, rows of an
        older service's document)` as last committed."""
        return self._loaded

    # --- writing -------------------------------------------------------------------------

    def append(self, row: dict) -> int:
        """Queue a journal row; returns its ticket (see `wait`). Does no I/O."""
        with self._queue_lock:
            self._pending.append(row)
            self._queued += 1
            return self._queued

    def _flush(self) -> None:
        """Write every queued record with one write. The caller holds `_fd_lock`."""
        with self._queue_lock:
            batch, self._pending = self._pending, []
            upto = self._queued
        if not batch:
            return
        try:
            blob = b"".join([encode({"t": "row", "row": row}) for row in batch])
            self._room(len(blob))
            _write_at(self._fd, blob, self._end)
        except BaseException as error:  # pylint: disable=broad-exception-caught
            # An answer must never outrun the file: if it cannot be written, die and let a
            # restart recover what was acknowledged.
            sys.stderr.write(f"journal write failed: {error!r}\n")
            sys.stderr.flush()
            os._exit(70)
        self._end += len(blob)
        self._written = upto
        self._last_write = time.monotonic()
        if self.strict:                # otherwise the syncer polls: no thread wake-up per write
            with self._cond:
                self._cond.notify_all()

    def replace(self, reset: Optional[dict], rows: list, floor: int = 0, inherited: int = 0) -> None:
        """Replace the whole journal (reset or import) atomically. The caller holds the engine
        lock, so nothing new is queued meanwhile."""
        self.wait(self._queued)
        blob = encode({"t": "reset", "reset": reset, "floor": floor, "inherited": inherited}) + b"".join(
            encode({"t": "row", "row": row}) for row in rows)
        staging = self.path + ".new"
        fd = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                     0o644)
        try:
            _write_at(fd, blob, 0)
            _extend(fd, len(blob) + FIRST)
            if self.strict:
                os.fsync(fd)
        finally:
            os.close(fd)
        with self._fd_lock, self._sync_lock:
            os.close(self._fd)
            os.close(self._sync_fd)
            for attempt in range(200):         # Windows: a handle mid-flush blocks the rename
                try:
                    os.replace(staging, self.path)
                    break
                except PermissionError:
                    if attempt == 199 or os.name != "nt":
                        raise
                    time.sleep(0.01)
            self._fd = os.open(self.path, os.O_RDWR | getattr(os, "O_BINARY", 0))
            self._sync_fd = os.dup(self._fd)
            self._end = self._flushed = len(blob)
            self._tail_dirty = False
            with self._grow_lock:
                self._allocated = len(blob) + FIRST
            with self._queue_lock:
                self._queued += 1
                self._written = self._queued
            ticket = self._queued
        if self.strict:
            self._sync_directory()
        with self._cond:
            self._cond.notify_all()
        self.wait(ticket)

    @property
    def issued(self) -> int:
        """The ticket of the newest queued record."""
        return self._queued

    def wait(self, ticket: int) -> None:
        """Make the record with `ticket` (and every earlier one) part of the file, which is
        already safe from a process kill; in strict mode also wait until it is flushed to the
        device."""
        if self._written < ticket:
            with self._fd_lock:
                if self._written < ticket:
                    self._flush()
        if self.strict and self._synced < ticket:
            with self._cond:
                while self._synced < ticket:
                    self._cond.wait()

    def _lull(self, seen: int) -> None:
        """Let a burst of writes finish before flushing. A device flush stalls the writes made
        meanwhile (the file system commits its journal around it), and nothing needs it sooner:
        the bytes are already in the kernel, which is what survives a killed process or
        container. So wait for a quiet moment, but never longer than `SYNC_LATEST`."""
        deadline = time.monotonic() + SYNC_LATEST
        while time.monotonic() < deadline:
            time.sleep(SYNC_QUIET)
            self._grow()
            if self._written == seen:
                return
            seen = self._written

    def _syncer(self) -> None:
        try:
            while True:
                self._grow()
                with self._cond:
                    if self._written == self._synced:
                        self._cond.wait(SYNC_INTERVAL)
                    if self._written == self._synced:
                        if self._tail_dirty and time.monotonic() - self._last_write >= SYNC_IDLE:
                            with self._sync_lock:      # nothing is being written: flush it all
                                _SYNC(self._sync_fd)
                            self._tail_dirty = False
                        continue
                    target = self._written
                if not self.strict:
                    self._lull(target)
                    target = self._written
                with self._sync_lock:          # a write never waits for this lock or the flush
                    if self.strict:
                        _SYNC(self._sync_fd)
                    else:                      # whole pages only: see `_flush_pages`
                        self._flushed = _flush_pages(self._sync_fd, self._flushed, self._end)
                        self._tail_dirty = True
                with self._cond:
                    self._synced = target
                    self._cond.notify_all()
        except BaseException as error:  # pylint: disable=broad-exception-caught
            # Answers must never outrun the disk: if it fails, die and let a restart recover.
            sys.stderr.write(f"journal sync failed: {error!r}\n")
            sys.stderr.flush()
            os._exit(70)


def journal_path(environ: Optional[dict] = None) -> str:
    """Where the journal lives: `$EXPOSURE_JOURNAL`, else `$DATA_DIR/journal.log`."""
    environ = os.environ if environ is None else environ
    return environ.get("EXPOSURE_JOURNAL") or os.path.join(environ.get("DATA_DIR", "data"),
                                                          "journal.log")
