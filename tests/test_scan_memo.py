"""Scanning a large project fast without finding anything different.

A module that never names the package is skipped unparsed, the project's
objects and imports are worked out once, and a scan's result is reused while
the project's files are unchanged. None of it may change what a scan finds."""

import json
import os
import threading
from pathlib import Path

import pytest

from depshift import scanner
from depshift.scanner import imported_top_modules, project_objects, scan_directory

REPO = Path(__file__).resolve().parent.parent


def found(directory, names, **kw):
    return sorted((os.path.relpath(u.file, directory), u.line, u.attr_chain, u.usage_type,
                   u.call_args, u.kwargs, u.code, u.cell, u.cell_line)
                  for u in scan_directory(str(directory), names, **kw))


def everything_parsed(monkeypatch):
    """Scan without skipping anything: what the scan found before."""
    monkeypatch.setattr(scanner, "_may_use", lambda source, names, *reached: bool(names))
    monkeypatch.setattr(scanner, "_notebook_may_use", lambda text, names: bool(names))
    scanner.clear_memo()


def notebook(path: Path, *cells: str, ensure_ascii=False, indent=1):
    path.write_text(json.dumps({
        "cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
                   "source": c.splitlines(keepends=True)} for c in cells],
        "metadata": {}, "nbformat": 4, "nbformat_minor": 5}, ensure_ascii=ensure_ascii, indent=indent),
        encoding="utf-8")


def tricky_project(root: Path) -> Path:
    """Every way a module can reach a package, including the ones where the
    package's name isn't written as such."""
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "extensions.py").write_text("from flask_sqlalchemy import SQLAlchemy\ndb = SQLAlchemy()\n")
    # never names sqlalchemy or flask_sqlalchemy: reaches it through db
    (root / "app" / "models.py").write_text("from .extensions import db\n\nclass U(db.Model):\n"
                                            "    pw = db.Column(db.Binary(60))\n")
    (root / "plain.py").write_text("import requests as r\nr.get('x', timeout=3)\nimport\tnumpy\nnumpy.float_\n")
    # Python reads identifiers NFKC-normalised: this is `import requests`
    (root / "wide.py").write_text("import ｒｅｑｕｅｓｔｓ\nｒｅｑｕｅｓｔｓ.post('y')\n", encoding="utf-8")
    # the name only exists once Python joins the strings
    (root / "dynamic.py").write_text("import importlib\nm = importlib.import_module('req' 'uests')\n"
                                     "n = __import__('\\x6eumpy')\n")
    (root / "bare.py").write_text("requests = load()\nrequests.Session().get('z')\n")
    (root / "comment_only.py").write_text("# requests is not used here\nx = 'numpy'\n")
    (root / "stub.pyi").write_text("from requests import Session\ndef f() -> Session: ...\n")
    (root / "broken.py").write_text("import requests\ndef (:\n")
    notebook(root / "nb.ipynb", "import\tnumpy as np\n", "np.float_(1)\n")
    # JSON may spell any character as \\uXXXX: here "numpy" itself
    notebook(root / "escaped.ipynb", "import ｎｕｍｐｙ\nｎｕｍｐｙ.int_\n", ensure_ascii=True)
    (root / "escaped_letters.ipynb").write_text(
        '{"cells": [{"cell_type": "code", "metadata": {}, "outputs": [], "execution_count": null,'
        ' "source": ["import \\u006eumpy\\n", "\\u006eumpy.bool8\\n"]}], "metadata": {}, "nbformat": 4,'
        ' "nbformat_minor": 5}')
    return root


PACKAGES = [["requests"], ["numpy"], ["sqlalchemy"], ["flask_sqlalchemy"], ["attr", "attrs"],
            ["google.protobuf"], ["flask"], ["six"]]


@pytest.mark.parametrize("names", PACKAGES, ids=lambda n: "+".join(n))
def test_skipping_finds_exactly_what_parsing_everything_finds(tmp_path, monkeypatch, names):
    project = tricky_project(tmp_path)
    fast = found(project, names)
    everything_parsed(monkeypatch)
    assert found(project, names) == fast


