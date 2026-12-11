"""Deep mode takes a version's files from the project's environment when
that exact version is installed there: only the wheel's table of contents
is fetched (a ranged request), and each file must match the wheel's size
and CRC-32, so the surface is the one the download would give."""

import io
import zipfile

import httpx
import pytest

from depshift import apisurface as api

URL = "https://files.example.org/pkg-1.0-py3-none-any.whl"
SOURCES = {
    "pkg/__init__.py": "from pkg.mod import f\n__all__ = ['f']\n",
    "pkg/mod.py": "def f(a, b=1):\n    return a\n\nclass C:\n    def m(self, x):\n        pass\n",
    "pkg-1.0.data/purelib/pkg/extra.py": "def g(): pass\n",
}


def _wheel(files=SOURCES, extra=()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
        zf.writestr("pkg/_speed.cpython-312-x86_64-linux-gnu.so", b"\x7fELF")
        zf.writestr("pkg-1.0.dist-info/METADATA", "Name: pkg\nVersion: 1.0\n")
        for name, text in extra:
            zf.writestr(name, text)
    return buf.getvalue()


def _install(project, version="1.0", files=SOURCES, layout="posix"):
    venv = project / ".venv"
    venv.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    site = venv / "lib" / "python3.12" / "site-packages" if layout == "posix" else venv / "Lib" / "site-packages"
    for name, text in files.items():
        rel = api._wheel_rel_path(name)
        (site / rel).parent.mkdir(parents=True, exist_ok=True)
        (site / rel).write_text(text)
    (site / f"pkg-{version}.dist-info").mkdir(parents=True)
    return site


@pytest.fixture
def server(monkeypatch):
    """Serves the wheel, honouring Range like PyPI's file host; records requests."""
    state = {"wheel": _wheel(), "ranges": True, "requests": []}

    def get(url, max_bytes=None, headers=None, **kw):
        data = state["wheel"]
        asked = (headers or {}).get("Range")
        state["requests"].append(asked)
        if asked and state["ranges"]:
            spec = asked.split("=", 1)[1]
            start, _, stop = spec.partition("-")
            first = max(0, len(data) - int(stop)) if not start else int(start)
            last = len(data) - 1 if not start or not stop else int(stop)
            part = data[first:last + 1]
            return httpx.Response(206, content=part, request=httpx.Request("GET", url),
                                  headers={"content-range": f"bytes {first}-{first + len(part) - 1}/{len(data)}"})
        return httpx.Response(200, content=data, request=httpx.Request("GET", url))
    monkeypatch.setattr(api, "http_get", get)
    monkeypatch.setattr(api, "_find_sdist_or_wheel_url", lambda p, v: (URL, "wheel"))
    return state


def _downloaded(state) -> api.APISurface:
    members = api._read_wheel(state["wheel"])
    return api.build_surface("1.0", *api._collect(members))


def _same(a: api.APISurface, b: api.APISurface) -> bool:
    return api.surface_doc(a) == api.surface_doc(b)


@pytest.mark.parametrize("layout", ["posix", "windows"])
def test_an_installed_copy_is_read_instead_of_the_wheel(tmp_path, server, layout):
    _install(tmp_path / "proj", layout=layout)
    api.look_in(str(tmp_path / "proj"))
    surface = api.extract_surface("pkg", "1.0")
    assert server["requests"] == [f"bytes=-{api._TAIL}"]  # the table of contents only
    assert _same(surface, _downloaded(server))
    assert "pkg.mod.f" in surface.functions and "pkg.extra.g" in surface.functions
    assert "pkg._speed" in surface.modules  # extension modules: the wheel's names


def test_a_long_table_of_contents_is_read_in_a_second_range(tmp_path, server, monkeypatch):
    monkeypatch.setattr(api, "_TAIL", 120)
    _install(tmp_path / "proj")
    api.look_in(str(tmp_path / "proj"))
    surface = api.extract_surface("pkg", "1.0")
    assert len(server["requests"]) == 2 and all(r.startswith("bytes=") for r in server["requests"])
    assert _same(surface, _downloaded(server))


@pytest.mark.parametrize("case", ["edited", "missing", "another version", "no ranges", "outside site-packages"])
def test_the_wheel_is_downloaded_when_the_installed_copy_isnt_its_own(tmp_path, server, case):
    site = _install(tmp_path / "proj", version="0.9" if case == "another version" else "1.0")
    if case == "edited":
        (site / "pkg" / "mod.py").write_text("def f(a, b=2, c=3):\n    return a\n")
    elif case == "missing":
        (site / "pkg" / "extra.py").unlink()
    elif case == "no ranges":
        server["ranges"] = False
    elif case == "outside site-packages":
        server["wheel"] = _wheel(extra=[("../evil.py", "x = 1\n")])
        (site.parent / "evil.py").write_text("x = 1\n")
    api.look_in(str(tmp_path / "proj"))
    surface = api.extract_surface("pkg", "1.0")
    assert _same(surface, _downloaded(server))  # the wheel's, never the edited copy
    full = [r for r in server["requests"] if r is None]
    if case == "no ranges":
        assert server["requests"] == [f"bytes=-{api._TAIL}"]  # the whole wheel came back at once
    elif case == "another version":
        assert server["requests"] == [None]  # nothing installed at 1.0: straight to the download
    else:
        assert len(full) == 1


def test_nothing_is_read_from_folders_that_arent_environments(tmp_path, server):
    site = _install(tmp_path / "proj")
    (site.parents[2] / "pyvenv.cfg").unlink()
    api.look_in(str(tmp_path / "proj"))
    api.extract_surface("pkg", "1.0")
    assert server["requests"] == [None]


def test_the_active_environment_is_read_too(tmp_path, server, monkeypatch):
    site = _install(tmp_path / "elsewhere")
    monkeypatch.setenv("VIRTUAL_ENV", str(site.parents[2]))
    monkeypatch.setattr(api, "_site_dirs", None)
    api.extract_surface("pkg", "1.0")
    assert server["requests"] == [f"bytes=-{api._TAIL}"]


def test_zip64_and_split_archives_are_downloaded():
    assert api._table_of_contents(b"PK\x01\x02" + b"\x00" * 10, 1) is None  # cut short
    assert api._content_range_total("bytes 5-9/10") == 10 and api._content_range_total("bytes */10") is None
