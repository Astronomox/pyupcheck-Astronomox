"""A command reads the project once: every dependency it checks is scanned
from one listing of the files and one read of each, with the same results
as scanning each time, and the next command (or watch round) reads afresh."""

import builtins
import os

from click.testing import CliRunner

from depshift import cli, scanner

FILES = {
    "app/__init__.py": "",
    "app/db.py": "import sqlalchemy as sa\nengine = sa.create_engine('sqlite://')\n",
    "app/api.py": "from fastapi import FastAPI\nfrom app.db import engine\napp = FastAPI()\n",
    "app/win.py": "import requests\r\nrequests.get('x')\r\n",  # Windows line endings
    "app/bad.py": "import requests\nx = '\udcff'\n",  # not valid UTF-8 once written with surrogateescape
    "notes.ipynb": '{"cells": [{"cell_type": "code", "source": ["import requests\\n", "requests.post(1)"]}],'
                   ' "metadata": {}, "nbformat": 4, "nbformat_minor": 5}',
}
PACKAGES = [["sqlalchemy"], ["fastapi"], ["requests"], ["numpy"], ["app"]]


def _project(tmp_path):
    for rel, text in FILES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8", "surrogateescape"))
    return str(tmp_path)


def _usages(directory):
    return [sorted(repr(sorted(u.__dict__.items())) for u in scanner.scan_directory(directory, names))
            for names in PACKAGES]


def _counting(monkeypatch):
    calls = {"open": 0, "walk": 0}
    real_open, real_walk = builtins.open, os.walk

    def counted_open(*a, **k):
        calls["open"] += 1
        return real_open(*a, **k)

    def counted_walk(*a, **k):
        calls["walk"] += 1
        return real_walk(*a, **k)
    monkeypatch.setattr(builtins, "open", counted_open)
    monkeypatch.setattr(scanner.os, "walk", counted_walk)
    return calls


def test_one_reading_reads_each_file_once_and_finds_the_same(tmp_path, monkeypatch):
    directory = _project(tmp_path)
    each = _usages(directory)
    assert any(each) and any("\\r" in str(x) for x in each) is False  # Windows newlines read as \n
    scanner.clear_memo()
    calls = _counting(monkeypatch)
    with scanner.one_reading():
        once = _usages(directory)
    assert once == each
    assert calls["walk"] == 1 and calls["open"] == len(FILES)


def test_the_next_command_sees_changes(tmp_path):
    directory = _project(tmp_path)
    with scanner.one_reading():
        assert not scanner.scan_directory(directory, ["numpy"])
    (tmp_path / "app" / "np.py").write_text("import numpy\nnumpy.zeros(3)\n")
    with scanner.one_reading():
        assert scanner.scan_directory(directory, ["numpy"])
    assert scanner._reading == {} and scanner._readers == [0]


def test_nested_readings_share_the_outermost(tmp_path, monkeypatch):
    directory = _project(tmp_path)
    calls = _counting(monkeypatch)
    with scanner.one_reading():
        scanner.scan_directory(directory, ["fastapi"])
        with scanner.one_reading():
            scanner.scan_directory(directory, ["sqlalchemy"])
        assert scanner._reading  # still open: the outer command goes on
        scanner.scan_directory(directory, ["requests"])
    assert calls["walk"] == 1 and scanner._reading == {}


def test_what_is_kept_in_memory_is_bounded(tmp_path, monkeypatch):
    directory = _project(tmp_path)
    monkeypatch.setattr(scanner, "_KEEP_TEXT", 10)
    each = _usages(directory)
    scanner.clear_memo()
    with scanner.one_reading():
        assert _usages(directory) == each  # files past the bound are read again, as before


def _fake_check(dep, locks, directory, cfg, token=None, deep=False, since=None):
    usages = scanner.scan_directory(directory, [dep.name])
    return {"package": dep.name, "current_version": dep.pinned_version, "target_version": "9.0", "risks": [],
            "breaking_count": 0, "deprecated_count": 0, "safe_count": len(usages), "warnings": []}


def test_check_all_lists_the_project_once(tmp_path, monkeypatch):
    directory = _project(tmp_path)
    (tmp_path / "requirements.txt").write_text("fastapi==0.1\nsqlalchemy==2.0\nrequests==2.0\nnumpy==1.0\n")
    monkeypatch.setattr(cli, "check_dependency", _fake_check)
    walks = []
    real = scanner._source_files
    monkeypatch.setattr(scanner, "_source_files", lambda *a, **k: walks.append(a) or real(*a, **k))
    r = CliRunner().invoke(cli.main, ["check-all", "-d", directory, "-f", "json"])
    assert r.exit_code == 0, r.output
    assert len(walks) == 1  # four dependencies, one listing
    assert scanner._reading == {}  # nothing held after the command