def test_the_tricky_spellings_are_found(tmp_path):
    project = tricky_project(tmp_path)
    requests = {(f, chain) for f, _, chain, *_ in found(project, ["requests"])}
    assert ("wide.py", "requests.post") in requests
    assert ("dynamic.py", "requests") in requests
    assert ("bare.py", "requests.Session.get") in requests
    assert not any(f == "comment_only.py" for f, _ in requests)
    numpy = {(f, chain) for f, _, chain, *_ in found(project, ["numpy"])}
    assert {("plain.py", "numpy.float_"), ("dynamic.py", "numpy"), ("nb.ipynb", "numpy.float_"),
            ("escaped.ipynb", "numpy.int_"), ("escaped_letters.ipynb", "numpy.bool8")} <= numpy
    assert ("app/models.py", "sqlalchemy.Binary") in {(f, c) for f, _, c, *_ in found(project, ["sqlalchemy"])}


@pytest.mark.parametrize("case", sorted(p.name for p in (REPO / "benchmarks" / "cases").iterdir() if p.is_dir()))
def test_skipping_changes_nothing_on_the_benchmark_projects(case, monkeypatch):
    project = REPO / "benchmarks" / "cases" / case
    names = [["numpy"], ["pandas"], ["flask"], ["django"], ["sqlalchemy"], ["requests"], ["yaml"]]
    fast = [found(project, n) for n in names]
    everything_parsed(monkeypatch)
    assert [found(project, n) for n in names] == fast


def test_skipping_changes_nothing_on_pyupchecks_own_code(monkeypatch):
    names = [["rich"], ["click"], ["packaging"], ["textual"], ["ast"], ["os"], ["json"]]
    fast = [found(REPO / "depshift", n) for n in names]
    assert all(fast[:2])  # it uses rich and click
    everything_parsed(monkeypatch)
    assert [found(REPO / "depshift", n) for n in names] == fast


# ── reuse while unchanged ─────────────────────────────────────────────────────

def counting(monkeypatch, name):
    calls = []
    real = getattr(scanner, name)

    def wrapper(*a, **k):
        calls.append(a[0] if a else None)
        return real(*a, **k)
    monkeypatch.setattr(scanner, name, wrapper)
    return calls


def test_a_second_scan_of_unchanged_files_is_reused(tmp_path, monkeypatch):
    project = tricky_project(tmp_path)
    first = found(project, ["requests"])
    parsed = counting(monkeypatch, "scan_file")
    assert found(project, ["requests"]) == first and parsed == []
    # another package, or other options, is another scan
    found(project, ["numpy"])
    assert parsed
    parsed.clear()
    found(project, ["requests"], include_notebooks=False)
    found(project, ["requests"], exclude_dirs={"app"})
    assert parsed


def test_the_project_is_indexed_once_for_every_package(tmp_path, monkeypatch):
    project = tricky_project(tmp_path)
    builds = counting(monkeypatch, "_build_index")
    for names in PACKAGES:
        scan_directory(str(project), names)
    project_objects(str(project))
    imported_top_modules(str(project))
    assert len(builds) == 1


def test_any_change_is_seen(tmp_path):
    project = tricky_project(tmp_path)
    before = found(project, ["requests"])
    (project / "new.py").write_text("import requests\n")  # a file added
    added = found(project, ["requests"])
    assert len(added) == len(before) + 1
    (project / "plain.py").write_text("import requests as r\nr.put('x', timeout=3)\n")  # edited
    assert ("plain.py", 2, "requests.put") in {r[:3] for r in found(project, ["requests"])}
    (project / "new.py").unlink()  # removed
    assert not any(r[0] == "new.py" for r in found(project, ["requests"]))
    (project / "app" / "extensions.py").write_text("db = object()\n")  # db no longer SQLAlchemy's
    assert not any(r[0] == "app/models.py" for r in found(project, ["sqlalchemy"]))


def test_a_change_the_clock_cant_see_is_still_seen(tmp_path, monkeypatch):
    """Two writes within the file system's timestamp granularity, same size:
    the stat doesn't change, but a recently changed file's content is
    checked before its scan is reused."""
    project = tmp_path
    (project / "a.py").write_text("import requests\nrequests.get(1)\n")
    frozen = os.stat(project / "a.py")
    monkeypatch.setattr(scanner, "_stat", lambda p: (frozen.st_mtime_ns, frozen.st_ctime_ns, 33, 1))
    assert [r[2] for r in found(project, ["requests"])] == ["requests", "requests.get"]
    (project / "a.py").write_text("import requests\nrequests.put(1)\n")  # same size, same "stat"
    assert [r[2] for r in found(project, ["requests"])] == ["requests", "requests.put"]


