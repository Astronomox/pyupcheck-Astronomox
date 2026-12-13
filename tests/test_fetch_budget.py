"""What a check costs in requests: each lookup is asked once, a refusal is
remembered, cached notes are refreshed when a newer release appears, and a
package your code doesn't import costs two small requests."""

import json
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from depshift import cache, cli, project
from depshift import changelog as cl
from depshift.changelog import ChangeReport
from depshift.config import Config
from depshift.http import TooLarge
from depshift.output import _code_cell


class R:
    def __init__(self, status=200, body="", headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise OSError(f"HTTP {self.status_code}")


class Net:
    """A fake network: answers from a table (404 otherwise) and records
    every request."""

    def __init__(self, monkeypatch, routes=None):
        self.routes = dict(routes or {})
        self.calls: list[str] = []
        self._lock = threading.Lock()
        monkeypatch.setattr(cl, "http_get", self.get)

    def get(self, url, **kw):
        with self._lock:
            self.calls.append(url)
        page = self.routes.get(url)
        if isinstance(page, BaseException):
            raise page
        return page if isinstance(page, R) else R(404)

    def count(self, part):
        return sum(1 for u in self.calls if part in u)


TREE = "https://api.github.com/repos/o/r/git/trees/HEAD?recursive=1"
RAW = "https://raw.githubusercontent.com/o/r/HEAD/"


def feed(*versions):
    items = "".join(f"<item><title>{v}</title><link>https://pypi.org/project/x/{v}/</link></item>"
                    for v in versions)
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>{items}</channel></rss>'


# ── the repository listing ────────────────────────────────────────────────────

def test_a_refused_listing_is_asked_for_once(monkeypatch):
    net = Net(monkeypatch, {TREE: R(403)})
    monkeypatch.setattr(cl, "_github_token", "t")
    paths = [f"docs/changelog/{i}.md" for i in range(30)]
    cl._parallel(lambda p: cl._raw("o", "r", p), paths)
    assert net.count("git/trees") == 1  # was once per probe
    assert net.count("raw.githubusercontent") == 30  # unknown, so it still probes


def test_anonymous_listing_only_while_the_budget_lasts(monkeypatch):
    listing = {"tree": [{"path": "CHANGES.rst", "type": "blob"}, {"path": "src/x.py", "type": "blob"}]}
    net = Net(monkeypatch, {TREE: R(200, listing, {"x-ratelimit-remaining": "40"})})
    monkeypatch.setattr(cl, "_github_token", None)
    assert cl.repo_files("o", "r") == {"CHANGES.rst"}
    assert cl._api_remaining[0] == 40
    assert cl._raw("o", "r", "HISTORY.md") is None  # listed as absent: no request
    assert net.count("raw.githubusercontent") == 0
    cl._api_remaining[0] = cl._API_RESERVE  # what's left is kept for release notes
    assert cl.repo_files("o", "other") is None
    assert net.count("repos/o/other") == 0


def test_a_tree_too_big_to_list_is_not_asked_for_again(monkeypatch):
    net = Net(monkeypatch, {TREE: TooLarge("big")})
    monkeypatch.setattr(cl, "_github_token", "t")
    assert cl.repo_files("o", "r") is None
    cl._files_memo.clear()  # a later run
    assert cl.repo_files("o", "r") is None
    assert net.count("git/trees") == 1


def test_the_rate_limit_ends_when_github_says_it_does():
    cl._track_api(R(403, headers={"x-ratelimit-reset": str(int(time.time()) - 1)}), anonymous=True)
    assert not cl._exhausted()
    cl._track_api(R(403, headers={"x-ratelimit-reset": str(int(time.time()) + 600)}), anonymous=True)
    assert cl._exhausted()
    assert not cl._can_spend_anonymous()


# ── PyPI ──────────────────────────────────────────────────────────────────────

def test_pypi_metadata_is_kept_slim(monkeypatch):
    files = [{"filename": f"x-1.0-cp3{i}-none-any.whl", "upload_time": f"2026-01-0{5 - i}T00:00:00",
              "yanked": False, "digests": {"sha256": "a" * 64}, "url": "https://files.example/x"}
             for i in range(5)]
    doc = {"info": {"name": "x", "version": "1.0", "description": "long " * 10000,
                    "project_urls": {"Source": "https://github.com/o/r"}, "classifiers": ["a"] * 50},
           "releases": {"1.0": files, "0.9": [], "0.8": [dict(files[0], yanked=True)]}}
    Net(monkeypatch, {cl.PYPI_API.format(package="x"): R(200, doc)})
    info = cl.get_pypi_info("x")
    assert info["info"] == {"name": "x", "version": "1.0", "project_urls": {"Source": "https://github.com/o/r"}}
    assert info["releases"] == {"1.0": [{"upload_time": "2026-01-01T00:00:00", "yanked": False}],
                                "0.9": [], "0.8": [{"upload_time": "2026-01-05T00:00:00", "yanked": True}]}
    assert len(json.dumps(info)) < 400
    assert cl.release_time(info, "1.0") == 1767225600.0  # 2026-01-01 UTC


def test_latest_version_from_the_feed_skips_prereleases_and_yanked(monkeypatch):
    net = Net(monkeypatch, {
        cl.PYPI_RELEASES_FEED.format(package="x"): R(200, feed("3.0.0rc1", "2.1.0", "2.0.1", "1.9.0")),
        cl.PYPI_VERSION_API.format(package="x", version="2.1.0"): R(200, {"info": {"yanked": True}}),
        cl.PYPI_VERSION_API.format(package="x", version="2.0.1"): R(200, {"info": {"yanked": False}}),
    })
    assert project.quick_latest_version("x") == "2.0.1"
    before = len(net.calls)
    assert project.quick_latest_version("x", "<2") is None  # an older line: needs the full list
    assert len(net.calls) == before
    assert net.count(cl.PYPI_API.format(package="x")) == 0


def test_no_feed_means_the_full_metadata(monkeypatch):
    Net(monkeypatch)
    assert project.quick_latest_version("x") is None


def test_packages_your_code_doesnt_import_cost_two_small_requests(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("fakepkg==1.0.0\n")
    (tmp_path / "app.py").write_text("import os\n")
    net = Net(monkeypatch, {
        cl.PYPI_RELEASES_FEED.format(package="fakepkg"): R(200, feed("2.0.0", "1.0.0")),
        cl.PYPI_VERSION_API.format(package="fakepkg", version="2.0.0"): R(200, {"info": {"yanked": False}}),
        cl.PYPI_API.format(package="fakepkg"): AssertionError("the full metadata isn't needed"),
    })
    r = project.run_check("fakepkg", None, str(tmp_path), None, Config())
    assert r["no_usages"] and r["target_version"] == "2.0.0"
    assert len(net.calls) == 2


# ── release notes ─────────────────────────────────────────────────────────────

def test_notes_cached_before_a_release_are_read_again_from_where_they_were(monkeypatch):
    url = RAW + "CHANGES.rst"
    net = Net(monkeypatch, {url: R(200, "x" * 60)})
    assert cl.fetch_raw_changelog("o", "r") == "x" * 60
    assert cl.fetch_raw_changelog("o", "r") == "x" * 60
    assert net.count("raw.githubusercontent") == len(cl.CHANGELOG_FILENAMES)  # probed once, then cached
    cl.note_release("o/r", time.time() + 1)  # a release newer than the cached copy
    assert cl.fetch_raw_changelog("o", "r") == "x" * 60
    # read again, from the file it was found in: no probing
    assert net.count("raw.githubusercontent") == len(cl.CHANGELOG_FILENAMES) + 1


def test_a_changelog_found_after_a_name_that_failed_is_not_kept(monkeypatch):
    """The first name in preference order that exists is the changelog: one
    found after a name that couldn't be read may not be it."""
    text = "## 1.0\n" + "- a change\n" * 10
    net = Net(monkeypatch, {RAW + "CHANGES.rst": R(502), RAW + "CHANGELOG.md": R(200, text)})
    assert cl.fetch_raw_changelog("o", "r") == text  # for this run
    assert cache.cache_get("gh-changelog4:o/r") is None and cache.cache_get("gh-changelog-at:o/r") is None
    net.routes[RAW + "CHANGES.rst"] = R(404)
    assert cl.fetch_raw_changelog("o", "r") == text
    assert cache.cache_get("gh-changelog-at:o/r") == "CHANGELOG.md"
    # a file too short to be a changelog is none, not a failure asked again each run
    cache.cache_clear()
    net.routes = {RAW + "CHANGES.rst": R(200, "See the docs.")}
    assert cl.fetch_raw_changelog("o", "r") is None
    assert cache.cache_get("gh-changelog4:o/r") == ""


def test_a_pointer_whose_changelog_failed_is_not_kept_as_the_changelog(monkeypatch):
    pointer = "The changelog is in doc/en/changelog.rst, with every release."
    full = "## 2.0\n" + "- a change\n" * 50
    net = Net(monkeypatch, {RAW + "CHANGELOG.rst": R(200, pointer), RAW + "doc/en/changelog.rst": R(502)})
    assert cl.fetch_raw_changelog("o", "r") == pointer  # for this run
    assert cache.cache_get("gh-changelog4:o/r") is None  # not a week of no notes
    assert cache.cache_get("gh-changelog-at:o/r") == "CHANGELOG.rst"  # where it is is certain
    net.routes[RAW + "doc/en/changelog.rst"] = R(200, full)
    assert cl.fetch_raw_changelog("o", "r") == full
    assert cache.cache_get("gh-changelog4:o/r") == full


def test_a_docs_layout_found_after_a_probe_that_failed_is_not_kept(monkeypatch):
    """The first layout in preference order that a project has is its
    layout: one found after a probe that failed may not be."""
    notes = RAW + "doc/source/release/2.0.0-notes.rst"
    net = Net(monkeypatch, {notes: R(502), RAW + "docs/changelog.md": R(200, "## 2.0.0\n" + "- a change\n" * 10)})
    cl.fetch_docs_release_notes("o", "r", ["2.0.0"])
    assert cache.cache_get("docs-layout7:o/r") is None
    net.routes[notes] = R(200, "2.0.0\n=====\n" + "- a change\n" * 10)
    cl.fetch_docs_release_notes("o", "r", ["2.0.0"])
    assert cache.cache_get("docs-layout7:o/r") == "version|doc/source/release/{v}-notes.rst"


def test_a_file_found_once_is_not_downloaded_again(monkeypatch):
    url = RAW + "doc/en/changelog.rst"
    net = Net(monkeypatch, {url: R(200, "y" * 100)})
    assert cl._raw("o", "r", "doc/en/changelog.rst") == "y" * 100
    assert cl._raw("o", "r", "doc/en/changelog.rst") == "y" * 100
    assert net.count(url) == 1


def test_other_projects_layouts_are_not_probed_once_per_release(monkeypatch):
    net = Net(monkeypatch)
    versions = [f"0.{m}.{p}" for m in range(142, 166) for p in (0, 1)]
    assert cl.fetch_migration_guides("o", "r", "0.141.1", "0.165.1", versions) == []
    assert net.count("raw.githubusercontent") <= 3  # was 96


def test_a_project_with_the_layout_is_read_for_every_feature_release(monkeypatch):
    path = "doc/api/prev_api_changes/api_changes_{}/removals.rst"
    net = Net(monkeypatch, {RAW + path.format(v): R(200, "Removals\n--------\n\n" + "x" * 60)
                            for v in ("3.8.0", "3.9.0")})
    cl.fetch_migration_guides("o", "r", "3.7.0", "3.9.0", ["3.8.0", "3.8.1", "3.9.0"])
    assert net.count(path.format("3.8.0")) == 1 and net.count(path.format("3.9.0")) == 1
    assert net.count("api_changes_3.8.1") == 0  # only feature releases have one



def test_only_what_is_read_of_each_release_is_kept(monkeypatch):
    api = "https://api.github.com/repos/o/r/releases?per_page=50&page="
    big = {"tag_name": "v1.0.0", "name": "1.0.0", "body": "notes", "author": {"login": "x" * 500},
           "assets": [{"name": "a"}] * 20, "reactions": {}}
    net = Net(monkeypatch, {api + "1": R(200, [big]), api + "2": R(200, [])})
    assert cl.fetch_github_releases("o", "r") == [{"tag_name": "v1.0.0", "name": "1.0.0", "body": "notes"}]
    assert cache.cache_get("gh-releases:o/r") == [{"tag_name": "v1.0.0", "name": "1.0.0", "body": "notes"}]
    net.routes[api + "1"] = R(200, {"message": "not a list"})
    cache.cache_clear()
    assert cl.fetch_github_releases("o", "r") == []
    assert net.count(api) == 3  # a page that isn't a list ends the listing


def test_releases_a_later_page_of_which_failed_are_not_cached_as_all_of_them(monkeypatch):
    api = "https://api.github.com/repos/o/r/releases?per_page=50&page="
    first = [{"tag_name": f"v1.{i}.0", "name": "", "body": ""} for i in range(50)]
    net = Net(monkeypatch, {api + "1": R(200, first), api + "2": R(502)})
    assert len(cl.fetch_github_releases("o", "r")) == 50  # what came, for this run
    assert cache.cache_get("gh-releases:o/r") is None  # the older releases aren't gone for a week
    net.routes[api + "2"] = R(200, [])
    assert len(cl.fetch_github_releases("o", "r")) == 50
    assert len(cache.cache_get("gh-releases:o/r")) == 50
    assert net.count(api) == 4  # asked again


def test_a_project_without_github_releases_is_not_asked_again_each_run(monkeypatch):
    api = "https://api.github.com/repos/o/r/releases?per_page=50&page="
    net = Net(monkeypatch, {api + "1": R(200, [])})
    assert cl.fetch_github_releases("o", "r") == []
    assert cl.fetch_github_releases("o", "r") == []
    assert net.count(api) == 1  # of 60 anonymous requests an hour
    assert cache.cache_get("gh-releases:o/r") == []
    cl.note_release("o/r", time.time() + 1)  # until a new release
    assert cl.fetch_github_releases("o", "r") == []
    assert net.count(api) == 2
    # an answer that isn't a listing is no answer
    cache.cache_clear()
    net.routes[api + "1"] = R(404)
    assert cl.fetch_github_releases("o", "r") == []
    assert cache.cache_get("gh-releases:o/r") is None


def test_a_projects_releases_read_before_come_back_in_one_read(monkeypatch):
    # release by release, every check parsed the short notes again and read
    # the parses of the long ones one at a time
    long = "## Removed\n\n" + "".join(f"- `pkg.old{i}()` was removed: use `pkg.new{i}()`.\n" for i in range(40))
    releases = [{"tag_name": "v2.0.0", "body": long},
                {"tag_name": "v1.9.0", "body": "- `pkg.gone()` was removed."},
                {"tag_name": "nightly", "body": "## 1.8.0\n\n- `pkg.older()` was removed.\n"}]
    entries, seen = [], set()
    cl._read_releases(releases, "pkg", entries, seen)
    assert len(entries) > 40 and seen == {"2.0.0", "1.9.0", "1.8.0"}
    parsed, reads = [], []
    monkeypatch.setattr(cl, "_parse_text", lambda *a: parsed.append(a) or [])
    monkeypatch.setattr(cl, "_parse_sections", lambda *a: parsed.append(a) or [])
    real_get = cl.cache_get
    monkeypatch.setattr(cl, "cache_get", lambda *a: reads.append(a[0]) or real_get(*a))
    again, seen_again = [], set()
    cl._read_releases(releases, "pkg", again, seen_again)
    assert again == entries and seen_again == seen
    assert parsed == [] and len(reads) == 1  # nothing parsed, one read
    # a new release: the list is read afresh, the long note from its kept parse
    cl._read_releases([{"tag_name": "v2.1.0", "body": "- `pkg.x()` was removed."}, *releases], "pkg", [], set())
    assert len(parsed) == 3
    # and so is it by other code than this
    monkeypatch.setattr(cl, "_releases_reader_id", lambda: "another reader")
    cl._read_releases(releases, "pkg", [], set())
    assert len(parsed) == 5


def test_long_release_notes_are_parsed_once(monkeypatch):
    text = "## Removed\n\n" + "".join(f"- `pkg.old{i}()` was removed: use `pkg.new{i}()`.\n" for i in range(40))
    first = cl.parse_changelog_text(text, "2.0.0")
    assert len(first) == 40
    parsed = []
    monkeypatch.setattr(cl, "_parse_text", lambda *a: parsed.append(a) or [])
    assert cl.parse_changelog_text(text, "2.0.0") == first  # the same changes, from the cache
    assert parsed == []
    cl.parse_changelog_text(text, "2.1.0")  # another version, another parse
    cl.parse_changelog_text("- `pkg.x()` was removed.", "2.0.0")  # short: parsed each time
    assert len(parsed) == 2
    monkeypatch.setattr(cl, "_parser_id", lambda: "a newer parser")
    cl.parse_changelog_text(text, "2.0.0")
    assert len(parsed) == 3  # another parser's are parsed again


def test_kept_parses_outlive_an_upgrade_that_leaves_the_parser_alone(monkeypatch):
    """Keyed by pyupcheck's version, the first check after each upgrade
    parsed every note again (most of its time)."""
    import depshift
    cl._parser_id.cache_clear()
    try:
        before = cl._parser_id()
        monkeypatch.setattr(depshift, "__version__", "99.0.0")
        cl._parser_id.cache_clear()
        assert cl._parser_id() == before
    finally:
        cl._parser_id.cache_clear()


def test_kept_parses_end_with_any_change_to_the_parser(tmp_path, monkeypatch):
    from pathlib import Path

    from depshift import release_notes
    copy = tmp_path / "release_notes.py"
    copy.write_bytes(Path(release_notes.__file__).read_bytes())
    monkeypatch.setattr(release_notes, "__file__", str(copy))
    cl._parser_id.cache_clear()
    try:
        before = cl._parser_id()
        copy.write_bytes(copy.read_bytes() + b"\n# one more line\n")
        cl._parser_id.cache_clear()
        assert cl._parser_id() != before
    finally:
        cl._parser_id.cache_clear()


def test_long_release_notes_are_parsed_one_at_a_time(monkeypatch):
    """Parsing is pure Python: threads parsing at once only take turns, and
    each of their cache lookups waited behind every parse to run again."""
    running, most = [0], [0]
    lock = threading.Lock()

    def parse(text, version, default_section):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.02)
        with lock:
            running[0] -= 1
        return []

    monkeypatch.setattr(cl, "_parse_text", parse)
    texts = [f"## Removed {n}\n\n" + "- `pkg.f()` was removed.\n" * 60 for n in range(4)]
    threads = [threading.Thread(target=cl.parse_changelog_text, args=(t, "2.0.0")) for t in texts]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert most == [1]


def test_the_parser_imports_nothing_else_of_pyupcheck():
    """What kept parses are keyed by: release_notes.py's text alone."""
    import ast
    from pathlib import Path

    from depshift import release_notes
    tree = ast.parse(Path(release_notes.__file__).read_text(encoding="utf-8"))
    imported = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    imported += [n.module or "." for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not any(isinstance(n, ast.ImportFrom) and n.level for n in ast.walk(tree))
    assert not [m for m in imported if m.split(".")[0] == "depshift"]


def test_a_kept_sectioned_changelog_still_names_its_versions(monkeypatch):
    text = "".join(f"## {v}\n\n" + "- `pkg.f()` is deprecated.\n" * 20 for v in ("1.0.0", "1.1.0", "2.0.0"))
    seen, again = set(), set()
    first = cl.parse_sectioned_changelog(text, "pkg", seen)
    monkeypatch.setattr(cl, "_parse_sections", lambda *a: pytest.fail("parsed again"))
    assert cl.parse_sectioned_changelog(text, "pkg", again) == first
    assert again == seen == {"1.0.0", "1.1.0", "2.0.0"} and first


def test_a_changelog_link_that_redirects_forever_is_remembered(monkeypatch):
    info = {"info": {"project_urls": {"Changelog": "https://docs.example.org/latest/changelog/"}}}
    urls = cl.changelog_link_candidates(info)
    net = Net(monkeypatch, {u: httpx.TooManyRedirects("loop") for u in urls})
    assert cl.fetch_linked_changelog("x", info) is None
    assert cl.fetch_linked_changelog("x", info) is None
    assert len(net.calls) == len(urls)  # asked once, then remembered as no changelog
    net = Net(monkeypatch, {u: httpx.ConnectTimeout("slow") for u in urls})
    cl.fetch_linked_changelog("y", info)
    cl.fetch_linked_changelog("y", info)
    assert len(net.calls) == 2 * len(urls)  # a timeout proves nothing: asked again


# ── the cache ─────────────────────────────────────────────────────────────────

def test_an_entry_written_before_since_is_stale_but_kept():
    cache.cache_set("k", 1)
    assert cache.cache_get("k") == 1
    assert cache.cache_get("k", since=time.time() + 10) is None
    assert cache.cache_get("k") == 1


def test_the_cache_drops_least_recently_used_entries_over_its_limit(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(cache, "_now", lambda: clock[0])
    value = os.urandom(600).hex()  # barely compresses
    for i in range(10):
        clock[0] += 10_000
        cache.cache_set(f"{i:02d}", value)
    clock[0] += 10_000
    assert cache.cache_get("00", ttl=10**9) == value  # used again: kept
    count, size = cache.usage()
    assert count == 10
    assert cache.prune(limit=size // 2) == 7  # down to three quarters of the limit
    assert [k for k in (f"{i:02d}" for i in range(10)) if cache.cache_get(k, ttl=10**9)] == ["00", "08", "09"]


def test_files_older_versions_left_are_removed_when_the_database_is_made():
    d = cache.CACHE_DIR
    d.mkdir(parents=True)
    old = d / ("ab" * 16 + ".json")
    crashed = d / ("cd" * 16 + ".123.456.tmp")
    other = d / "notes.json"  # not named like pyupcheck's: kept
    for p in (old, crashed, other):
        p.write_text("{}")
    cache.cache_set("k", 1)
    assert not old.exists() and not crashed.exists() and other.exists()
    assert cache.cache_get("k") == 1


# ── what you see ──────────────────────────────────────────────────────────────

def _checked(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("fakepkg==1.0.0\n")
    (tmp_path / "app.py").write_text("import fakepkg\nfakepkg.a(fakepkg.b)\n")
    info = {"info": {"version": "2.0.0"}, "releases": {"1.0.0": [], "2.0.0": []}}
    monkeypatch.setattr(project, "get_pypi_info", lambda package, fresh=False: info)
    report = ChangeReport([], ["changelog"], [], versions_read=["2.0.0"])
    monkeypatch.setattr(project, "collect_changes", lambda *a, **k: report)
    return project.run_check("fakepkg", None, str(tmp_path), None, Config())


def test_the_table_counts_lines_like_the_details(tmp_path, monkeypatch):
    r = _checked(tmp_path, monkeypatch)
    assert r["usage_lines"] == 2 and r["safe_count"] > 2  # the second line uses two names
    assert _code_cell(r, SimpleNamespace(verbose=False)) == "2 lines"


def test_the_ui_counts_lines_too(tmp_path, monkeypatch):
    pytest.importorskip("textual")  # the UI is an extra
    from depshift import tui
    assert tui._uses(_checked(tmp_path, monkeypatch)) == 2


def _output(result):
    try:
        return result.output + result.stderr
    except ValueError:  # click < 8.2 mixes them already
        return result.output


def test_help_command():
    r = CliRunner().invoke(cli.main, ["help"])
    assert r.exit_code == 0 and "check-all" in r.output and "help" in r.output
    r = CliRunner().invoke(cli.main, ["help", "check-all"])
    assert r.exit_code == 0 and "--deep" in r.output and "pyupcheck check-all" in r.output
    r = CliRunner().invoke(cli.main, ["help", "chek"])
    assert r.exit_code == 2 and "Did you mean check?" in _output(r)
