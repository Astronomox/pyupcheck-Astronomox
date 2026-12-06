"""Local response cache with TTL."""

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

CACHE_DIR = Path(os.environ.get("PYUPCHECK_CACHE_DIR", Path.home() / ".cache" / "pyupcheck"))
# How long an entry is trusted depends on what it describes:
DEFAULT_TTL = 24 * 3600            # what PyPI lists: new releases appear any time
NOTES_TTL = 7 * 24 * 3600          # release notes and file listings; callers also pass
                                   # ``since`` so a newer release refreshes them sooner
LOCATION_TTL = 30 * 24 * 3600      # where a project keeps its notes: rarely moves
IMMUTABLE_TTL = 90 * 24 * 3600     # what a published release contains never changes
MAX_CACHE_BYTES = 300 * 1024 * 1024  # least recently used entries go above this

_disabled = False


def disable_cache():
    global _disabled
    _disabled = True


def _key_path(key: str) -> Path:
    h = hashlib.sha256(key.encode()).hexdigest()[:32]
    return CACHE_DIR / f"{h}.json"


def cache_get(key: str, ttl: int = DEFAULT_TTL, since: float | None = None) -> Any | None:
    """The cached value; None when there is none, it is older than ``ttl``
    seconds, or it was written before ``since`` (a timestamp after which
    the source is known to have changed, such as a new release)."""
    if _disabled:
        return None
    path = _key_path(key)
    try:
        if not path.exists():
            return None
        with open(path, encoding="utf-8") as f:
            entry = json.load(f)
        if time.time() - entry["ts"] > ttl:
            path.unlink(missing_ok=True)
            return None
        if since is not None and entry["ts"] < since:
            return None  # stale, but kept: the refreshed value replaces it
        try:
            os.utime(path)  # recently used: pruned last
        except OSError:
            pass
        return entry["data"]
    except Exception:
        return None


_dir_ready: Path | None = None


def _ensure_dir() -> None:
    """The cache folder, readable only by you: with a token it can hold the
    file listings of private repositories. A folder made by an older version
    is tightened too (once per run)."""
    global _dir_ready
    if _dir_ready == CACHE_DIR:
        return
    CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CACHE_DIR, 0o700)  # mkdir's mode is masked by the umask
    except OSError:
        pass
    _dir_ready = CACHE_DIR
    prune()


def prune(limit: int = MAX_CACHE_BYTES) -> int:
    """Keep the cache under ``limit`` bytes: when it is over, delete the
    least recently used entries until it is at three quarters of the limit.
    Also removes temporary files a crashed run left behind. Returns how
    many files were deleted."""
    entries = []
    total = 0
    removed = 0
    stale_tmp = time.time() - 3600
    try:
        with os.scandir(CACHE_DIR) as it:
            for e in it:
                try:
                    st = e.stat()
                except OSError:
                    continue
                if e.name.endswith(".tmp") and st.st_mtime < stale_tmp:
                    try:
                        os.unlink(e.path)
                        removed += 1
                    except OSError:
                        pass
                elif e.name.endswith(".json"):
                    entries.append((st.st_mtime, st.st_size, e.path))
                    total += st.st_size
    except OSError:
        return removed
    if total <= limit:
        return removed
    for _used, size, path in sorted(entries):
        if total <= limit * 3 // 4:
            break
        try:
            os.unlink(path)
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


def cache_set(key: str, data: Any):
    if _disabled:
        return
    tmp = None
    try:
        _ensure_dir()
        path = _key_path(key)
        # dumps, not dump: dump streams through the pure-Python encoder, which
        # took a third of a cold deep check for a large package
        text = json.dumps({"ts": time.time(), "data": data}, separators=(",", ":"))
        # write then rename: a reader on another thread never sees half a file.
        # The temporary file is created new (never an existing file or link)
        # and private to you.
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        tmp = None
    except Exception:
        pass
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def cache_clear() -> int:
    """Delete all cache entries. Returns count removed."""
    count = 0
    if CACHE_DIR.exists():
        for f in CACHE_DIR.glob("*.json"):
            f.unlink(missing_ok=True)
            count += 1
    return count
