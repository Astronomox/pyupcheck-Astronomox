"""Tests for the local response cache."""

import os
import sqlite3
import subprocess
import sys


def test_cache_set_and_get(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.cache_set("mykey", {"data": 42})
    result = cache.cache_get("mykey")
    assert result == {"data": 42}


def test_cache_miss_returns_none(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    result = cache.cache_get("nonexistent_key_xyz_999")
    assert result is None


def test_cache_ttl_expiry(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.cache_set("expkey", "value")
    # immediately get with ttl=0 should expire
    result = cache.cache_get("expkey", ttl=0)
    assert result is None


def test_cache_stores_various_types(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.cache_set("str", "hello")
    cache.cache_set("list", [1, 2, 3])
    cache.cache_set("dict", {"a": "b"})
    cache.cache_set("none_val", None)

    assert cache.cache_get("str") == "hello"
    assert cache.cache_get("list") == [1, 2, 3]
    assert cache.cache_get("dict") == {"a": "b"}
    assert cache.cache_get("none_val") is None


def test_cache_clear(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.cache_set("k1", 1)
    cache.cache_set("k2", 2)
    cache.cache_set("k3", 3)
    count = cache.cache_clear()
    assert count == 3
    assert cache.cache_get("k1") is None


def test_cache_disable(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.disable_cache()
    cache.cache_set("key", "value")
    assert cache.cache_get("key") is None


def test_cache_key_collision_resistance(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)

    cache.cache_set("key:a", "value_a")
    cache.cache_set("key:b", "value_b")
    assert cache.cache_get("key:a") == "value_a"
    assert cache.cache_get("key:b") == "value_b"


def test_a_damaged_database_is_made_again(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "c")
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / cache.DB_NAME).write_bytes(b"not a database " * 100)
    cache.cache_set("k", [1, 2])
    assert cache.cache_get("k") == [1, 2]


def test_entries_are_stored_compressed(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "c")
    text = "Removed the deprecated `Binary` class. " * 4000  # 160 kB of notes
    cache.cache_set("notes", text)
    assert cache.cache_get("notes") == text
    count, size = cache.usage()
    assert count == 1 and size < 4_000


def test_without_sqlite_entries_last_the_run(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "c")
    monkeypatch.setattr(cache, "sqlite3", None)
    cache.cache_set("k", {"a": 1})
    assert cache.cache_get("k") == {"a": 1}
    assert cache.cache_get("k", ttl=-1) is None
    assert not (tmp_path / "c").exists()
    assert cache.cache_clear() == 1


def test_threads_share_the_cache(tmp_path, monkeypatch):
    import threading

    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "c")
    errors = []

    def work(n):
        try:
            for i in range(100):
                cache.cache_set(f"{n}:{i}", [n, i])
                assert cache.cache_get(f"{n}:{i}") == [n, i]
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and cache.usage() == (800, cache.usage()[1])


def test_the_folder_comes_from_the_environment(tmp_path):
    env = {**os.environ, "PYUPCHECK_CACHE_DIR": str(tmp_path / "here")}
    out = subprocess.run([sys.executable, "-c", "from depshift import cache; print(cache.CACHE_DIR)"],
                         env=env, capture_output=True, text=True, check=True).stdout
    assert out.strip() == str(tmp_path / "here")


class _Failing:
    in_transaction = False

    def __init__(self, err):
        self.err = err

    def execute(self, *a, **k):
        raise self.err

    def close(self):
        pass


def test_a_database_that_fails_during_a_run(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    cache.cache_set("k", 1)
    real = cache._borrow

    def failing(err):
        monkeypatch.setattr(cache, "_borrow", lambda: _Failing(err))

    # busy (another process writing for longer than the timeout): a miss
    failing(sqlite3.OperationalError("database is locked"))
    assert cache.cache_get("k") is None
    cache.cache_set("k", 2)  # dropped, quietly
    assert cache.prune(limit=0) == 0
    assert cache.usage() == (0, 0)
    # damaged: removed and made again, once
    failing(sqlite3.DatabaseError("database disk image is malformed"))
    assert cache.cache_get("k") is None
    monkeypatch.setattr(cache, "_borrow", real)
    cache.cache_set("k", 3)
    assert cache.cache_get("k") == 3
    # damaged again in the same run: kept in memory from then on
    failing(sqlite3.DatabaseError("database disk image is malformed"))
    cache.cache_set("k", 4)
    monkeypatch.setattr(cache, "_borrow", real)
    assert cache.cache_get("k") is None  # the failing write was dropped
    cache.cache_set("k", 5)
    assert cache.cache_get("k") == 5


# ── for the shared index ──────────────────────────────────────────────────────

def test_keys_used_are_recorded(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    keys: set = set()
    cache.record(keys)
    cache.cache_set("a", 1)
    cache.cache_get("b")
    cache.record(None)
    cache.cache_get("c")
    assert keys == {"a", "b"}


def test_entries_export_with_their_time_and_merge_by_it(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(cache, "_now", lambda: clock[0])
    cache.cache_set("old", "kept")
    cache.cache_set("new", "replaced")
    assert cache.export(["new", "old", "missing", "new"]) == [("new", 1000.0, "replaced"), ("old", 1000.0, "kept")]
    clock[0] = 5000.0
    added = cache.merge([("old", 900.0, "older copy"), ("new", 2000.0, {"v": 2}), ("fresh", 1500.0, [1]),
                         ("bad", 1500.0, object())])
    assert added == 2
    assert cache.cache_get("old") == "kept" and cache.cache_get("new") == {"v": 2}
    # judged by when it was fetched, not when it was added
    assert cache.cache_get("fresh", ttl=3000) is None and cache.cache_get("fresh", ttl=4000) == [1]
    assert cache.merge([]) == 0


def test_without_sqlite_entries_merge_into_memory(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "sqlite3", None)
    cache._close()  # (as at exit: the connections open now are closed, and the next use starts afresh)
    cache.cache_set("k", "here")
    assert cache.merge([("k", 1.0, "older"), ("j", 1.0, "new")]) == 1
    assert cache.export(["k", "j"]) == [("j", 1.0, "new"), ("k", cache.export(["k"])[0][1], "here")]


def test_the_builder_trusts_entries_for_part_of_their_life(tmp_path, monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    clock = [0.0]
    monkeypatch.setattr(cache, "_now", lambda: clock[0])
    cache.cache_set("k", "v")
    clock[0] = 60.0
    assert cache.cache_get("k", ttl=100) == "v"
    monkeypatch.setattr(cache, "_ttl_scale", 0.5)
    assert cache.cache_get("k", ttl=100) is None


def test_a_merge_the_database_refuses_says_so(tmp_path, monkeypatch):
    from depshift import cache

    class Busy:
        in_transaction = True
        total_changes = 0

        def execute(self, sql, *a):
            if sql == "ROLLBACK":
                raise sqlite3.OperationalError("no transaction")
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "_borrow", lambda: Busy())
    assert cache.merge([("k", 1.0, "v")]) == -1


def test_a_disabled_cache_merges_nothing(monkeypatch):
    from depshift import cache
    monkeypatch.setattr(cache, "_disabled", True)
    assert cache.merge([("k", 1.0, "v")]) == 0


# ── one connection per lookup ─────────────────────────────────────────────────

def test_a_lookup_in_progress_holds_up_no_other(tmp_path, monkeypatch):
    """Each lookup borrows a connection of its own. With one connection
    behind a lock, a thread waiting to run Python again after its database
    call held up every other thread's lookups (most of a slow check)."""
    import threading

    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    cache.cache_set("k", "v")
    holding, done = threading.Event(), threading.Event()

    def hold():
        with cache._connection():
            holding.set()
            done.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    try:
        assert holding.wait(10)
        assert cache.cache_get("k") == "v"
        cache.cache_set("j", 1)
        assert cache.cache_get("j") == 1
    finally:
        done.set()
        t.join()


def test_connections_are_few_and_reused(tmp_path, monkeypatch):
    import threading

    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(cache, "_MAX_CONNECTIONS", 2)
    errors = []

    def work(n):
        try:
            for i in range(50):
                cache.cache_set(f"{n}:{i}", i)
                assert cache.cache_get(f"{n}:{i}") == i
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors and not any(t.is_alive() for t in threads)  # more threads than connections: they wait
    assert cache._count <= 2 and len(cache._idle) == cache._count
    assert cache.usage()[0] == 400


def test_exit_closes_every_connection(tmp_path, monkeypatch):
    import threading

    from depshift import cache
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    barrier = threading.Barrier(3)

    def work(n):
        with cache._connection():
            barrier.wait(10)  # three connections open at once
        cache.cache_set(f"k{n}", n)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(cache._idle) == 3
    cache._close()
    assert not cache._idle
    assert not (tmp_path / f"{cache.DB_NAME}-wal").exists()  # the last one closed folds the log in
    assert cache.cache_get("k2") == 2  # and a later lookup opens it again
