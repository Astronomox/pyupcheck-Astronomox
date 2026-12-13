"""The shared index: files of release-notes cache entries that a check adds
to its own cache, verified, limited to the package's own project and
repository, and judged by the same freshness rules as entries it fetched."""

import gzip
import hashlib
import json
import os
import re
import sys
import time
from types import SimpleNamespace

import pytest

from depshift import apisurface, cache
from depshift import changelog as cl
from depshift import http as _http
from depshift import shared_index as si

BASE = si.INDEX_URL


class Resp:
    def __init__(self, status=200, content=b""):
        self.status_code = status
        self.content = content


@pytest.fixture
def index(monkeypatch):
    """The index on, served from a table of URLs; records each request."""
    monkeypatch.setattr(si, "_off", False)
    monkeypatch.delenv("PYUPCHECK_INDEX", raising=False)
    served: dict[str, Resp] = {}
    calls: list[str] = []

    def get(url, **kw):
        calls.append(url)
        return served.get(url, Resp(404))
    monkeypatch.setattr(_http, "http_get", get)
    return served, calls


def packed(doc) -> bytes:
    return gzip.compress(json.dumps(doc).encode())


def publish(served, package, entries, base=BASE, built=1):
    data = packed({"schema": 1, "package": package, "entries": entries})
    digest = hashlib.sha256(data).hexdigest()
    file = f"{package}.{digest[:16]}.json.gz"
    served[base + file] = Resp(200, data)
    manifest = {"schema": 1, "packages": {package: [file, len(data), digest, built]}}
    served[base + si.MANIFEST] = Resp(200, packed(manifest))
    return file


def test_entries_are_added_with_the_time_they_were_fetched(index):
    served, _ = index
    then = time.time() - 3600
    publish(served, "flask", [["gh-changelog4:pallets/flask", then, "notes"],
                              ["linked-changelog2:flask", then, ""],
                              ["pypi2:flask:3.1.0", then, {"info": {}}]])
    assert si.seed("flask", ("pallets", "flask")) == 3
    assert cache.cache_get("gh-changelog4:pallets/flask") == "notes"
    # judged like any entry: older than the release it must describe, it is stale
    assert cache.cache_get("gh-changelog4:pallets/flask", since=then + 1) is None
    assert cache.cache_get("gh-changelog4:pallets/flask", ttl=1800) is None
    assert si.added() == (1, 3)


def test_only_the_packages_own_entries_are_taken(index):
    served, _ = index
    now = time.time()
    publish(served, "flask", [
        ["gh-raw:pallets/flask/CHANGES.rst", now, "notes"],
        ["gh-raw:pallets/flask-other/CHANGES.rst", now, "not its repository"],
        ["gh-releases:psf/requests", now, []],
        ["pypi2:flask", now, {"info": {"version": "0"}}],  # what PyPI lists is always asked
        ["pypi2:requests:2.0.0", now, {"info": {}}],
        ["linked-changelog2:requests", now, "x"],
        ["pypi-feed:flask", now, []],
        ["index-file:other.0000000000000000.json.gz", now, True],
        ["gh-releases:pallets/flask", now, "a list, not text"],
        ["gh-files:pallets/flask", now, [1, 2]],
        ["gh-changelog4:pallets/flask", now + 86400, "from the future"],
        ["gh-changelog-at:pallets/flask", "yesterday", "CHANGES.rst"],
        ["docs-layout7:pallets/flask"],
    ])
    assert si.seed("flask", ("pallets", "flask")) == 1
    assert cache.cache_get("gh-raw:pallets/flask/CHANGES.rst") == "notes"
    for key in ("gh-raw:pallets/flask-other/CHANGES.rst", "gh-releases:psf/requests", "pypi2:flask",
                "pypi2:requests:2.0.0", "linked-changelog2:requests", "pypi-feed:flask",
                "gh-releases:pallets/flask", "gh-files:pallets/flask", "gh-changelog4:pallets/flask"):
        assert cache.cache_get(key) is None, key


def test_without_a_known_repository_only_project_entries_are_taken(index):
    served, _ = index
    now = time.time()
    publish(served, "x", [["gh-raw:o/r/CHANGES.rst", now, "notes"], ["linked-changelog2:x", now, "y"]])
    assert si.seed("x", None) == 1


def test_a_newer_entry_in_the_cache_is_kept(index):
    served, _ = index
    cache.cache_set("gh-changelog4:o/r", "fetched just now")
    publish(served, "x", [["gh-changelog4:o/r", time.time() - 600, "older copy"]])
    assert si.seed("x", ("o", "r")) == 0
    assert cache.cache_get("gh-changelog4:o/r") == "fetched just now"


def test_a_file_that_does_not_match_the_manifest_is_not_used(index):
    served, _ = index
    file = publish(served, "x", [["gh-changelog4:o/r", time.time(), "notes"]])
    served[BASE + file] = Resp(200, packed({"schema": 1, "entries": [["gh-changelog4:o/r", time.time(), "evil"]]}))
    assert si.seed("x", ("o", "r")) == 0
    assert cache.cache_get("gh-changelog4:o/r") is None


@pytest.mark.parametrize("item", [
    ["../../evil.0123456789abcdef.json.gz", 10, "a" * 64],
    ["x.0123456789abcdef.json.gz", 10, "not a digest"],
    ["x.0123456789abcdef.json.gz", 0, "a" * 64],
    ["x.0123456789abcdef.json.gz", True, "a" * 64],
    ["x.0123456789abcdef.json.gz", 10],
    "x.0123456789abcdef.json.gz",
])
def test_a_manifest_entry_that_is_not_a_plain_file_is_ignored(index, item):
    served, calls = index
    served[BASE + si.MANIFEST] = Resp(200, packed({"schema": 1, "packages": {"x": item}}))
    assert si.seed("x", ("o", "r")) == 0
    assert calls == [BASE + si.MANIFEST]


def test_each_file_is_downloaded_once(index, monkeypatch):
    served, calls = index
    file = publish(served, "x", [["gh-changelog4:o/r", time.time(), "notes"]])
    assert si.seed("x", ("o", "r")) == 1
    assert si.seed("x", ("o", "r")) == 0  # this run
    monkeypatch.setattr(si, "_taken", set())
    monkeypatch.setattr(si, "_manifest", None)
    assert si.seed("x", ("o", "r")) == 0  # the next run: the cache says it was added
    assert calls.count(BASE + file) == 1
    assert calls.count(BASE + si.MANIFEST) == 1  # kept for six hours


def test_a_file_the_cache_could_not_take_is_downloaded_again(index, monkeypatch):
    served, calls = index
    file = publish(served, "x", [["gh-changelog4:o/r", time.time(), "notes"]])
    real, busy = cache.merge, iter([-1])  # the first time, the database is busy
    monkeypatch.setattr(cache, "merge", lambda entries: next(busy, None) or real(entries))
    assert si.seed("x", ("o", "r")) == 0
    monkeypatch.setattr(si, "_taken", set())  # the next run
    monkeypatch.setattr(si, "_manifest", None)
    assert si.seed("x", ("o", "r")) == 1
    assert calls.count(BASE + file) == 2


def test_no_manifest_means_no_index_and_one_request(index):
    _, calls = index
    assert si.seed("x", ("o", "r")) == 0
    assert si.seed("y", ("o", "s")) == 0
    assert calls == [BASE + si.MANIFEST]


def test_a_failing_download_is_not_fatal(index, monkeypatch):
    def boom(url, **kw):
        raise OSError("offline")
    monkeypatch.setattr(_http, "http_get", boom)
    assert si.seed("x", ("o", "r")) == 0


def test_a_manifest_from_another_schema_is_ignored(index):
    served, calls = index
    served[BASE + si.MANIFEST] = Resp(200, packed({"schema": 2, "packages": {}}))
    assert si.seed("x", ("o", "r")) == 0
    assert cache.cache_get(f"index-manifest:{BASE}") is None


def test_a_file_that_expands_too_far_is_refused(index, monkeypatch):
    monkeypatch.setattr(si, "_MAX_EXPANDED", 1000)
    served, _ = index
    publish(served, "x", [["gh-changelog4:o/r", time.time(), "n" * 5000]])
    assert si.seed("x", ("o", "r")) == 0
    with pytest.raises(ValueError):
        si._expand(gzip.compress(b"x" * 2000))
    with pytest.raises(ValueError):
        si._expand(gzip.compress(b"x" * 100)[:-8])  # cut short