def test_old_files_are_trusted_by_their_stat(tmp_path, monkeypatch):
    """Files not changed in the last few seconds aren't read again to reuse
    a scan: their stat is enough."""
    (tmp_path / "a.py").write_text("import requests\n")
    old = 1_000_000_000
    os.utime(tmp_path / "a.py", ns=(old, old))
    # its ctime is now (utime sets it): count only changes from a minute
    # in the future as recent, so nothing is
    monkeypatch.setattr(scanner, "_RECENT_NS", -60_000_000_000)
    found(tmp_path, ["requests"])
    opened = []
    real_open = open

    def watching_open(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", watching_open)
    found(tmp_path, ["requests"])
    assert not any(p.endswith("a.py") for p in opened)


def test_reused_results_are_copies(tmp_path):
    (tmp_path / "a.py").write_text("import requests\nrequests.get(1, timeout=2)\n")
    for _ in range(3):  # the scan, then twice reused: each caller may change what it got
        got = scan_directory(str(tmp_path), "requests")
        assert got[1].attr_chain == "requests.get" and got[1].kwargs == ["timeout"]
        got[1].attr_chain = "changed"
        got[1].kwargs.append("changed")
    objects = project_objects(str(tmp_path))
    objects["x"] = {}
    assert "x" not in project_objects(str(tmp_path))


def test_memory_is_bounded(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("import requests\n" + "requests.get(1)\n" * 30)
    monkeypatch.setattr(scanner, "_KEEP_USAGES", 40)
    scan_directory(str(tmp_path), "requests")  # 31 usages: kept
    assert len(scanner._scan_memo) == 1
    scan_directory(str(tmp_path), ["requests", "urllib3"])  # 31 more: the first is let go
    assert len(scanner._scan_memo) == 1
    (tmp_path / "b.py").write_text("import requests\n" + "requests.get(1)\n" * 50)
    scan_directory(str(tmp_path), "requests")  # 82: too many to keep at all
    assert sum(len(u) for _, u in scanner._scan_memo.values()) <= 40
    for i in range(scanner._KEEP_PROJECTS + 2):
        (tmp_path / f"p{i}").mkdir()
        imported_top_modules(str(tmp_path / f"p{i}"))
    assert len(scanner._index_memo) == scanner._KEEP_PROJECTS


def test_parallel_scans_agree_and_index_once(tmp_path, monkeypatch):
    """check-all scans from a thread pool."""
    project = tricky_project(tmp_path)
    builds = counting(monkeypatch, "_build_index")
    expected = {"+".join(n): found(project, n) for n in PACKAGES}
    scanner.clear_memo()
    builds.clear()
    results: dict = {}

    def scan(names):
        results["+".join(names)] = found(project, names)
    threads = [threading.Thread(target=scan, args=(n,)) for n in PACKAGES * 3]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == expected and len(builds) == 1


def test_unreadable_and_vanishing_files(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("import requests\n")
    (tmp_path / "b.ipynb").write_bytes(b"\xff\xfe not utf-8")
    assert [r[0] for r in found(tmp_path, ["requests"])] == ["a.py"]
    # a file that vanishes between being listed and being read is skipped,
    # and the result isn't kept: it can't be checked later
    real = scanner._Files.read

    def gone(self, path, errors):
        if path.endswith("a.py"):
            raise FileNotFoundError(path)
        return real(self, path, errors)
    monkeypatch.setattr(scanner._Files, "read", gone)
    scanner.clear_memo()
    assert found(tmp_path, ["requests"]) == []
    assert not scanner._scan_memo


def test_scans_take_turns(tmp_path, monkeypatch):
    """check-all scans from 8 threads; scans running together slow each
    other down (the GIL), so one runs at a time."""
    import time
    (tmp_path / "a.py").write_text("import requests\n")
    running, overlaps = [], []
    real = scanner._scan_directory

    def watched(*a):
        if running:
            overlaps.append(a[1])
        running.append(a[1])
        time.sleep(0.02)
        try:
            return real(*a)
        finally:
            running.pop()
    monkeypatch.setattr(scanner, "_scan_directory", watched)
    threads = [threading.Thread(target=scan_directory, args=(str(tmp_path), f"pkg{i}")) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlaps == []
