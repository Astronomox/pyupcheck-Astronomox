"""Local response cache: one SQLite database in the cache folder.

Each entry is stored compressed, with when it was written (``ttl`` and
``since`` are measured from that) and when it was last used (the least
recently used go first when the cache outgrows its limit). One database
rather than a file per entry: a run looks up hundreds of entries, and on
Windows each file opened is also scanned by antivirus software.

Entries also arrive from the shared index (shared_index.py), each with the
time it was fetched, so the same ``ttl`` and ``since`` rules judge them.

Where the database can't be used (a Python built without sqlite3, a
read-only folder), entries are kept in memory for the run instead."""

import atexit
import json
import os
import re
import threading
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from depshift import timings

try:
    import sqlite3
except ImportError:  # some Python builds (pyenv without libsqlite3) lack it
    sqlite3 = None  # type: ignore[assignment]

CACHE_DIR = Path(os.environ.get("PYUPCHECK_CACHE_DIR", Path.home() / ".cache" / "pyupcheck"))
DB_NAME = "cache.sqlite3"
# How long an entry is trusted depends on what it describes:
DEFAULT_TTL = 24 * 3600            # what PyPI lists: new releases appear any time
NOTES_TTL = 7 * 24 * 3600          # release notes and file listings; callers also pass
                                   # ``since`` so a newer release refreshes them sooner
LOCATION_TTL = 30 * 24 * 3600      # where a project keeps its notes: rarely moves
IMMUTABLE_TTL = 90 * 24 * 3600     # what a published release contains never changes
MAX_CACHE_BYTES = 300 * 1024 * 1024  # least recently used entries go above this
_TOUCH_AFTER = 3600   # a hit marks its entry used at most once an hour: reads stay reads
_PRUNE_EVERY = 2000   # writes between size checks in a long run (watch)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    key TEXT PRIMARY KEY,
    written REAL NOT NULL,
    used REAL NOT NULL,
    size INTEGER NOT NULL,
    value BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS entries_by_use ON entries (used);