@pytest.mark.parametrize("setting", ["off", "0", "false", "No"])
def test_it_can_be_turned_off(index, monkeypatch, setting):
    _, calls = index
    monkeypatch.setenv("PYUPCHECK_INDEX", setting)
    assert si.seed("x", ("o", "r")) == 0
    assert calls == []


def test_it_can_be_another_index(index, monkeypatch):
    served, _ = index
    mine = "https://example.org/my-index"
    monkeypatch.setenv("PYUPCHECK_INDEX", mine)
    publish(served, "x", [["gh-changelog4:o/r", time.time(), "ours"]], base=mine + "/")
    assert si.seed("x", ("o", "r")) == 1


def test_no_cache_means_no_index(index):
    _, calls = index
    cache.disable_cache()
    assert si.seed("x", ("o", "r")) == 0
    assert calls == []


def test_a_check_reads_the_notes_from_the_index(index, monkeypatch):
    """With the notes in the index, a check asks the network only for what
    PyPI lists, and finds what a live check finds."""
    served, _ = index
    now = time.time()
    notes = "Changes\n=======\n\n2.0.0\n-----\n\n- Removed ``old_api``.\n\n1.0.0\n-----\n\n- First.\n"
    publish(served, "x", [["gh-releases:o/r", now, []], ["gh-changelog4:o/r", now, notes],
                          ["gh-files:o/r", now, ["CHANGES.rst"]], ["docs-layout7:o/r", now, ""],
                          ["gh-raw:o/r/MIGRATION.md", now, ""], ["gh-raw:o/r/docs/migration.md", now, ""],
                          ["gh-raw:o/r/docs/migration.rst", now, ""],
                          ["gh-raw:o/r/docs/migration_guide.md", now, ""],
                          ["gh-raw:o/r/docs/upgrading.md", now, ""],
                          ["pypi2:x:2.0.0", now, {"info": {"description": ""}}]])
    info = {"info": {"name": "x", "version": "2.0.0", "project_urls": {"Source": "https://github.com/o/r"}},
            "releases": {"1.0.0": [{"upload_time": "2020-01-01T00:00:00", "yanked": False}],
                         "2.0.0": [{"upload_time": "2021-01-01T00:00:00", "yanked": False}]}}
    cache.cache_set("pypi2:x", info)
    asked: list[str] = []

    def live(url, **kw):
        asked.append(url)
        raise OSError("not in the index")
    monkeypatch.setattr(cl, "http_get", live)
    report = cl.collect_changes("x", "1.0.0", "2.0.0")
    assert asked == []
    assert [(e.kind, e.api, e.version) for e in report.entries] == [("removed", "old_api", "2.0.0")]
    assert "changelog file" in report.sources_ok and not report.sources_failed


def test_cache_key_kinds_and_the_index_agree():
    """Every kind of key the release-notes lookups write is either one the
    index carries or one it leaves out on purpose: a renamed key ("docs-layout8")
    must be added to the index too."""
    with open(cl.__file__, encoding="utf-8") as f:
        src = f.read()
    kinds = set(re.findall(r'\w*key = f"([a-z][a-z0-9-]*):', src))
    carried = set(si._REPO_KEYS) | set(si._PROJECT_KEYS)
    # PyPI's latest releases: always asked; parsed notes and read releases:
    # the reader's parser's and code's
    assert kinds - carried == {"pypi-feed", "parsed", "releases"}
    assert carried <= kinds


# ── building it ───────────────────────────────────────────────────────────────

def info_with(*versions, yanked=()):
    return {"releases": {v: [{"upload_time": "", "yanked": v in yanked}] for v in versions}}


def test_the_index_reads_upgrades_from_recent_series_to_the_latest():
    info = info_with("1.0.0", "1.0.1", "1.1.0", "1.1.2", "2.0.0", "2.0.1", "2.0.2rc1")
    assert si.ranges(info) == [("1.0.1", "2.0.1"), ("1.1.2", "2.0.1"), ("2.0.0", "2.0.1")]
    many = info_with(*[f"1.{m}.0" for m in range(20)])
    assert [s for s, _ in si.ranges(many)] == [f"1.{m}.0" for m in range(13, 19)]
    assert si.ranges(info_with("1.0.0", "1.1.0", yanked={"1.1.0"})) == []
    assert si.ranges({"releases": {"1.0.0": [], "bad version": [{}], "2.0.0": [{"yanked": False}]}}) == []


def fake_surface(name, version):
    s = apisurface.APISurface(version=version)
    s.modules = {name}
    s.functions = {f"{name}.f": apisurface.FuncSig(name="f", params=["a"], required=["a"])}
    s.deprecated = {f"{name}.old": f"deprecated in {version}"}
    return s


@pytest.fixture
def extracted(monkeypatch):
    """Surfaces extracted, faked: each (package, version) asked for."""
    asked: list[tuple[str, str]] = []

    def extract(name, version, _follow=True):
        asked.append((name, version))
        return fake_surface(name, version)
    monkeypatch.setattr(apisurface, "extract_surface", extract)
    return asked


@pytest.fixture
def builder(monkeypatch, tmp_path, extracted):
    """build() with PyPI, the checks and surface extraction faked: each
    check writes the entries a real one would."""
    monkeypatch.setattr(cache, "_ttl_scale", 1.0)
    infos = {"x": info_with("1.0.0", "2.0.0") | {"info": {"project_urls": {"Source": "https://github.com/o/r"}}}}
    checks: list[tuple] = []

    def pypi(name, fresh=False):
        if name not in infos:
            raise OSError("not on PyPI")
        return infos[name]

    def check(name, current, target, lookback=False):
        checks.append((name, current, target, lookback))
        if cache.cache_get("gh-changelog4:o/r") is None:  # fetched while not fresh
            cache.cache_set("gh-changelog4:o/r", "notes")
        cache.cache_set("pypi-feed:x", ["2.0.0"])
        cache.cache_set("gh-raw:elsewhere/r/CHANGES.rst", "not its own")
    monkeypatch.setattr(cl, "get_pypi_info", pypi)
    monkeypatch.setattr(cl, "collect_changes", check)
    yield tmp_path / "out", checks
    assert si._off  # the checks read the network, not the index


def test_build_writes_one_verified_file_per_package(builder, index):
    out, checks = builder
    manifest = si.build(["x", "X", "missing", "# not a package"[:0]], str(out), previous=None, log=lambda m: None)
    assert checks == [("x", "1.0.0", "2.0.0", True)]
    assert list(manifest["packages"]) == ["x"]
    file, size, digest, _built = manifest["packages"]["x"]
    data = (out / "files" / file).read_bytes()
    assert len(data) == size and hashlib.sha256(data).hexdigest() == digest
    doc = json.loads(gzip.decompress(data))
    assert [k for k, _w, _v in doc["entries"]] == ["gh-changelog4:o/r"]
    assert json.loads(gzip.decompress((out / si.MANIFEST).read_bytes()))["credit"] == "Oriola Abdullahi Adeola"
    surfaces = manifest["surfaces"]["packages"]["x"][0]
    listed, size, digest, _built = manifest["projects"]["x"]
    data = (out / "files" / listed).read_bytes()
    assert len(data) == size and hashlib.sha256(data).hexdigest() == digest
    doc = json.loads(gzip.decompress(data))
    assert doc["package"] == "x" and doc["info"]["releases"] == info_with("1.0.0", "2.0.0")["releases"]
    assert abs(doc["fetched"] - time.time()) < 60
    assert list(manifest["projects"]) == ["x"]
    assert (out / "keep.txt").read_text().split() == sorted([si.MANIFEST, file, surfaces, listed])
    # the same entries make the same file: nothing to upload again
    again = si.build(["x"], str(out / "again"), previous=None, log=lambda m: None)
    assert again["packages"]["x"][0] == file


def test_build_starts_from_the_previous_index_and_keeps_what_it_cannot_read(builder, index, monkeypatch):
    out, checks = builder
    served, _ = index
    old = publish(served, "gone", [["linked-changelog2:gone", time.time(), "x"]])
    previous = json.loads(gzip.decompress(served[BASE + si.MANIFEST].content))
    previous["packages"]["x"] = ["x.0123456789abcdef.json.gz", 10, "a" * 64, 5]
    served[BASE + si.MANIFEST] = Resp(200, packed(previous))
    manifest = si.build(["x", "gone"], str(out), log=lambda m: None)
    # "gone" can't be read today: its file stays published and listed
    assert manifest["packages"]["gone"][0] == old
    keep = (out / "keep.txt").read_text().split()
    assert old in keep and "x.0123456789abcdef.json.gz" in keep  # last build's, for older manifests
    assert manifest["packages"]["x"][0] != "x.0123456789abcdef.json.gz"
    assert os.path.exists(out / "files" / manifest["packages"]["x"][0])


def test_a_package_that_cant_be_read_keeps_its_last_release_list(builder, index):
    out, _checks = builder
    served, _ = index
    publish(served, "gone", [["linked-changelog2:gone", time.time(), "x"]])
    previous = json.loads(gzip.decompress(served[BASE + si.MANIFEST].content))
    previous["projects"] = {"gone": ["gone.0123456789abcdef.project.json.gz", 10, "a" * 64, 5],
                            "bad": ["../x.project.json.gz", 10, "a" * 64, 5]}
    served[BASE + si.MANIFEST] = Resp(200, packed(previous))
    manifest = si.build(["x", "gone", "bad"], str(out), log=lambda m: None)
    assert manifest["projects"]["gone"][0] == "gone.0123456789abcdef.project.json.gz"
    assert "bad" not in manifest["projects"]
    keep = (out / "keep.txt").read_text().split()
    assert "gone.0123456789abcdef.project.json.gz" in keep and manifest["projects"]["x"][0] in keep


def test_a_link_that_refuses_the_builder_is_not_published_as_no_changelog(builder, monkeypatch):
    """Sites refuse machines in datacenters that they let people through
    to: a 403 the builder gets isn't recorded as "no changelog". A check
    still remembers its own refusals, and the builder a 404."""
    out, _checks = builder
    info = {"info": {"project_urls": {"Changelog": "https://example.org/CHANGES.md"}}}
    answer = [403]
    monkeypatch.setattr(cl, "http_get", lambda url, **kw: SimpleNamespace(
        status_code=answer[0], headers={"content-type": "text/html"}, text=""))
    assert cl.fetch_linked_changelog("a", info) is None
    assert cache.cache_get("linked-changelog2:a") == ""  # a check's own refusal
    si.build(["x"], str(out), previous=None, log=lambda m: None)
    assert cl.fetch_linked_changelog("b", info) is None
    assert cache.cache_get("linked-changelog2:b") is None  # the builder's: asked again
    answer[0] = 404
    assert cl.fetch_linked_changelog("b", info) is None
    assert cache.cache_get("linked-changelog2:b") == ""


def test_build_stops_reading_at_its_deadline(builder, index):
    out, checks = builder
    manifest = si.build(["x"], str(out), previous=None, minutes=0, log=lambda m: None)
    assert checks == [] and manifest["packages"] == {}


def test_build_stops_extracting_at_its_deadline(builder, index, extracted):
    out, _ = builder
    manifest = si.build(["x"], str(out), previous=None, surface_minutes=0, log=lambda m: None)
    assert extracted == [] and manifest["surfaces"]["packages"] == {}


def test_build_command(builder, index, tmp_path):
    out, _ = builder
    names = tmp_path / "packages.txt"
    names.write_text("# popular packages\nx  # the only one\n\n")
    assert si.main(["build", str(names), str(out), "--previous", ""]) == 0
    assert (out / si.MANIFEST).exists()


def test_the_summary_says_what_came_from_the_index(monkeypatch, capsys):
    from depshift import output
    monkeypatch.setattr(si, "_added", [2, 40])
    output.print_summary([{"package": "x", "breaking_count": 0, "deprecated_count": 0}])
    assert "release notes of 2 packages downloaded from the shared index" in capsys.readouterr().out


# ── API surfaces ──────────────────────────────────────────────────────────────

def surface_text(name, version):
    return json.dumps(apisurface.surface_doc(fake_surface(name, version)), separators=(",", ":"), sort_keys=True)


def publish_surfaces(served, package, versions, base=BASE, fmt=apisurface.SURFACE_FORMAT, digest=None):
    texts = {v: surface_text(package, v) for v in versions}
    data = si._pack_xz({"schema": 1, "package": package, "format": fmt, "surfaces": texts})
    real = hashlib.sha256(data).hexdigest()
    file = f"{package}.{real[:16]}.surfaces.json.xz"
    served[base + file] = Resp(200, data)
    have = served.get(base + si.MANIFEST)
    manifest = json.loads(gzip.decompress(have.content)) if have else {"schema": 1, "packages": {}}
    manifest["surfaces"] = {"format": fmt, "packages": {package: [file, len(data), digest or real, 1]}}
    served[base + si.MANIFEST] = Resp(200, packed(manifest))
    return file


