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
    # busy (another process writing for longer than the timeout): a miss
    monkeypatch.setattr(cache, "_conn", _Failing(sqlite3.OperationalError("database is locked")))
    assert cache.cache_get("k") is None
    cache.cache_set("k", 2)  # dropped, quietly
    assert cache.prune(limit=0) == 0
    assert cache.usage() == (0, 0)
    # damaged: removed and made again, once
    monkeypatch.setattr(cache, "_conn", _Failing(sqlite3.DatabaseError("database disk image is malformed")))
    assert cache.cache_get("k") is None
    cache.cache_set("k", 3)
    assert cache.cache_get("k") == 3
    # damaged again in the same run: kept in memory from then on
    cache._conn.close()  # the database made again, which the double replaces
    monkeypatch.setattr(cache, "_conn", _Failing(sqlite3.DatabaseError("database disk image is malformed")))
    cache.cache_set("k", 4)
    assert cache.cache_get("k") is None  # the failing write was dropped
    cache.cache_set("k", 5)
    assert cache.cache_get("k") == 5