"""
# files of the versions that kept one file per entry (named by a hash of the key)
_LEGACY = re.compile(r"[0-9a-f]{32}(\.\d+\.\d+\.tmp|\.json)")

_Error: tuple[type[Exception], ...] = (sqlite3.Error,) if sqlite3 else ()

_now = time.time
_disabled = False
# Each lookup borrows a connection of its own and gives it back after. One
# shared connection behind a lock made every thread wait while the lock's
# holder, its database call done, waited its turn to run Python again
# behind threads parsing release notes: on Windows a check spent most of
# its time in that queue. The lock now guards only the state below.
_lock = threading.Lock()
_returned = threading.Condition(_lock)   # a connection given back
_MAX_CONNECTIONS = 8
_idle: "list[sqlite3.Connection]" = []   # open, and no thread is using them
_ours: set[int] = set()                  # the connections of _opened, idle or in use
_count = 0                               # how many of them are open
_opened: tuple[str, int] | None = None   # (database, process) the connections belong to
_in_memory = False                       # the database can't be used: entries go to _memory
_memory: dict[str, tuple[float, float, bytes]] = {}
_rebuilt = False
_writes = 0
# for the shared index's builder (shared_index.py): the keys looked up or
# written, and how much of its life an entry is trusted for
_recorded: set[str] | None = None
_ttl_scale = 1.0


def disable_cache():
    global _disabled
    _disabled = True


def cache_get(key: str, ttl: int = DEFAULT_TTL, since: float | None = None) -> Any | None:
    """The cached value; None when there is none, it is older than ``ttl``
    seconds, or it was written before ``since`` (a timestamp after which
    the source is known to have changed, such as a new release)."""
    t = time.perf_counter()
    value = _cache_get(key, ttl, since)
    timings.cache_read(time.perf_counter() - t, value is not None)
    return value


def _cache_get(key: str, ttl: int, since: float | None) -> Any | None:
    if _disabled:
        return None
    if _recorded is not None:
        _recorded.add(key)
    now = _now()
    try:
        with _connection() as conn:
            if conn is None:
                with _lock:
                    row = _memory.get(key)
            else:
                row = conn.execute("SELECT written, used, value FROM entries WHERE key = ?",
                                   (key,)).fetchone()
            if row is None:
                return None
            written, used, blob = row
            if now - written > ttl * _ttl_scale or (since is not None and written < since):
                return None  # stale, but kept: the refreshed value replaces it
            if conn is not None and now - used > _TOUCH_AFTER:
                try:
                    conn.execute("UPDATE entries SET used = ? WHERE key = ?", (now, key))
                except _Error:
                    pass  # another process is writing: still a hit
    except _Error as e:
        _failed(e)
        return None
    try:
        return json.loads(zlib.decompress(blob))
    except (zlib.error, ValueError):
        return None


def cache_set(key: str, data: Any):
    t = time.perf_counter()
    try:
        _cache_set(key, data)
    finally:
        timings.cache_write(time.perf_counter() - t)


def _cache_set(key: str, data: Any):
    if _disabled:
        return
    if _recorded is not None:
        _recorded.add(key)
    try:
        blob = _pack(data)
    except Exception:
        return  # not something JSON can hold: not cached
    now = _now()
    try:
        with _connection() as conn:
            if conn is None:
                with _lock:
                    _memory[key] = (now, now, blob)
                return
            conn.execute("INSERT OR REPLACE INTO entries (key, written, used, size, value) "
                         "VALUES (?, ?, ?, ?, ?)", (key, now, now, len(key) + len(blob), blob))
            if _wrote(1):
                _prune(conn, MAX_CACHE_BYTES)
    except _Error as e:
        _failed(e)


def prune(limit: int = MAX_CACHE_BYTES) -> int:
    """Keep the cache under ``limit`` bytes: when it is over, delete the
    least recently used entries until it is at three quarters of the limit.
    Returns how many entries were deleted. Runs once when a run first uses
    the cache, and every few thousand writes after that."""
    try:
        with _connection() as conn:
            return 0 if conn is None else _prune(conn, limit)
    except _Error as e:
        _failed(e)
        return 0


def usage() -> tuple[int, int]:
    """How many entries the cache holds, and their size in bytes."""
    try:
        with _connection() as conn:
            if conn is None:
                with _lock:
                    return len(_memory), sum(len(k) + len(v[2]) for k, v in _memory.items())
            count, size = conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM entries").fetchone()
            return count, size
    except _Error as e:
        _failed(e)
        return 0, 0


def cache_clear() -> int:
    """Delete every cache entry, and the files of versions that kept one
    file per entry. Returns how many entries were removed."""
    count = _remove_legacy_files()
    if not (CACHE_DIR / DB_NAME).exists() and not _memory:
        return count
    try:
        with _connection() as conn:
            if conn is None:
                with _lock:
                    count += len(_memory)
                    _memory.clear()
                return count
            count += conn.execute("DELETE FROM entries").rowcount
            conn.execute("PRAGMA incremental_vacuum").fetchall()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    except _Error as e:
        _failed(e)
    return count


# ── for the shared index (shared_index.py) ────────────────────────────────────

def record(keys: set[str] | None) -> None:
    """Add the key of every entry looked up or written from now on to
    ``keys`` (None stops): the index's builder learns this way which entries
    a package's check reads."""
    global _recorded
    _recorded = keys


def export(keys) -> list[tuple[str, float, Any]]:
    """The entries the cache holds under these keys, sorted by key, each with
    the time it was written."""
    rows = []
    try:
        with _connection() as conn:
            for key in sorted(set(keys)):
                if conn is None:
                    with _lock:
                        hit = _memory.get(key)
                    row = (hit[0], hit[2]) if hit else None
                else:
                    row = conn.execute("SELECT written, value FROM entries WHERE key = ?", (key,)).fetchone()
                if row is not None:
                    rows.append((key, row[0], row[1]))
    except _Error as e:
        _failed(e)
        return []
    out = []
    for key, written, blob in rows:
        try:
            out.append((key, written, json.loads(zlib.decompress(blob))))
        except (zlib.error, ValueError):
            continue
    return out