def read_surfaces(path) -> dict:
    import lzma
    return json.loads(lzma.decompress(path.read_bytes()))


def test_the_index_carries_surfaces_of_both_ends_of_the_upgrades_it_reads():
    info = info_with("1.0.0", "1.0.1", "1.1.0", "1.1.2", "2.0.0", "2.0.1", "2.0.2rc1")
    assert si.surface_versions(info) == ["2.0.1", "2.0.0", "1.1.2", "1.0.1"]
    assert si.surface_versions(info_with("1.0.0")) == []


def test_build_publishes_the_api_surfaces_of_the_versions_it_reads(builder, index, extracted):
    out, _ = builder
    manifest = si.build(["x"], str(out), previous=None, log=lambda m: None)
    assert manifest["surfaces"]["format"] == apisurface.SURFACE_FORMAT
    file, size, digest, _built = manifest["surfaces"]["packages"]["x"]
    data = (out / "files" / file).read_bytes()
    assert len(data) == size and hashlib.sha256(data).hexdigest() == digest
    doc = read_surfaces(out / "files" / file)
    assert doc["package"] == "x" and list(doc["surfaces"]) == ["1.0.0", "2.0.0"]
    assert doc["surfaces"]["2.0.0"] == surface_text("x", "2.0.0")
    assert sorted(extracted) == [("x", "1.0.0"), ("x", "2.0.0")]
    # the same surfaces make the same file: nothing to upload again
    again = si.build(["x"], str(out / "again"), previous=None, log=lambda m: None)
    assert again["surfaces"]["packages"]["x"][0] == file


def test_build_carries_surfaces_over_and_extracts_only_new_versions(builder, index, extracted):
    out, _ = builder
    served, _ = index
    publish(served, "x", [])
    old = publish_surfaces(served, "x", ["0.9.0", "1.0.0"])
    manifest = si.build(["x"], str(out), log=lambda m: None)
    assert extracted == [("x", "2.0.0")]  # 1.0.0's code hasn't changed since the last build
    file = manifest["surfaces"]["packages"]["x"][0]
    assert list(read_surfaces(out / "files" / file)["surfaces"]) == ["1.0.0", "2.0.0"]  # 0.9.0 isn't read now
    assert old in (out / "keep.txt").read_text().split()  # the last build's, for older manifests


def test_build_extracts_again_in_a_new_format(builder, index, extracted):
    out, _ = builder
    served, _ = index
    publish(served, "x", [])
    stale = publish_surfaces(served, "x", ["1.0.0"], fmt="surface11")
    si.build(["x"], str(out), log=lambda m: None)
    assert sorted(extracted) == [("x", "1.0.0"), ("x", "2.0.0")]
    assert stale in (out / "keep.txt").read_text().split()  # still asked for by checks that read it


def test_build_keeps_the_newest_surfaces_a_check_can_read_back(builder, index, monkeypatch):
    out, _ = builder
    monkeypatch.setattr(si, "_SURFACES_BUDGET", len(json.dumps(surface_text("x", "2.0.0"))) + 10)
    manifest = si.build(["x"], str(out), previous=None, log=lambda m: None)
    file = manifest["surfaces"]["packages"]["x"][0]
    assert list(read_surfaces(out / "files" / file)["surfaces"]) == ["2.0.0"]


@pytest.fixture
def no_downloads(monkeypatch):
    """A check that would download a package fails the test."""
    def find(package, version):
        raise AssertionError(f"downloaded {package} {version}")
    monkeypatch.setattr(apisurface, "_find_sdist_or_wheel_url", find)


def test_a_check_takes_surfaces_from_the_index_instead_of_downloading(index, no_downloads):
    served, calls = index
    file = publish_surfaces(served, "x", ["1.0.0", "2.0.0"])
    old, new = apisurface.extract_surface("x", "1.0.0"), apisurface.extract_surface("x", "2.0.0")
    assert old.deprecated == {"x.old": "deprecated in 1.0.0"} and new.functions["x.f"].required == ["a"]
    assert calls.count(BASE + file) == 1 and si.surfaces_added() == 2  # one download for both
    assert cache.cache_get(f"{apisurface.SURFACE_FORMAT}:x:2.0.0")  # kept, as if extracted here


