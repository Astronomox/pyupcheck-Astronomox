"""Release-note formats and sources found on the most-used PyPI packages."""

import pytest

from depshift import changelog as cl
from depshift.changelog import changelog_link_candidates
from depshift.release_notes import html_to_text, parse_releases_feed, parse_sectioned_changelog


def versions(text, package="pkg"):
    seen = set()
    parse_sectioned_changelog(text, package, seen)
    return seen


@pytest.mark.parametrize("text,expected", [
    # Keep a Changelog (rich, tomlkit)
    ("# Changelog\n\n## [15.0.0] - 2026-04-12\n\n- Removed `Foo`\n\n## [14.3.4] - 2026-04-11\n", {"15.0.0", "14.3.4"}),
    # linked version (attrs)
    ("## [26.1.0](https://github.com/python-attrs/attrs/tree/26.1.0) - 2026-03-19\n\n- x\n", {"26.1.0"}),
    # "Release" prefix and pre-releases (typing-extensions)
    ("# Release 4.16.0 (July 2, 2026)\n\n- a\n\n# Release 4.16.0rc2 (June 25, 2026)\n", {"4.16.0", "4.16.0rc2"}),
    # reST link title (pyjwt)
    ("`v2.15.1 <https://github.com/jpadilla/pyjwt/compare/2.15.0...2.15.1>`__\n"
     "-----------------------------------------------------------------------\n\n- a\n", {"2.15.1"}),
    # "Revision" (pyasn1)
    ("Revision 0.6.5, released 26-10-2026\n---------------------------------\n\n- a\n", {"0.6.5"}),
    # towncrier's centred reST title (platformdirs, filelock)
    ("*********************\n 4.14.8 (2026-11-20)\n*********************\n\n- a\n", {"4.14.8"}),
    # package-name prefix (pytest)
    ("pytest 8.3.0 (2024-07-20)\n=========================\n\n- a\n", {"8.3.0"}),
    # a display name in a Markdown heading (pyarrow)
    ("# Apache Arrow 26.0.1 (2026-11-03 00:00:00+00:00)\n## Bug Fixes\n- a\n", {"26.0.1"}),
])
def test_version_headings(text, expected):
    package = "pytest" if text.startswith("pytest") else "pkg"
    assert versions(text, package) == expected


def test_python_versions_are_not_release_headings():
    text = "## [2.0.0] - 2026-01-01\n\n## Python 3.8 support dropped\n\n- Removed ``old``\n"
    assert versions(text) == {"2.0.0"}


def test_named_heading_keeps_its_items():
    text = "# Apache Arrow 26.0.1 (2026-11-03)\n\n- ``pyarrow.foo`` has been removed.\n"
    (e,) = parse_sectioned_changelog(text, "pyarrow")
    assert e.version == "26.0.1" and e.kind == "removed"


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:github.com,2008:Repository/1/v2.0.0</id>
    <link rel="alternate" type="text/html" href="https://github.com/o/r/releases/tag/v2.0.0"/>
    <title>v2.0.0</title>
    <content type="html">&lt;h2&gt;Breaking changes&lt;/h2&gt;
&lt;ul&gt;
&lt;li&gt;Removed &lt;code&gt;old_func&lt;/code&gt;; use &lt;code&gt;new_func&lt;/code&gt; instead.&lt;/li&gt;
&lt;/ul&gt;</content>
  </entry>