def merge(entries) -> int:
    """Add entries fetched elsewhere, each keeping the time it was fetched:
    ``ttl`` and ``since`` then judge it as if this machine had fetched it
    then. An entry the cache has from that time or later is kept. Returns
    how many were added, or -1 when the database refused them (busy)."""
    if _disabled:
        return 0
    now = _now()
    rows = []
    for key, written, value in entries:
        try:
            blob = _pack(value)
        except Exception:
            continue
        rows.append((key, written, now, len(key) + len(blob), blob))
    if not rows:
        return 0
    try:
        with _connection() as conn:
            if conn is None:
                added = 0
                with _lock:
                    for key, written, used, _size, blob in rows:
                        have = _memory.get(key)
                        if have is None or have[0] < written:
                            _memory[key] = (written, used, blob)
                            added += 1
                return added
            try:
                before = conn.total_changes
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany("INSERT OR REPLACE INTO entries (key, written, used, size, value) "
                                 "SELECT ?1, ?2, ?3, ?4, ?5 WHERE NOT EXISTS "
                                 "(SELECT 1 FROM entries WHERE key = ?1 AND written >= ?2)", rows)
                conn.execute("COMMIT")
                added = conn.total_changes - before
            except _Error:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except _Error:
                    pass
                raise
            if _wrote(added):
                _prune(conn, MAX_CACHE_BYTES)
            return added
    except _Error as e:
        _failed(e)
        return -1


def _pack(data: Any) -> bytes:
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 6)


# ── the database ──────────────────────────────────────────────────────────────

@contextmanager
def _connection() -> "Iterator[sqlite3.Connection | None]":
    """A connection only this thread uses until the block ends (None: the
    database can't be used, and entries stay in memory)."""
    conn = _borrow()
    try:
        yield conn
    finally:
        if conn is not None:
            _give_back(conn)


def _borrow() -> "sqlite3.Connection | None":
    """An idle connection, or a new one: the first in a process and folder
    makes the database ready (created, or made again when damaged). Waits
    when all of them are in use. None when the database can't be used."""
    global _count
    path = CACHE_DIR / DB_NAME
    here = (str(path), os.getpid())
    with _lock:
        while True:
            if _opened != here:
                return _start(path, here)
            if _in_memory:
                return None
            if _idle:
                return _idle.pop()
            if _count < _MAX_CONNECTIONS:
                _count += 1
                break
            _returned.wait()
    try:
        conn = _connect(path)
    except (OSError, sqlite3.Error) as e:
        with _lock:
            if _opened == here:
                _count -= 1
                _returned.notify()
        raise sqlite3.OperationalError(f"can't open another connection: {e}") from e
    with _lock:
        if _opened == here:
            _ours.add(id(conn))
    return conn  # (made again since it opened: closed when given back)


def _give_back(conn: "sqlite3.Connection") -> None:
    global _count
    with _lock:
        if id(conn) in _ours:
            if not _in_memory and _opened is not None and _opened[1] == os.getpid():
                _idle.append(conn)
                _returned.notify()
                return
            _ours.discard(id(conn))
            _count -= 1
            _returned.notify()
    _close_quietly(conn)  # a database since given up or made again


def _start(path: Path, here: tuple[str, int]) -> "sqlite3.Connection | None":
    """With _lock held: start using the database at ``path`` in this process,
    and return its first connection (None: entries stay in memory)."""
    global _opened, _in_memory, _count
    _forget()
    _opened, _in_memory, _count = here, False, 0
    _memory.clear()
    if sqlite3 is None:
        _in_memory = True
        return None
    try:
        conn = _open(path)
    except (OSError, sqlite3.Error):
        _in_memory = True
        return None
    _prune(conn, MAX_CACHE_BYTES)
    _count = 1
    _ours.add(id(conn))
    return conn


def _forget() -> None:
    """With _lock held: stop using the connections open now. Idle ones this
    process opened are closed (a child process leaves its parent's alone);
    ones in use close when they are given back."""
    if _opened is not None and _opened[1] == os.getpid():
        for conn in _idle:
            _close_quietly(conn)
    _idle.clear()
    _ours.clear()
    _returned.notify_all()