@pytest.mark.parametrize("change", ["digest", "format", "shape", "off", "no lzma"])
def test_a_surface_the_index_cannot_vouch_for_is_extracted_instead(index, monkeypatch, change):
    served, calls = index
    file = publish_surfaces(served, "x", ["2.0.0"], digest="0" * 64 if change == "digest" else None,
                            fmt="surface11" if change == "format" else apisurface.SURFACE_FORMAT)
    if change == "shape":
        monkeypatch.setattr(si, "_surfaces_in", lambda data, fmt: {"2.0.0": '{"modules": "x"}'})
    if change == "off":
        monkeypatch.setenv("PYUPCHECK_INDEX", "off")
    if change == "no lzma":
        monkeypatch.setitem(sys.modules, "lzma", None)  # import lzma raises ImportError
    asked = []
    monkeypatch.setattr(apisurface, "_find_sdist_or_wheel_url", lambda p, v: asked.append((p, v)))
    assert apisurface.extract_surface("x", "2.0.0") is None and asked == [("x", "2.0.0")]
    if change == "no lzma":
        assert BASE + file not in calls  # not downloaded for nothing


def test_a_surface_doc_must_have_exactly_the_shape_surface_doc_makes():
    doc = apisurface.surface_doc(fake_surface("x", "1.0"))
    assert apisurface.valid_surface_doc(doc)
    for broken in ({**doc, "modules": "x"}, {**doc, "functions": {"x.f": {**doc["functions"]["x.f"], "params": [1]}}},
                   {**doc, "functions": {"x.f": {**doc["functions"]["x.f"], "extra": 1}}},
                   {**doc, "deprecated_params": {"x.f": {"a": None}}}, {k: v for k, v in doc.items() if k != "bases"}):
        assert not apisurface.valid_surface_doc(broken)


def test_the_summary_says_how_many_surfaces_came_from_the_index(monkeypatch, capsys):
    from depshift import output
    monkeypatch.setattr(si, "_added", [2, 40])
    monkeypatch.setattr(si, "_surfaces_taken", [3])
    output.print_summary([{"package": "x", "breaking_count": 0, "deprecated_count": 0}])
    assert "release notes of 2 packages and 3 API surfaces downloaded from the shared index" in capsys.readouterr().out


# ── release lists ─────────────────────────────────────────────────────────────

def publish_project(served, package, info, fetched, base=BASE, digest=None):
    data = packed({"schema": 1, "package": package, "fetched": fetched, "info": info})
    real = hashlib.sha256(data).hexdigest()
    file = f"{package}.{real[:16]}.project.json.gz"
    served[base + file] = Resp(200, data)
    have = served.get(base + si.MANIFEST)
    manifest = json.loads(gzip.decompress(have.content)) if have else {"schema": 1, "packages": {}}
    manifest.setdefault("projects", {})[package] = [file, len(data), digest or real, 1]
    served[base + si.MANIFEST] = Resp(200, packed(manifest))
    return file


def _listing(*versions, latest=None, yanked=()):
    return {"info": {"name": "x", "version": latest or versions[-1],
                     "project_urls": {"Source": "https://github.com/o/r"}},
            "releases": {v: [{"upload_time": f"2026-0{i % 9 + 1}-01T00:00:00", "yanked": v in yanked}]
                         for i, v in enumerate(versions)}}


@pytest.fixture
def pypi(monkeypatch):
    """PyPI faked for get_pypi_info: the full document (counted), the
    releases feed, and each release's own document."""
    full: list[str] = []
    feed: dict[str, list | None] = {}
    one: dict[tuple, list] = {}

    def fetch(package):
        full.append(package)
        return {"info": {"name": package, "version": "9.0"}, "releases": {"9.0": [
            {"upload_time": "2026-01-01T00:00:00", "yanked": False}]}}
    monkeypatch.setattr(cl, "fetch_project_json", fetch)
    monkeypatch.setattr(cl, "recent_versions", lambda package: feed.get(package))

    def version_info(package, version, ttl=None):
        if (package, version) not in one:
            raise OSError("not found")
        return {"info": {}, "urls": one[(package, version)]}
    monkeypatch.setattr(cl, "get_pypi_version_info", version_info)
    return full, feed, one