</feed>"""


def test_releases_feed():
    (rel,) = parse_releases_feed(FEED)
    assert rel["tag_name"] == "v2.0.0"
    assert "## Breaking changes" in rel["body"]
    assert "- Removed `old_func`; use `new_func` instead." in rel["body"]
    (e,) = [e for e in cl.parse_changelog_text(rel["body"], "2.0.0") if e.api == "old_func"]
    assert e.kind == "removed" and e.replacement == "new_func"


def test_releases_feed_used_when_api_is_rate_limited(monkeypatch):
    class Resp:
        def __init__(self, status, text=""):
            self.status_code, self.text = status, text

        def raise_for_status(self):
            raise AssertionError("must not raise when the feed works")

        def json(self):
            return []

    def fake_get(url, **kw):
        return Resp(200, FEED) if url.endswith("releases.atom") else Resp(403)

    monkeypatch.setattr(cl, "http_get", fake_get)
    rels = cl.fetch_github_releases("o", "r")
    assert [r["tag_name"] for r in rels] == ["v2.0.0"]


def test_html_to_text():
    assert html_to_text("<p>a &amp; b</p><ul><li>x <code>y</code></li></ul>") == "a & b\n\n- x `y`"


def test_changelog_links():
    info = {"info": {"project_urls": {
        "Changelog": "https://github.com/python/typing_extensions/blob/main/CHANGELOG.md",
        "Docs changes": "https://anyio.readthedocs.io/en/stable/versionhistory.html",
        "Releases": "https://github.com/o/r/releases",
        "Homepage": "https://github.com/googleapis/google-cloud-python/tree/main/packages/google-auth",
        "Source": "https://github.com/o/r",
    }}}
    urls = changelog_link_candidates(info)
    assert "https://raw.githubusercontent.com/python/typing_extensions/main/CHANGELOG.md" in urls
    assert "https://anyio.readthedocs.io/en/stable/_sources/versionhistory.rst.txt" in urls
    assert ("https://raw.githubusercontent.com/googleapis/google-cloud-python/main/packages/google-auth/"
            "CHANGELOG.md") in urls
    assert not any(u.endswith("/releases") or u == "https://github.com/o/r" for u in urls)


def test_versions_read_reported(monkeypatch):
    text = "## [2.0.0] - 2026-01-01\n\n- Added things.\n\n## [1.0.0] - 2025-01-01\n\n- First.\n"
    monkeypatch.setattr(cl, "get_pypi_info", lambda p: {"info": {"project_urls": {"Source": "https://github.com/o/r"}},
                                                         "releases": {"1.0.0": [{}], "2.0.0": [{}]}})
    monkeypatch.setattr(cl, "fetch_github_releases", lambda *a, **k: [])
    monkeypatch.setattr(cl, "fetch_raw_changelog", lambda *a, **k: text)
    monkeypatch.setattr(cl, "fetch_docs_release_notes", lambda *a, **k: None)
    monkeypatch.setattr(cl, "fetch_migration_guides", lambda *a, **k: [])
    monkeypatch.setattr(cl, "get_pypi_version_info", lambda *a: {"info": {"description": ""}})
    r = cl.collect_changes("pkg", "1.0.0", "2.0.0")
    assert r.versions_read == ["2.0.0"] and r.entries == []  # read, and nothing breaks



def test_the_changelog_file_is_read_whichever_source_answers_first(monkeypatch):
    """GitHub releases that don't cover the upgrade send the check to the
    changelog file, however fast the docs notes came back: once, the docs
    thread's versions counted when it finished first, and a warm run skipped
    the file a cold run read."""
    import time as _time
    monkeypatch.setattr(cl, "get_pypi_info", lambda p: {"info": {"project_urls": {"Source": "https://github.com/o/r"}},
                                                         "releases": {"1.0.0": [{}], "2.0.0": [{}]}})

    def releases(*a, **k):
        _time.sleep(0.2)  # the docs below are done long before
        return [{"tag_name": "1.0.0", "body": "- Removed ``ancient``."}]

    def docs(owner, repo, versions, seen=None, **k):
        seen.add("2.0.0")
        return []
    monkeypatch.setattr(cl, "fetch_github_releases", releases)
    monkeypatch.setattr(cl, "fetch_docs_release_notes", docs)
    monkeypatch.setattr(cl, "fetch_raw_changelog", lambda *a, **k: "2.0.0\n-----\n\n- Removed ``old_api``.\n")
    monkeypatch.setattr(cl, "fetch_migration_guides", lambda *a, **k: [])
    monkeypatch.setattr(cl, "get_pypi_version_info", lambda *a: {"info": {"description": ""}})
    r = cl.collect_changes("pkg", "1.0.0", "2.0.0")
    assert "changelog file" in r.sources_ok
    assert [(e.api, e.version) for e in r.entries] == [("old_api", "2.0.0")]
    assert r.versions_read == ["2.0.0"]

# ── concurrent probing ────────────────────────────────────────────────────────

def test_parallel_keeps_order_and_returns_errors():
    def f(x):
        if x == 2:
            raise ValueError("boom")
        return x * 10
    out = cl._parallel(f, [1, 2, 3])
    assert out[0] == 10 and isinstance(out[1], ValueError) and out[2] == 30


def test_prefetch_raises_only_for_the_file_asked_for(monkeypatch):
    def fake(owner, repo, path):
        if path == "bad":
            raise RuntimeError("network")
        return None if path == "missing" else f"text of {path}"
    monkeypatch.setattr(cl, "_cached_raw", fake)
    get = cl._prefetch("o", "r", ["good", "missing", "bad"])
    assert get("good") == "text of good" and get("missing") is None
    with pytest.raises(RuntimeError):
        get("bad")


def test_first_existing_changelog_wins_in_preference_order(monkeypatch):
    class Resp:
        def __init__(self, status, text=""):
            self.status_code, self.text = status, text
    hits = {"HEAD/NEWS": "y" * 60, "HEAD/CHANGELOG.md": "x" * 60}

    def fake_get(url, **kw):
        tail = url.split("/o/r/", 1)[1]
        return Resp(200, hits[tail]) if tail in hits else Resp(404)

    monkeypatch.setattr(cl, "http_get", fake_get)
    # CHANGELOG.md comes before NEWS in the list, whatever finishes first
    assert cl.fetch_raw_changelog("o", "r") == "x" * 60


def test_failed_docs_probe_is_not_cached_as_no_layout(monkeypatch):
    calls = []

    def flaky(owner, repo, path, branch="main"):
        calls.append(path)
        raise RuntimeError("HTTP 500")
    monkeypatch.setattr(cl, "_raw", flaky)
    with pytest.raises(RuntimeError):
        cl.fetch_docs_release_notes("o", "r", ["2.0.0"])
    assert cl.cache_get("docs-layout5:o/r") is None


# ── branches, pointers, list-item versions ────────────────────────────────────

class _R:
    def __init__(self, status, text="", data=None):
        self.status_code, self.text, self._data = status, text, data

    def json(self):
        return self._data


def test_listing_skips_files_that_are_not_there(monkeypatch):
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if "git/trees/HEAD" in url:
            assert kw["headers"]["Authorization"] == "Bearer t"
            return _R(200, data={"truncated": False, "tree": [
                {"type": "blob", "path": "CHANGES.rst"}, {"type": "blob", "path": "src/x.py"}]})
        return _R(200, "z" * 60) if url.endswith("/HEAD/CHANGES.rst") else _R(404)
    monkeypatch.setattr(cl, "http_get", fake_get)
    monkeypatch.setattr(cl, "_github_token", "t")
    assert cl.fetch_raw_changelog("o", "r") == "z" * 60
    raw = [u for u in calls if "raw.githubusercontent" in u]
    assert raw == ["https://raw.githubusercontent.com/o/r/HEAD/CHANGES.rst"]  # no probing
    assert cl._raw("o", "r", "docs/changelog.rst") is None  # listed as absent: no request
    assert len([u for u in calls if "raw.githubusercontent" in u]) == 1


def test_no_token_and_no_budget_left_means_probing(monkeypatch):
    monkeypatch.setattr(cl, "_github_token", None)
    monkeypatch.setattr(cl, "_api_remaining", [0])  # anonymous requests are spent
    assert cl.repo_files("o", "r") is None


def test_pointer_changelog_is_followed(monkeypatch):
    pointer = ("Changelog\n=========\n\nThe source document can be found at: "
               "https://github.com/o/r/blob/main/doc/en/changelog.rst\n")
    real = "pytest 8.3.0 (2024-07-20)\n=========================\n\n- ``x`` was removed.\n" * 20

    def fake_get(url, **kw):
        if "api.github.com" in url:
            return _R(404)
        if url.endswith("/HEAD/CHANGES.rst"):
            return _R(200, pointer)
        if url.endswith("/HEAD/doc/en/changelog.rst"):
            return _R(200, real)
        return _R(404)
    monkeypatch.setattr(cl, "http_get", fake_get)
    assert cl.fetch_raw_changelog("o", "r") == real


def test_list_item_versions():
    text = "Changelog\n\n- 0.11.0:\n  Drop Python 3.9.\n- 0.10.0: Removed ``tabulate.old``.\n- 0.9.0: First.\n"
    assert versions(text) == {"0.11.0", "0.10.0", "0.9.0"}


def test_changelog_file_read_when_releases_miss_the_range(monkeypatch):
    # releases exist but say nothing about this upgrade: the file still counts
    monkeypatch.setattr(cl, "get_pypi_info", lambda p: {"info": {"project_urls": {"Source": "https://github.com/o/r"}},
                                                         "releases": {"1.0.0": [{}], "2.0.0": [{}]}})
    monkeypatch.setattr(cl, "fetch_github_releases", lambda *a, **k: [{"tag_name": "v0.5.0", "body": "- Removed ``a``."}])
    monkeypatch.setattr(cl, "fetch_raw_changelog", lambda *a, **k: "## [2.0.0] - 2026\n\n- Removed ``b``.\n")
    monkeypatch.setattr(cl, "fetch_docs_release_notes", lambda *a, **k: None)
    monkeypatch.setattr(cl, "fetch_migration_guides", lambda *a, **k: [])
    monkeypatch.setattr(cl, "get_pypi_version_info", lambda *a: {"info": {"description": ""}})
    r = cl.collect_changes("pkg", "1.0.0", "2.0.0")
    assert r.versions_read == ["2.0.0"] and [e.api for e in r.entries] == ["b"]


FLASK_300 = ("This is a feature release, which includes new features, removes previously deprecated code, and "
             "adds new deprecations. The 3.0.x branch is now the supported fix branch, the 2.3.x branch will "
             "become a tag marking the end of support for that branch. We encourage everyone to upgrade, and to "
             "use a tool such as [pip-tools](https://pypi.org/project/pip-tools/) to pin all dependencies and "
             "control upgrades. Test with warnings treated as errors to be able to adapt to deprecation warnings "
             "early.\r\n\r\n* Changes: https://flask.palletsprojects.com/en/3.0.x/changes/#version-3-0-0\r\n"
             "* Milestone: https://github.com/pallets/flask/milestone/20?closed=1")


@pytest.mark.parametrize("body,points", [
    (FLASK_300, True),
    ("See https://websockets.readthedocs.io/en/stable/project/changelog.html for details.", True),
    ("See the [2.15.1 changelog](https://github.com/jpadilla/pyjwt/blob/2.15.1/CHANGELOG.rst) "
     "for complete release details.", True),
    ("https://pillow.readthedocs.io/en/stable/releasenotes/8.1.2.html", True),
    ("## Changes\n* No changes\nSee the [Changelog](https://docs.dask.org/en/stable/changelog.html) "
     "for more information.", True),
    # list items that wrap onto the next lines are notes (pytest)
    ("Deprecations\n------------\n\n-   [\\#6179](https://github.com/pytest-dev/pytest/issues/6179): The\n"
     "    default value of `junit_family` option will change to `xunit2` in\n    pytest 6.0.\n\n"
     "Full changelog: https://docs.pytest.org/en/stable/changelog.html", False),
    # a paragraph of notes, then where the canonical copy is (hypothesis)
    ("This patch fixes an IndexError in the shrinker's alternative-reduction pass when a re-randomised "
     "attempt has fewer or differently aligned spans than the initial shrink target (issue #4977), which "
     "could occur during target optimisation.\n\n*[The canonical version of these notes (with links) is on "
     "readthedocs.](https://hypothesis.readthedocs.io/en/latest/changes.html#v6-170-35)*", False),
    # GitHub's generated notes
    ("## What's Changed\n* Drop Python 3.9 by @someone in https://github.com/o/r/pull/12\n\n"
     "**Full Changelog**: https://github.com/o/r/compare/v1.0...v1.1", False),
    ("- Removed `pkg.old`.", False),  # no link to notes elsewhere
])
def test_a_release_that_only_links_to_its_notes(body, points):
    assert cl._points_elsewhere(body) is points


def test_the_changelog_is_read_when_releases_only_link_to_it(monkeypatch):
    # flask's releases name no change; CHANGES.rst names them
    monkeypatch.setattr(cl, "get_pypi_info", lambda p: {"info": {"project_urls": {"Source": "https://github.com/o/r"}},
                                                         "releases": {"2.2.5": [{}], "3.0.0": [{}]}})
    monkeypatch.setattr(cl, "fetch_github_releases", lambda *a, **k: [{"tag_name": "3.0.0", "body": FLASK_300}])
    monkeypatch.setattr(cl, "fetch_raw_changelog", lambda *a, **k: (
        "Version 3.0.0\n-------------\n\n-   Remove previously deprecated code. :pr:`5223`\n"
        "-   Importing ``escape`` and ``Markup`` from ``flask`` is removed. Import them directly from "
        "``markupsafe`` instead.\n"))
    monkeypatch.setattr(cl, "fetch_docs_release_notes", lambda *a, **k: None)
    monkeypatch.setattr(cl, "fetch_migration_guides", lambda *a, **k: [])
    monkeypatch.setattr(cl, "get_pypi_version_info", lambda *a: {"info": {"description": ""}})
    r = cl.collect_changes("flask", "2.2.5", "3.0.0")
    assert "changelog file" in r.sources_ok and r.versions_read == ["3.0.0"]
    assert {e.api for e in r.entries} >= {"Markup", "escape"}