def _wrote(n: int) -> bool:
    """Count ``n`` entries written; True when the count passes a multiple of
    _PRUNE_EVERY: time to check the cache's size."""
    global _writes
    with _lock:
        before, _writes = _writes, _writes + n
    return before // _PRUNE_EVERY != _writes // _PRUNE_EVERY


def _connect(path: Path) -> "sqlite3.Connection":
    """Another connection to a database _open made ready (write-ahead
    logging is a setting of the file; this one is the connection's)."""
    conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False, isolation_level=None)
    try:
        conn.execute("PRAGMA synchronous = NORMAL")
    except BaseException:
        conn.close()
        raise
    return conn


def _open(path: Path) -> "sqlite3.Connection":
    _ensure_dir()
    created = _create(path)
    for attempt in range(2):
        conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False, isolation_level=None)
        try:
            if created:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")  # before the first table
            conn.execute("PRAGMA journal_mode = WAL").fetchall()
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(_SCHEMA)
        except sqlite3.OperationalError:
            conn.close()
            raise  # busy for 10 s, read-only, disk full: not damage
        except sqlite3.DatabaseError:  # not a database, or damaged: start again
            conn.close()
            if attempt:
                raise
            _remove_database(path)
            created = _create(path)
            continue
        if created:
            _remove_legacy_files()
        return conn
    raise AssertionError("unreachable")


def _create(path: Path) -> bool:
    """Create the database file, private to you: with a token the cache holds
    private repositories' file listings. SQLite gives its -wal and -shm files
    the same mode. False when it already exists."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        return True
    except FileExistsError:
        return False


def _ensure_dir() -> None:
    """The cache folder, readable only by you. A folder made by an older
    version is tightened too."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CACHE_DIR, 0o700)  # mkdir's mode is masked by the umask
    except OSError:
        pass


def _prune(conn: "sqlite3.Connection", limit: int) -> int:
    try:
        (total,) = conn.execute("SELECT COALESCE(SUM(size), 0) FROM entries").fetchone()
        if total <= limit:
            return 0
        doomed = []
        for key, size in conn.execute("SELECT key, size FROM entries ORDER BY used").fetchall():
            if total <= limit * 3 // 4:
                break
            doomed.append((key,))
            total -= size
        conn.execute("BEGIN")
        conn.executemany("DELETE FROM entries WHERE key = ?", doomed)
        conn.execute("COMMIT")
        conn.execute("PRAGMA incremental_vacuum").fetchall()  # give the space back
        return len(doomed)
    except _Error:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except _Error:
            pass
        return 0


def _failed(err: Exception) -> None:
    """A database error: a busy or full database is a miss; a damaged one is
    removed and made again, once per run (then entries stay in memory)."""
    global _opened, _rebuilt, _in_memory
    if isinstance(err, sqlite3.OperationalError):
        return
    with _lock:
        _forget()
        if _rebuilt:
            _in_memory = True
            return
        _rebuilt = True
        _remove_database(CACHE_DIR / DB_NAME)
        _opened = None  # the next lookup makes a new database


def _remove_database(path: Path) -> None:
    for name in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            name.unlink(missing_ok=True)
        except OSError:
            pass


def _remove_legacy_files() -> int:
    """Remove the entries older versions kept one file each: done once, when
    the database is made, and by cache-clear. Only files named the way they
    named them: the folder can be set to one that holds other files."""
    count = 0
    try:
        with os.scandir(CACHE_DIR) as it:
            for e in it:
                if _LEGACY.fullmatch(e.name) and e.is_file(follow_symlinks=False):
                    try:
                        os.unlink(e.path)
                        count += e.name.endswith(".json")
                    except OSError:
                        pass
    except OSError:
        pass
    return count


def _close_quietly(conn: "sqlite3.Connection") -> None:
    try:
        conn.close()
    except _Error:
        pass


def _close() -> None:
    """At exit: close the database, so its write-ahead log is folded in
    (connections a thread still uses at exit are left as they are)."""
    global _opened
    if not _lock.acquire(timeout=1):
        return
    try:
        _forget()
        _opened = None
    finally:
        _lock.release()


atexit.register(_close)