def test_a_current_release_list_from_the_index_saves_pypis_document(index, pypi):
    served, calls = index
    full, feed, _one = pypi
    then = time.time() - 3600
    publish_project(served, "x", _listing("1.0.0", "2.0.0"), then)
    feed["x"] = ["2.0.0", "1.0.0"]
    info = cl.get_pypi_info("x")
    assert full == [] and info == _listing("1.0.0", "2.0.0")
    # kept as fetched when the index fetched it: no longer than a check's own copy
    assert cache.cache_get("pypi2:x", 3600 + 60) == info and cache.cache_get("pypi2:x", 3600 - 60) is None
    assert cl.get_pypi_info("x") == info and len(calls) == 2  # the manifest and the file, once


def test_releases_since_the_index_read_the_list_are_added(index, pypi):
    served, _calls = index
    full, feed, one = pypi
    publish_project(served, "x", _listing("1.0.0", "2.0.0"), time.time() - 3600)
    feed["x"] = ["3.0.0rc1", "2.1.0", "2.0.1", "2.0.0", "1.0.0"]
    one[("x", "2.0.1")] = [{"upload_time": "2026-11-02T10:00:00", "yanked": False},
                           {"upload_time": "2026-11-01T10:00:00", "yanked": False}]
    one[("x", "2.1.0")] = [{"upload_time": "2026-12-01T10:00:00", "yanked": True}]
    one[("x", "3.0.0rc1")] = [{"upload_time": "2026-12-05T10:00:00", "yanked": False}]
    info = cl.get_pypi_info("x")
    assert full == []
    assert info["releases"]["2.0.1"] == [{"upload_time": "2026-11-01T10:00:00", "yanked": False}]
    assert info["releases"]["2.1.0"] == [{"upload_time": "2026-12-01T10:00:00", "yanked": True}]
    assert "3.0.0rc1" in info["releases"]
    assert info["info"]["version"] == "2.0.1"  # not the yanked one, nor the pre-release
    assert cl.release_time(info, "2.0.1") is not None


@pytest.mark.parametrize("case", ["far behind", "feed unreadable", "a release unreadable", "too old",
                                  "tampered", "malformed", "another package's", "index off"])
def test_pypis_document_is_read_when_the_index_cant_be_trusted_to_be_current(case, index, pypi, monkeypatch):
    served, _calls = index
    full, feed, one = pypi
    listing = _listing("1.0.0", "2.0.0")
    fetched = time.time() - 3600
    feed["x"] = ["2.0.0", "1.0.0"]
    if case == "far behind":
        feed["x"] = [f"2.0.{i}" for i in range(1, 7)] + feed["x"]
        one.update({("x", f"2.0.{i}"): [{"upload_time": "2026-12-01T00:00:00", "yanked": False}]
                    for i in range(1, 7)})
    elif case == "feed unreadable":
        feed["x"] = None
    elif case == "a release unreadable":
        feed["x"] = ["2.0.1", *feed["x"]]
    elif case == "too old":
        fetched = time.time() - cache.DEFAULT_TTL - 60
    elif case == "malformed":
        listing["releases"]["1.0.0"] = [{"upload_time": 5, "yanked": False}]
    elif case == "index off":
        monkeypatch.setenv("PYUPCHECK_INDEX", "off")
    if case == "another package's":
        data = packed({"schema": 1, "package": "y", "fetched": fetched, "info": listing})
        digest = hashlib.sha256(data).hexdigest()
        served[BASE + "x.0123456789abcdef.project.json.gz"] = Resp(200, data)
        served[BASE + si.MANIFEST] = Resp(200, packed({"schema": 1, "packages": {}, "projects": {
            "x": ["x.0123456789abcdef.project.json.gz", len(data), digest, 1]}}))
    else:
        publish_project(served, "x", listing, fetched, digest="b" * 64 if case == "tampered" else None)
    assert cl.get_pypi_info("x")["info"]["version"] == "9.0" and full == ["x"]


def test_asking_pypi_afresh_never_reads_the_index(index, pypi):
    served, calls = index
    full, feed, _one = pypi
    publish_project(served, "x", _listing("1.0.0", "2.0.0"), time.time() - 60)
    feed["x"] = ["2.0.0", "1.0.0"]
    assert cl.get_pypi_info("x", fresh=True)["info"]["version"] == "9.0" and full == ["x"] and calls == []


def test_older_pyupchecks_never_take_a_release_list():
    """0.27 and 0.28 read only "packages" and "surfaces" from the manifest,
    and refuse a project-wide pypi2 entry in a notes file."""
    assert not si._allowed("pypi2:x", _listing("1.0.0"), "x", "o/r")
