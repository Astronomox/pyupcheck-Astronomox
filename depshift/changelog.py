"""Fetch changelog and deprecation data for a package version."""

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache

import httpx

from depshift import shared_index
from depshift.cache import DEFAULT_TTL, IMMUTABLE_TTL, LOCATION_TTL, NOTES_TTL, cache_get, cache_set
from depshift.http import TooLarge, http_get
from depshift.release_notes import (  # the parsing layer
    _SWEEP,
    ChangeEntry,
    _dist_key,
    _is_subject,
    _rx,
    clip,
    parse_releases_feed,
    version_from_tag,
)
from depshift.release_notes import parse_changelog_text as _parse_text
from depshift.release_notes import parse_sectioned_changelog as _parse_sections

PYPI_API = "https://pypi.org/pypi/{package}/json"
PYPI_VERSION_API = "https://pypi.org/pypi/{package}/{version}/json"
GITHUB_RELEASES_API = "https://api.github.com/repos/{owner}/{repo}/releases"
GITHUB_TAGS_API = "https://api.github.com/repos/{owner}/{repo}/tags"


PYPI_RELEASES_FEED = "https://pypi.org/rss/project/{package}/releases.xml"

# What is kept of PyPI's metadata. A project's document lists every file of
# every release (13 MB for pydantic-core); pyupcheck reads its links and each
# release's date and yanked state, a few KB.
_PROJECT_INFO = ("name", "version", "project_urls", "home_page", "summary", "requires_python")
_VERSION_INFO = ("name", "version", "description", "description_content_type", "project_urls",
                 "home_page", "summary", "requires_dist", "requires_python", "yanked", "yanked_reason")
_FILE_KEYS = ("filename", "url", "size", "packagetype", "yanked", "upload_time", "requires_python",
              "digests")


def _fetch_json(url: str) -> dict:
    resp = http_get(url, timeout=15, follow_redirects=True)
    resp.raise_for_status()
    return resp.json()


def slim_project(data: dict) -> dict:
    """PyPI's project document reduced to what pyupcheck reads: its links,
    and per release one entry giving the release's upload time (its first
    file's) and whether it is yanked (all its files are)."""
    info = data.get("info") or {}
    releases: dict[str, list] = {}
    for ver, files in (data.get("releases") or {}).items():
        files = files or []
        times = [f["upload_time"] for f in files if f.get("upload_time")]
        releases[ver] = ([{"upload_time": min(times) if times else "",
                           "yanked": all(f.get("yanked") for f in files)}] if files else [])
    return {"info": {k: info[k] for k in _PROJECT_INFO if k in info}, "releases": releases}


def _slim_version(data: dict) -> dict:
    info = data.get("info") or {}
    return {"info": {k: info[k] for k in _VERSION_INFO if k in info},
            "urls": [{k: f[k] for k in _FILE_KEYS if k in f} for f in data.get("urls") or []]}


# Once release notes are cached, parsing them is most of a check's time. The
# same text parses the same way, so a long text's changes are kept too, under
# a key that changes with the text and with the parser. Never shared: another
# reader's parser may differ.
_PARSED_FROM = 1000  # characters: a shorter text parses faster than it is looked up


_KEPT_FORMAT = 1  # how a kept parse is stored: a new one starts afresh


@lru_cache(maxsize=1)
def _parser_id() -> str:
    """What a kept parse is good for: the parser module's text (it imports
    nothing else of pyupcheck's). An upgrade that leaves the parser as it
    was keeps every parse: keyed by pyupcheck's version, the first check
    after each upgrade parsed every note again."""
    from depshift import release_notes
    with open(release_notes.__file__, "rb") as f:
        return f"{_KEPT_FORMAT}:{hashlib.sha256(f.read()).hexdigest()}"


# Parsing is pure Python, so threads parsing at once only take turns. One at
# a time, the other threads' cache lookups no longer each wait behind every
# parse for their turn to run Python again (most of a check's time when an
# upgrade meant parsing every note again).
_one_parse_at_a_time = threading.Lock()


def _unkept(kept: dict) -> tuple[list[ChangeEntry], list[str]]:
    """The changes and versions a kept parse holds (TypeError or KeyError for
    one this code didn't write)."""
    return ([ChangeEntry(**{**e, "packages": tuple(e["packages"])}) for e in kept["entries"]],
            list(kept["seen"]))


def _kept_parse(kind: str, text: str, args: tuple, parse) -> tuple[list[ChangeEntry], list[str]]:
    """``parse()``'s changes, and the versions of the sections it found, for
    ``text``: from the cache when this parser has parsed the text before."""
    if len(text) < _PARSED_FROM:
        return parse()
    digest = hashlib.sha256(json.dumps([_parser_id(), kind, list(args)]).encode())
    digest.update(text.encode("utf-8", "surrogatepass"))
    key = f"parsed:{digest.hexdigest()}"
    kept = cache_get(key, IMMUTABLE_TTL)
    if isinstance(kept, dict):
        try:
            return _unkept(kept)
        except (TypeError, KeyError):
            pass  # not this parser's: parsed again
    with _one_parse_at_a_time:
        entries, seen = parse()
    cache_set(key, {"entries": [asdict(e) for e in entries], "seen": list(seen)})
    return entries, seen


def parse_changelog_text(text: str, version: str, default_section: str | None = None) -> list[ChangeEntry]:
    """release_notes.parse_changelog_text, a long text's changes kept."""
    if not text:
        return []
    return _kept_parse("text", text, (version, default_section),
                       lambda: (_parse_text(text, version, default_section), []))[0]


def parse_sectioned_changelog(text: str, package: str, seen: set | None = None) -> list[ChangeEntry]:
    """release_notes.parse_sectioned_changelog, a long text's changes, and the
    versions of its sections (added to ``seen``), kept."""
    if not text:
        return _parse_sections(text, package, seen)
    found: set = set()
    entries, versions = _kept_parse("sections", text, (package,),
                                    lambda: (_parse_sections(text, package, found), found))
    if seen is not None:
        seen.update(versions)
    return entries


def fetch_project_json(package: str) -> dict:
    """PyPI's full project document, not cached: every file of every release."""
    return _fetch_json(PYPI_API.format(package=package))


def get_pypi_info(package: str, fresh: bool = False) -> dict:
    """A project's PyPI metadata, slimmed (cached; ``fresh`` asks PyPI again
    and refreshes the cache, for spotting new releases). Not cached, the
    shared index's copy is used when it is current (a few KB where PyPI's
    document can be megabytes)."""
    key = f"pypi2:{package}"
    cached = None if fresh else cache_get(key)
    if cached is not None:
        return cached
    data = None if fresh else _release_list_from_index(package)
    if data is None:
        data = slim_project(fetch_project_json(package))
        cache_set(key, data)
    return data


_BEHIND_AT_MOST = 5  # releases the index's list may lack and still be used


def _release_list_from_index(package: str) -> dict | None:
    """The shared index's copy of the project's release list, brought up to
    date: PyPI's releases feed names the newest 40 releases, and each one
    the copy lacks (fetched since) is added from its own small document.
    It is cached as fetched when the index fetched it, so it is kept no
    longer than a copy fetched then. None when the index has none, the feed
    can't be read, or the copy is more than a few releases behind."""
    got = shared_index.project(package)
    if got is None:
        return None
    fetched, data = got
    recent = recent_versions(package)
    if recent is None:
        return None
    releases = data["releases"]
    missing = [v for v in dict.fromkeys(recent) if v not in releases]
    if len(missing) > _BEHIND_AT_MOST:
        return None
    for version in missing:
        try:
            files = get_pypi_version_info(package, version, ttl=DEFAULT_TTL).get("urls") or []
        except Exception:
            return None
        times = [f["upload_time"] for f in files if f.get("upload_time")]
        releases[version] = ([{"upload_time": min(times) if times else "",
                               "yanked": all(f.get("yanked") for f in files)}] if files else [])
        _maybe_latest(data["info"], version, files)
    from depshift.cache import merge
    merge([(f"pypi2:{package}", fetched, data)])
    return data


def _maybe_latest(info: dict, version: str, files: list) -> None:
    """A release added to the list is the latest (PyPI's info.version) when
    it is a final release, not yanked, and newer than the latest known."""
    from packaging.version import InvalidVersion, Version
    try:
        v = Version(version)
        if v.is_prerelease or v.is_devrelease or not files or all(f.get("yanked") for f in files):
            return
        if v > Version(info.get("version") or "0"):
            info["version"] = version
    except InvalidVersion:
        return


def get_pypi_version_info(package: str, version: str, ttl: int = IMMUTABLE_TTL) -> dict:
    """One release's metadata and files (cached: a published release doesn't
    change, but it can be yanked, so pass a shorter ``ttl`` to check that)."""
    key = f"pypi2:{package}:{version}"
    cached = cache_get(key, ttl)
    if cached is not None:
        return cached
    data = _slim_version(_fetch_json(PYPI_VERSION_API.format(package=package, version=version)))
    cache_set(key, data)
    return data


def recent_versions(package: str) -> list[str] | None:
    """The versions of a project's newest releases, newest first: at most
    40, yanked ones included. From PyPI's releases feed, a few KB where the
    project document can be megabytes. None when the feed can't be read."""
    key = f"pypi-feed:{package}"
    cached = cache_get(key)
    if cached is not None:
        return cached or None
    try:
        resp = http_get(PYPI_RELEASES_FEED.format(package=package), timeout=15, follow_redirects=True)
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    versions = feed_versions(resp.text)
    cache_set(key, versions)
    return versions or None


def feed_versions(xml_text: str) -> list[str]:
    """The item titles (the versions) of a PyPI releases feed."""
    # a document with a DTD is refused below, before parsing: no entity expansion
    import xml.etree.ElementTree as ET  # nosec B405
    if not xml_text or re.search(r"<!(?:DOCTYPE|ENTITY)", xml_text, re.IGNORECASE):
        return []
    try:
        root = ET.fromstring(xml_text)  # nosec B314
    except ET.ParseError:
        return []
    return [t for t in ((item.findtext("title") or "").strip() for item in root.iter("item")) if t]


def release_time(pypi_info: dict, version: str) -> float | None:
    """When ``version`` came out (its first file's upload), as a timestamp."""
    releases = pypi_info.get("releases") or {}
    files = releases.get(version)
    if files is None:
        from packaging.version import InvalidVersion, Version
        try:
            want = Version(version)
            files = next((f for v, f in releases.items() if _version_or_none(v) == want), None)
        except InvalidVersion:
            files = None
    times = [f["upload_time"] for f in files or [] if f.get("upload_time")]
    if not times:
        return None
    try:
        t = datetime.fromisoformat(min(times).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def _version_or_none(v: str):
    from packaging.version import InvalidVersion, Version
    try:
        return Version(v)
    except InvalidVersion:
        return None


# A cached copy of a project's notes made before its latest release can't
# describe that release. collect_changes records when the target version
# came out, per repository and per package, and the notes caches are read
# with that as ``since``. Notes are often written or edited in the hours
# after a release, so a copy from that window is refreshed once it is over.
RELEASE_GRACE = 6 * 3600
_fresh_after: dict[str, float] = {}
_fresh_lock = threading.Lock()


def note_release(scope: str, released: float | None) -> None:
    """Cached notes for ``scope`` ("owner/repo" or "pkg:name") written
    before ``released`` (plus the grace period, once it has passed) are stale."""
    if released is None:
        return
    floor = released + RELEASE_GRACE if time.time() >= released + RELEASE_GRACE else released
    with _fresh_lock:
        if floor > _fresh_after.get(scope, 0.0):
            _fresh_after[scope] = floor


def _since(scope: str) -> float | None:
    return _fresh_after.get(scope)


def get_available_versions(package: str) -> list[str]:
    """Get all available versions for a package."""
    info = get_pypi_info(package)
    return list(info.get("releases", {}).keys())


def get_current_version(package: str) -> str:
    """Get the latest version of a package on PyPI."""
    info = get_pypi_info(package)
    return info["info"]["version"]


# what GitHub allows: owners are 1-39 letters, digits and single hyphens;
# repository names letters, digits, '.', '_' and '-' (but not "." or "..")
_GH_OWNER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GH_REPO = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_GH_REF = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._/ -]{1,300}$")


def valid_repo(owner: str, repo: str) -> bool:
    """A real GitHub owner/repo, safe to put in a URL path."""
    return bool(_GH_OWNER.match(owner or "")) and bool(_GH_REPO.match(repo or "")) and repo not in (".", "..")


def _safe_path(path: str) -> bool:
    return bool(_SAFE_PATH.match(path)) and ".." not in path.split("/") and not path.startswith("/")


def extract_github_repo(pypi_info: dict) -> tuple[str, str] | None:
    """Try to find the GitHub owner/repo from PyPI metadata."""
    info = pypi_info.get("info", {})
    urls = []

    project_urls = info.get("project_urls") or {}
    # the source link first: "Funding" often points at github.com/sponsors/...
    preferred = ("source", "repository", "code", "github", "source code", "homepage", "home")
    ranked = sorted(project_urls.items(),
                    key=lambda kv: (0 if kv[0].strip().lower() in preferred else 1))
    for _label, val in ranked:
        if val:
            urls.append(val)

    home = info.get("home_page")
    if home:
        urls.append(home)

    pattern = re.compile(r"github\.com/([^/]+)/([^/\s#?]+)")
    for url in urls:
        m = pattern.search(url)
        if m and m.group(1).lower() not in ("sponsors", "orgs", "apps", "marketplace"):
            owner, repo = m.group(1), m.group(2)
            if repo.endswith(".git"):
                repo = repo[: -len(".git")]
            if valid_repo(owner, repo):
                return owner, repo
    return None


_TOKEN = re.compile(r"^[A-Za-z0-9_]{20,255}$")
_found_token: list = []  # [token or None] once looked up: gh is asked once per run


def gh_cli_token(project_dir: str | None = None) -> str | None:
    """The token of the GitHub CLI (``gh auth token``), if it is installed
    and signed in: GitHub allows 5,000 API requests an hour with it, 60
    without. Asked once per run; never a ``gh`` inside the current or
    project directory (Windows looks there first, and the project may be
    someone else's); off with PYUPCHECK_NO_GH_AUTH=1."""
    if _found_token:
        return _found_token[0]
    token = None
    import shutil

    # gh, found on PATH and run without a shell, with a fixed argument list
    import subprocess  # nosec B404
    exe = None if os.environ.get("PYUPCHECK_NO_GH_AUTH") else shutil.which("gh")
    if exe:
        real = os.path.realpath(exe)
        here = [os.path.realpath(d) for d in (os.getcwd(), project_dir) if d]
        if not any(real == d or real.startswith(d + os.sep) for d in here):
            try:
                out = subprocess.run([real, "auth", "token", "--hostname", "github.com"],  # nosec B603
                                     capture_output=True, text=True, timeout=5, check=False)
                candidate = out.stdout.strip()
                if out.returncode == 0 and _TOKEN.match(candidate):
                    token = candidate
            except (OSError, subprocess.SubprocessError, ValueError):
                token = None
    _found_token.append(token)
    return token


def github_token_for(explicit: str | None) -> str | None:
    """The token to use: --github-token / GITHUB_TOKEN, else GH_TOKEN, else
    the GitHub CLI's. It is only ever sent to GitHub's own hosts."""
    return explicit or os.environ.get("GH_TOKEN") or gh_cli_token()


# When anonymous API requests are rate limited: the time GitHub says the
# limit resets. Until then the releases feed is read instead of spending
# requests on 403s.
_api_exhausted: list = []
# anonymous API requests left this hour, as GitHub last reported
_api_remaining: list = [None]
_API_RESERVE = 25  # kept for release notes: a repository listing only saves probes


def _exhausted() -> bool:
    return bool(_api_exhausted) and time.time() < _api_exhausted[-1]


def _track_api(resp, anonymous: bool) -> None:
    """Note what an anonymous API response says about the hourly budget."""
    if not anonymous:
        return
    headers = getattr(resp, "headers", None) or {}
    left = headers.get("x-ratelimit-remaining")
    if left is not None and str(left).isdigit():
        _api_remaining[0] = int(left)
    if resp.status_code in (403, 429):
        reset = headers.get("x-ratelimit-reset")
        _api_exhausted.append(int(reset) if reset is not None and str(reset).isdigit()
                              else time.time() + 3600)


def _can_spend_anonymous() -> bool:
    left = _api_remaining[0]
    return not _exhausted() and (left is None or left > _API_RESERVE)


def _releases_feed_cached(owner: str, repo: str) -> list[dict]:
    """The releases feed (the latest releases only), cached for a day under
    its own key, so the API's full list replaces it once the limit resets."""
    key = f"gh-feed:{owner}/{repo}"
    cached = cache_get(key, DEFAULT_TTL, since=_since(f"{owner}/{repo}"))
    if cached is not None:
        return cached
    feed = fetch_releases_feed(owner, repo)
    if feed:
        cache_set(key, feed)
    return feed


def fetch_github_releases(owner: str, repo: str, token: str | None = None) -> list[dict]:
    """Fetch releases from GitHub (cached)."""
    if not valid_repo(owner, repo):
        return []
    key = f"gh-releases:{owner}/{repo}"
    cached = cache_get(key, NOTES_TTL, since=_since(f"{owner}/{repo}"))
    if cached is not None:
        return cached

    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif _exhausted():
        feed = _releases_feed_cached(owner, repo)
        if feed:
            return feed
        raise RuntimeError("HTTP 403: GitHub API rate limit reached")

    releases: list[dict] = []
    page = 1
    while page <= 5:  # cap at 5 pages
        url = f"{GITHUB_RELEASES_API.format(owner=owner, repo=repo)}?per_page=50&page={page}"
        resp = http_get(url, headers=headers, timeout=15, follow_redirects=True)
        if resp.status_code in (401, 403) and "Authorization" in headers:
            # an expired/invalid token must not block a public repo: retry anonymously
            headers.pop("Authorization")
            resp = http_get(url, headers=headers, timeout=15, follow_redirects=True)
        _track_api(resp, anonymous="Authorization" not in headers)
        if resp.status_code != 200:
            if page == 1 and resp.status_code in (401, 403, 429):
                # rate limited: the releases feed isn't, though it only has
                # the latest releases. If that fails too, say so rather than
                # "no breaking changes"
                feed = _releases_feed_cached(owner, repo)
                if feed:
                    return feed
                resp.raise_for_status()
            return releases  # a page failed: what came, but not cached as all of them
        batch = resp.json()
        if not isinstance(batch, list):
            return releases  # not a listing: as a failed page
        if not batch:
            break  # past the last page; on the first, the project has none
        # only what is read of each, not its author, assets and links
        releases.extend({k: r.get(k) for k in ("tag_name", "name", "body")} for r in batch if isinstance(r, dict))
        page += 1
    # none is an answer too: asked again only after a new release, not every run
    cache_set(key, releases)
    return releases


GITHUB_RELEASES_FEED = "https://github.com/{owner}/{repo}/releases.atom"


def fetch_releases_feed(owner: str, repo: str) -> list[dict]:
    """The latest releases from the Atom feed (no API rate limit)."""
    try:
        resp = http_get(GITHUB_RELEASES_FEED.format(owner=owner, repo=repo), timeout=15, follow_redirects=True)
    except Exception:
        return []
    if resp.status_code != 200:
        return []
    return parse_releases_feed(resp.text)


# ── code and markup in release notes ─────────────────────────────────────────
#
# Release notes show code: reST literal blocks (a paragraph ending in "::"),
# code directives, doctests, markdown fences. Read as prose, a line of code
# becomes a change of its own ("response.headers.setdefault(...)" removed),
# and a fence's closing ``` reads as a heading's underline. So code is left
# out before the notes are split into items, its lines kept as blank ones so
# that items end where they ended. A directive's markup goes too; Sphinx's
# version notes read as Sphinx renders them.


def _for_sibling(entry: "ChangeEntry", package: str) -> bool:
    """Is this note tagged only for other packages of the family
    ``package`` belongs to (``opentelemetry-sdk`` when checking
    ``opentelemetry-api``)? Those are about the other package."""
    if not entry.packages:
        return False
    me = _dist_key(package)
    family = me.split("-")[0]
    return all(t != me and t.split("-")[0] == family for t in entry.packages)


CHANGELOG_FILENAMES = [
    "CHANGES.rst", "CHANGELOG.rst", "CHANGELOG.md", "CHANGES.md",
    "CHANGES", "CHANGELOG", "HISTORY.rst", "HISTORY.md",
    "RELEASE_NOTES.md", "NEWS.rst", "NEWS.md",
    "CHANGES.txt", "CHANGELOG.txt", "HISTORY.txt", "NEWS", "NEWS.txt", "HISTORY",
]


PROBE_JOBS = 6  # concurrent probes per lookup (check-all runs packages in parallel too)


def _parallel(fn, items: list) -> list:
    """fn over items concurrently, results in the items' order; an exception
    is returned in place of its result. Lookups probe many candidate paths
    that mostly don't exist, and waiting for each 404 in turn was most of a
    cold check's time."""
    if len(items) <= 1:
        out = []
        for it in items:
            try:
                out.append(fn(it))
            except Exception as e:
                out.append(e)
        return out
    from concurrent.futures import ThreadPoolExecutor

    def safe(it):
        try:
            return fn(it)
        except Exception as e:
            return e

    with ThreadPoolExecutor(max_workers=min(PROBE_JOBS, len(items))) as pool:
        return list(pool.map(safe, items))


def fetch_raw_changelog(owner: str, repo: str, token: str | None = None) -> str | None:
    """Try to fetch the raw changelog file from GitHub (cached). Which file
    it is, or that there is none, is remembered longer than its text: a
    refresh then asks for that one file instead of probing every name."""
    if not valid_repo(owner, repo):
        return None
    scope = f"{owner}/{repo}"
    key = f"gh-changelog4:{scope}"
    cached = cache_get(key, NOTES_TTL, since=_since(scope))
    if cached is not None:
        return cached or None
    where_key = f"gh-changelog-at:{scope}"
    where = cache_get(where_key, LOCATION_TTL)
    if where == "" and cache_get(where_key, NOTES_TTL) == "":
        return None  # none at the root, checked this week
    if where:
        try:
            text = _raw(owner, repo, where)
        except Exception:
            text = None
        if text:
            text, certain = _changelog_in(owner, repo, text)
            if certain:
                cache_set(key, text)
            return text

    # Public files need no token, and a bad token turns them into 404s, so go
    # anonymous first and only use the token as a fallback (private repos).
    attempts: list[dict[str, str]] = [{}]
    if token:
        attempts.append({"Authorization": f"Bearer {token}"})

    errors = 0
    names = list(CHANGELOG_FILENAMES)
    listed = repo_files(owner, repo)
    if listed is not None:
        names = [n for n in names if n in listed or not _LISTED.search(n)]
    urls = [f"https://raw.githubusercontent.com/{owner}/{repo}/{DEFAULT_BRANCH}/{fname}" for fname in names]
    for headers in attempts:
        # all at once; the first in preference order that exists wins
        results = _parallel(lambda u, h=headers: http_get(u, headers=h, timeout=10, follow_redirects=True), urls)
        failed = 0  # names before the one found that couldn't be read: one may be the changelog
        for fname, resp in zip(names, results, strict=True):
            if isinstance(resp, Exception) or resp.status_code not in (200, 404, 400):
                failed += 1
            elif resp.status_code == 200 and len(resp.text) > 50:
                text, certain = _changelog_in(owner, repo, resp.text)
                if not failed:
                    cache_set(where_key, fname)
                    if certain:
                        cache_set(key, text)
                return text
        errors += failed
    if errors:
        # don't cache: a transient failure must not hide the changelog for days
        raise RuntimeError(f"{errors} changelog fetches failed")
    cache_set(key, "")
    cache_set(where_key, "")
    return None


# Projects that keep one release-notes file per version in their docs.
# {v} is the full version (2.0.0); sectioned files covering a whole series
# use {major}{minor}. Probed in order; the first that exists is remembered.
DOCS_NOTES_PATTERNS = [
    "doc/source/release/{v}-notes.rst",      # numpy, scipy
    "doc/release/{v}-notes.rst",
    "doc/source/whatsnew/v{v}.rst",          # pandas
    "docs/releasenotes/{v}.rst",             # Pillow
    "docs/release-notes/{v}.md",
    "docs/release-notes/{v}.rst",
    "docs/changelog/{v}.md",
    "docs/whatsnew/{v}.rst",
    "doc/release/release_{v}.rst",           # NetworkX
    "docs/releases/{v}.txt",                 # Django (two-part names for x.y.0)
    "docs/releases/{v}.rst",
    "docs/releases/v{v}.rst",                # tornado
    "docs/source/release-notes/{v}.rst",     # flake8
    "docs/release-notes/v{v}.rst",
]
DOCS_SERIES_PATTERNS = [
    "doc/build/changelog/changelog_{major}{minor}.rst",  # SQLAlchemy
    "doc/whats_new/v{major}.{minor}.rst",                # scikit-learn
    "docs/whatsnew/{major}.{minor}.rst",                 # astropy
    "doc/whatsnew/{major}.{minor}.rst",
    "docs/source/whatsnew/version{major}.rst",           # IPython
]
DOCS_CHANGELOG_FILES = [
    "docs/changelog.md", "docs/changelog.rst", "docs/changes.rst", "docs/changes.md",
    "docs/history.rst", "docs/history.md", "docs/news.rst", "docs/release-notes.md",
    "docs/release_notes.md", "docs/source/changelog.rst", "doc/changelog.rst",
    "docs/CHANGELOG.md", "doc/source/changelog.rst",
    "doc/en/changelog.rst", "docs/source/history.rst", "docs/versionhistory.rst", "docs/whatsnew.rst",
    "docs/source/whatsnew.rst", "doc/changes.rst", "docs/project/changelog.rst",
]


_CHANGELOG_LINK = re.compile(r"change|release|history|news|what'?s.?new", re.IGNORECASE)
_GITHUB_TREE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/tree/([^/]+)/(.+?)/?(?:[?#].*)?$")
_GITHUB_BLOB = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+?)(?:[?#].*)?$")
# a Read the Docs page: /<language>/<version>/<page>.html
_RTD_PAGE = re.compile(r"^(https?://[^/]+/[a-z]{2}(?:[-_][a-zA-Z]+)?/[^/]+/)(.+?)(?:\.html)?/?$")


def changelog_link_candidates(pypi_info: dict) -> list[str]:
    """Raw-text URLs to try for the changelog a project links from PyPI:
    a GitHub file as its raw content; a Sphinx docs page as the source
    Sphinx publishes next to it (``_sources/<page>.rst.txt``)."""
    urls = (pypi_info.get("info") or {}).get("project_urls") or {}
    out: list[str] = []
    for label, url in urls.items():
        if not isinstance(url, str):
            continue
        url = url.strip()
        m = _GITHUB_TREE.match(url)
        if m:
            # a package's folder in a monorepo (google-cloud-python/packages/google-auth):
            # its changelog is there, not at the repository root
            o, r, branch, path = m.groups()
            if not (valid_repo(o, r) and _GH_REF.match(branch) and _safe_path(path)):
                continue
            out += [f"https://raw.githubusercontent.com/{o}/{r}/{branch}/{path.rstrip('/')}/{f}"
                    for f in ("CHANGELOG.md", "CHANGES.md", "CHANGELOG.rst", "CHANGES.rst")]
            continue
        if not _CHANGELOG_LINK.search(label):
            continue
        m = _GITHUB_BLOB.match(url)
        if m:
            o, r, branch, path = m.groups()
            if not (valid_repo(o, r) and _GH_REF.match(branch) and _safe_path(path)):
                continue
            out.append(f"https://raw.githubusercontent.com/{o}/{r}/{branch}/{path}")
            continue
        if "github.com/" in url and url.rstrip("/").endswith("/releases"):
            continue  # GitHub releases: read through the API or the feed
        m = _RTD_PAGE.match(url)
        if m:
            root, page = m.groups()
            page = page.rstrip("/") or "index"
            out += [f"{root}_sources/{page}.rst.txt", f"{root}_sources/{page}.md.txt", f"{root}_sources/{page}.txt"]
        elif url.endswith(".html"):
            base, _, page = url.rpartition("/")
            stem = page[:-5]
            out += [f"{base}/_sources/{stem}.rst.txt", f"{base}/_sources/{stem}.md.txt"]
        elif re.search(r"\.(md|rst|txt)$", url):
            out.append(url)
    # links anyone can publish: only https to a public host (http.check_url
    # enforces the same on every request and redirect)
    return [u for u in dict.fromkeys(out) if u.startswith("https://")]


# What a changelog link answers when nothing is there: remembered, not asked
# again for days. The shared index's builder leaves 403 out: sites also send
# it to machines in datacenters that they let people through to.
_NOTHING_THERE: tuple[int, ...] = (404, 400, 403)


def fetch_linked_changelog(package: str, pypi_info: dict) -> str | None:
    """The changelog the project links from PyPI, as text (cached)."""
    key = f"linked-changelog2:{package}"
    cached = cache_get(key, NOTES_TTL, since=_since(f"pkg:{package}"))
    if cached is not None:
        return cached or None
    errors = 0
    for url in changelog_link_candidates(pypi_info):
        try:
            resp = http_get(url, timeout=10, follow_redirects=True)
        except (httpx.TooManyRedirects, httpx.InvalidURL, httpx.UnsupportedProtocol, TooLarge):
            continue  # what the server always answers, not a passing failure
        except Exception:
            errors += 1  # a timeout or a dropped connection: ask again next run
            continue
        ctype = resp.headers.get("content-type", "")
        if resp.status_code == 200 and len(resp.text) > 50 and "html" not in ctype:
            cache_set(key, resp.text)
            return resp.text
        if resp.status_code not in _NOTHING_THERE:
            errors += 1
    if not errors:
        cache_set(key, "")
    return None


# GitHub's raw host resolves HEAD to the repository's default branch, whatever
# it is called (main, master, trunk...)
DEFAULT_BRANCH = "HEAD"

# set from collect_changes: lets a lookup list a repository's files once
# instead of probing for each candidate path
_github_token: str | None = None
_LISTED = re.compile(r"(?i)(change|histor|news|release|what'?s.?new|migrat|upgrad|api_changes)")


_POINTER_PATH = re.compile(r"(?:github\.com/[^/\s]+/[^/\s]+/blob/[^/\s]+/|(?<![\w/:.]))"
                           r"((?:[\w.-]+/)*[\w.-]+\.(?:rst|md|txt))\b")


def _follow_pointer(owner: str, repo: str, text: str) -> str | None:
    """A short changelog that only says where the real one is ("The
    changelog is in doc/en/changelog.rst"): that file, if it's in the repo.
    Raises when a file it names couldn't be read."""
    if len(text) > 1000:
        return None
    failed: Exception | None = None
    for path in _POINTER_PATH.findall(text):
        if path.lower().startswith(("readme", "license")):
            continue
        try:
            target = _raw(owner, repo, path)
        except Exception as e:
            failed = failed or e
            continue
        if target and len(target) > len(text):
            return target
    if failed is not None:
        raise failed
    return None


_NOTES_LINK = re.compile(r"(?i)https?://\S*?(?:change|histor|news|release[-_]?notes|what'?s.?new)")
_URL = re.compile(r"\(?<?https?://\S+")
_ITEM = re.compile(r"\s*(?:[-*+]|\d+[.)]|#{1,6})\s+(.*)")


def _words(text: str) -> int:
    """Words besides links and markup."""
    return len(re.sub(r"[\[\]()<>*_`:\\#]", " ", _URL.sub(" ", text)).split())


def _points_elsewhere(body: str) -> bool:
    """Does a release only link to its notes? Flask's say what kind of
    release it is, then "Changes: https://flask.palletsprojects.com/en/3.0.x/
    changes/#version-3-0-0"; websockets' say "See https://websockets.
    readthedocs.io/en/stable/project/changelog.html for details." Their
    changes are in the changelog. A list item (with the lines it wraps onto)
    that says more than a link and its label is notes, and so is prose
    longer than a sentence or two: hypothesis writes its notes there."""
    if not _NOTES_LINK.search(body):
        return False
    items: list[list[str]] = []
    item: list[str] | None = None
    for line in body.splitlines():
        m = _ITEM.match(line)
        if m:
            item = [m.group(1)]
            items.append(item)
        elif item is not None and line[:1].isspace() and line.strip():
            item.append(line)
        else:
            item = None
    if items:
        return all(_words(" ".join(it)) <= 3 for it in items)
    return _words(body) <= 25


def _changelog_in(owner: str, repo: str, text: str) -> tuple[str, bool]:
    """The changelog a file holds, or the one it points to; and whether
    that's certain: not when a file it names couldn't be read, as the text
    may then be only the pointer."""
    try:
        return _follow_pointer(owner, repo, text) or text, True
    except Exception:
        return text, False


_LISTING_MAX_BYTES = 3 * 1024 * 1024  # a bigger tree (a monorepo) is probed instead
_MEMO_SECONDS = 600
_files_memo: dict[str, tuple[float, set | None]] = {}
_files_locks: dict[str, threading.Lock] = {}
_files_guard = threading.Lock()


def repo_files(owner: str, repo: str) -> set | None:
    """The repository's changelog-like files (paths that look like release
    notes), from one GitHub API call (cached). None when unknown: callers
    then probe for each candidate.

    Without a token the call comes out of GitHub's 60 anonymous requests an
    hour, so it is made only while enough are left for release notes. One
    thread asks per repository, and the answer, a refusal included, is kept
    for the run: each probe of a lookup used to ask again, hundreds of
    requests GitHub then refused."""
    if not valid_repo(owner, repo):
        return None
    scope = f"{owner}/{repo}"
    with _files_guard:
        lock = _files_locks.setdefault(scope, threading.Lock())
    with lock:
        hit = _files_memo.get(scope)
        if hit is not None and time.monotonic() - hit[0] < _MEMO_SECONDS:
            return hit[1]
        files = _list_repo_files(owner, repo)
        _files_memo[scope] = (time.monotonic(), files)
        return files


def _list_repo_files(owner: str, repo: str) -> set | None:
    scope = f"{owner}/{repo}"
    big_key = f"gh-files-big:{scope}"
    if cache_get(big_key, LOCATION_TTL):
        return None  # too big to list: probe instead
    key = f"gh-files:{scope}"
    cached = cache_get(key, NOTES_TTL, since=_since(scope))
    if cached is not None:
        return set(cached) if isinstance(cached, list) else None
    headers = {"Accept": "application/vnd.github+json"}
    if _github_token:
        headers["Authorization"] = f"Bearer {_github_token}"
    elif not _can_spend_anonymous():
        return None
    try:
        resp = http_get(f"https://api.github.com/repos/{scope}/git/trees/HEAD?recursive=1",
                        max_bytes=_LISTING_MAX_BYTES, headers=headers, timeout=20)
    except TooLarge:
        cache_set(big_key, True)
        return None
    except Exception:
        return None
    _track_api(resp, anonymous="Authorization" not in headers)
    if resp.status_code != 200:
        return None
    data = resp.json()
    if data.get("truncated"):
        cache_set(big_key, True)
        return None
    files = sorted(t["path"] for t in data.get("tree", [])
                   if t.get("type") == "blob" and _LISTED.search(t.get("path", "")))
    cache_set(key, files)
    return set(files)


def _raw(owner: str, repo: str, path: str, branch: str = DEFAULT_BRANCH) -> str | None:
    """Fetch a public file from GitHub; None if it doesn't exist. Raises on
    network errors so callers can report them."""
    if not (valid_repo(owner, repo) and _GH_REF.match(branch) and _safe_path(path)):
        return None  # names from metadata or release notes: never odd URL paths
    listed = repo_files(owner, repo)
    if listed is not None and _LISTED.search(path) and path not in listed:
        return None  # the listing says it isn't there: no request
    # a file found once is read from the cache after that: following a
    # pointer, finding the docs layout and reading it each fetched pytest's
    # half-megabyte changelog again
    key = f"gh-raw:{owner}/{repo}/{path}" if branch == DEFAULT_BRANCH else None
    if key:
        known = cache_get(key, NOTES_TTL, since=_since(f"{owner}/{repo}"))
        if known:
            return known
    url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
    resp = http_get(url, timeout=10, follow_redirects=True)
    if resp.status_code == 200 and len(resp.text) > 50:
        if key:
            cache_set(key, resp.text)
        return resp.text
    if resp.status_code in (404, 400):
        return None
    resp.raise_for_status()
    return None


def _versions_between(pypi_info: dict, current: str, target: str) -> list[str]:
    """Final releases in (current, target], oldest first."""
    from packaging.version import InvalidVersion, Version
    try:
        lo, hi = Version(current), Version(target)
    except InvalidVersion:
        return []
    out = []
    for ver in (pypi_info.get("releases") or {}):
        try:
            v = Version(ver)
        except InvalidVersion:
            continue
        if not v.is_prerelease and not v.is_devrelease and lo < v <= hi:
            out.append(v)
    return [str(v) for v in sorted(out)]


def _docs_versions(pypi_info: dict, current: str, target: str, lookback) -> list[str]:
    """Versions whose per-version docs notes to read: the upgrade range, plus
    (with lookback) the x.y.0 releases of the current major series, where
    deprecations, their replacements and their removal dates are usually
    announced. ``lookback`` True reads them all, a number the last that many."""
    versions = _versions_between(pypi_info, current, target)
    if not lookback:
        return versions
    from packaging.version import InvalidVersion, Version
    try:
        cur = Version(current)
    except InvalidVersion:
        return versions
    earlier = []
    for ver in (pypi_info.get("releases") or {}):
        try:
            v = Version(ver)
        except InvalidVersion:
            continue
        if v.major == cur.major and v.micro == 0 and not v.is_prerelease and v <= cur:
            earlier.append(v)
    earlier = sorted(earlier)
    if lookback is not True and isinstance(lookback, int):
        earlier = earlier[-lookback:]
    return [str(v) for v in earlier] + [v for v in versions if v not in {str(e) for e in earlier}]


def _three_part(v: str) -> str:
    parts = v.split(".")
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts[:3]) if all(p.isdigit() for p in parts[:3]) else v


def _short_version(v: str) -> str:
    """4.0.0 -> 4.0 (Django names x.y.0 notes 'x.y'); other versions unchanged."""
    parts = v.split(".")
    return ".".join(parts[:2]) if len(parts) >= 3 and parts[2] == "0" else v


def fetch_docs_release_notes(owner: str, repo: str, versions: list[str],
                             max_files: int = 40, seen: set | None = None) -> list[ChangeEntry] | None:
    """Release notes kept in the project's docs instead of a root CHANGES file.

    Returns None when the project has no recognised docs layout.
    """
    if not versions:
        return None
    key = f"docs-layout7:{owner}/{repo}"
    layout = cache_get(key, LOCATION_TTL)
    if layout == "":
        layout = cache_get(key, NOTES_TTL)  # "none" is looked at again weekly
    probe = _three_part(versions[-1])
    if layout is None:
        layout = ""
        from packaging.version import Version
        tv = Version(versions[-1])
        short = _short_version(versions[-1])
        candidates = [("version", p, p.format(v=form)) for p in DOCS_NOTES_PATTERNS
                      for form in dict.fromkeys([probe, short])]
        candidates += [("series", p, p.format(major=tv.major, minor=tv.minor)) for p in DOCS_SERIES_PATTERNS]
        candidates += [("file", p, p) for p in DOCS_CHANGELOG_FILES]
        found = _parallel(lambda c: _raw(owner, repo, c[2]), candidates)
        failed: Exception | None = None  # a probe before the one found: it may have come first
        for (kind, pattern, _path), text in zip(candidates, found, strict=True):
            if isinstance(text, Exception):
                failed = failed or text
            elif text is not None:
                layout = f"{kind}|{pattern}"
                break
        if failed is None:
            cache_set(key, layout)
        elif not layout:
            raise failed  # a failed probe isn't proof there's no layout
    if not layout:
        return None

    kind, pattern = layout.split("|", 1)
    entries: list[ChangeEntry] = []
    if kind == "version":
        get = _prefetch(owner, repo, [pattern.format(v=form) for v in versions[-max_files:]
                                      for form in dict.fromkeys([_three_part(v), _short_version(v)])])
        for v in versions[-max_files:]:
            for form in dict.fromkeys([_three_part(v), _short_version(v)]):
                text = get(pattern.format(v=form))
                if text:
                    entries.extend(parse_changelog_text(text, v))
                    if seen is not None:
                        seen.add(v)
                    break
    elif kind == "series":
        from packaging.version import Version
        series = sorted({(Version(v).major, Version(v).minor) for v in versions})
        for major, minor in series[-max_files:]:
            text = _cached_raw(owner, repo, pattern.format(major=major, minor=minor))
            if text:
                entries.extend(parse_sectioned_changelog(text, repo, seen))
    else:
        text = _cached_raw(owner, repo, pattern)
        if text:
            entries.extend(parse_sectioned_changelog(text, repo, seen))
    return entries


# Migration guides: per series ({major}{minor} / {major}_{minor}), per
# version with a fixed section ({v}, e.g. Matplotlib's removals.rst), or one
# guide for a major-version jump.
MIGRATION_SERIES = [
    "doc/source/numpy_{major}_{minor}_migration_guide.rst",   # NumPy 2.0
    "doc/build/changelog/migration_{major}{minor}.rst",        # SQLAlchemy 2.0
]
MIGRATION_PER_VERSION = [
    ("doc/api/prev_api_changes/api_changes_{v}/removals.rst", "removed"),        # Matplotlib
    ("doc/api/prev_api_changes/api_changes_{v}/deprecations.rst", "deprecated"),
]
MIGRATION_MAJOR = ["docs/migration.md", "docs/migration.rst", "docs/migration_guide.md",
                   "MIGRATION.md", "docs/upgrading.md"]


def fetch_migration_guides(owner: str, repo: str, current: str, target: str,
                           versions: list[str]) -> list[ChangeEntry]:
    """Changes described in migration guides rather than release notes.
    Each guide's entries are dated to the release it is about."""
    from packaging.version import InvalidVersion, Version
    try:
        cur, tgt = Version(current), Version(target)
    except InvalidVersion:
        return []
    entries: list[ChangeEntry] = []
    series = sorted({(Version(v).major, Version(v).minor) for v in versions})
    # Each of these layouts is one project's. Look for it cheaply before
    # probing it once per release in the upgrade: that was 40 requests for
    # a fastapi upgrade that can't have any of these files.
    plan: list[tuple[str, str, str | None]] = []  # path, release it's dated to, section
    numpy_guide, sqlalchemy_guide = MIGRATION_SERIES
    plan += [(numpy_guide.format(major=ma, minor=mi), f"{ma}.{mi}.0", None)
             for ma, mi in series if mi == 0]  # NumPy: one per major release
    if series and _exists(owner, repo, f"doc/build/changelog/changelog_{tgt.major}{tgt.minor}.rst"):
        # SQLAlchemy: one per series, next to that series' changelog
        plan += [(sqlalchemy_guide.format(major=ma, minor=mi), f"{ma}.{mi}.0", None) for ma, mi in series]
    # Matplotlib: a folder per feature release; the newest one says whether
    # the project has them
    minors = [v for v in versions[-20:] if Version(v).micro == 0]
    if len(minors) > 1 and not any(_exists(owner, repo, p.format(v=_three_part(minors[-1])))
                                   for p, _k in MIGRATION_PER_VERSION):
        minors = []
    plan += [(p.format(v=_three_part(v)), v, kind) for v in minors for p, kind in MIGRATION_PER_VERSION]
    major_guides = MIGRATION_MAJOR if tgt.major > cur.major else []
    get = _prefetch(owner, repo, [p for p, _v, _k in plan] + major_guides)
    for path, ver, kind in plan:
        text = get(path)
        if text:
            entries.extend(parse_changelog_text(text, ver, default_section=kind) if kind
                           else parse_changelog_text(text, ver))
    if major_guides:
        # an unversioned guide describes the major jump ("Pydantic V1 -> V2")
        first_of_major = next((v for v in versions if Version(v).major == tgt.major), f"{tgt.major}.0.0")
        for path in MIGRATION_MAJOR:
            text = get(path)
            if text:
                entries.extend(parse_changelog_text(text, first_of_major))
                break
    return entries


def _prefetch(owner: str, repo: str, paths: list[str]):
    """Fetch these repository files concurrently; returns a lookup that
    gives each one's text (None if missing) and raises a fetch error only
    when that file is asked for, as a sequential fetch would have."""
    paths = list(dict.fromkeys(paths))
    got = dict(zip(paths, _parallel(lambda path: _cached_raw(owner, repo, path), paths), strict=True))

    def get(path: str) -> str | None:
        if path not in got:
            return _cached_raw(owner, repo, path)
        value = got[path]
        if isinstance(value, Exception):
            raise value
        return value
    return get


def _cached_raw(owner: str, repo: str, path: str) -> str | None:
    key = f"gh-raw:{owner}/{repo}/{path}"
    cached = cache_get(key, NOTES_TTL, since=_since(f"{owner}/{repo}"))
    if cached is not None:
        return cached or None
    text = _raw(owner, repo, path)
    cache_set(key, text or "")
    return text


def _exists(owner: str, repo: str, path: str) -> bool:
    """Is this file in the repository? (Its text is cached for the lookup.)"""
    try:
        return _cached_raw(owner, repo, path) is not None
    except Exception:
        return False


@dataclass
class ChangeReport:
    """Changelog changes plus an honest account of where they came from."""
    entries: list[ChangeEntry]
    sources_ok: list[str]
    sources_failed: list[str]
    skipped_unversioned: int = 0
    # every parsed entry up to the target, not just those in the upgrade
    # range: a deprecation announced before your version still names the
    # replacement for an API removed inside the range
    history: list[ChangeEntry] = field(default_factory=list)
    # versions in the upgrade range whose release notes were read (with or
    # without breaking changes): none means the range's notes weren't found
    versions_read: list[str] = field(default_factory=list)

    @property
    def checked(self) -> bool:
        """True if at least one source was actually read."""
        return bool(self.sources_ok)


@lru_cache(maxsize=1)
def _releases_reader_id() -> str:
    """The parser's id, and this file's: what reads a project's releases
    (_read_releases, _points_elsewhere) is here, so a change to either reads
    them afresh."""
    with open(__file__, "rb") as f:
        return f"{_parser_id()}:{hashlib.sha256(f.read()).hexdigest()}"


def _read_releases(releases: list[dict], package: str, entries: list[ChangeEntry], seen: set) -> None:
    """Add the changes in a project's GitHub releases to ``entries``, and the
    versions whose notes they hold to ``seen``. Releases this code read
    before come back from one cache read: release by release, every check
    parsed hundreds of short notes again and read the parses of hundreds of
    long ones one at a time."""
    digest = hashlib.sha256(json.dumps([_releases_reader_id(), package]).encode())
    digest.update(json.dumps([[r.get("tag_name"), r.get("name"), r.get("body")] for r in releases]).encode())
    key = f"releases:{digest.hexdigest()}"
    kept = cache_get(key, NOTES_TTL)
    if isinstance(kept, dict):
        try:
            got, versions = _unkept(kept)
        except (TypeError, KeyError):
            pass  # not this code's: read afresh
        else:
            entries.extend(got)
            seen.update(versions)
            return
    start = len(entries)
    found: set = set()
    try:
        for rel in releases:
            tag = rel.get("tag_name", "") or rel.get("name", "")
            ver = version_from_tag(tag, package) or version_from_tag(rel.get("name", ""), package)
            body = rel.get("body", "") or ""
            if ver is None:
                # sectioned bodies still carry their own version headers
                entries.extend(parse_sectioned_changelog(body, package, found))
                continue
            if not _points_elsewhere(body):  # else the changelog has this release's notes
                found.add(ver)
            entries.extend(parse_changelog_text(body, ver))
    finally:
        seen.update(found)
    cache_set(key, {"entries": [asdict(e) for e in entries[start:]], "seen": list(found)})


def collect_changes(package: str, current_version: str, target_version: str,
                    github_token: str | None = None, lookback=3) -> ChangeReport:
    """Get breaking/deprecated changes between two versions, reporting which
    sources worked and which failed instead of silently returning nothing.

    ``lookback`` also reads the notes of feature releases before
    ``current_version`` (True: all of the current major series; a number:
    the last that many), for deprecations whose announced removal falls in
    the upgrade and for the replacements they name."""
    global _github_token
    github_token = github_token_for(github_token)
    if github_token:
        _github_token = github_token
    ok: list[str] = []
    failed: list[str] = []
    all_entries: list[ChangeEntry] = []
    versions_seen: set = set()  # versions whose notes were read, changes or not
    # the docs thread's own, added once it is done: shared, the changelog
    # file was read or not depending on which thread finished first, and
    # reading the set while that thread added to it could raise
    docs_seen: set = set()

    try:
        pypi_info = get_pypi_info(package)
    except Exception as e:
        return ChangeReport([], [], [f"PyPI metadata ({_short_err(e)})"])

    repo_info = extract_github_repo(pypi_info)
    shared_index.seed(package, repo_info)  # the shared index's copy of these notes, if it has one
    # notes cached before the target came out can't describe it
    released = release_time(pypi_info, target_version)
    note_release(f"pkg:{package}", released)
    if repo_info:
        note_release(f"{repo_info[0]}/{repo_info[1]}", released)
    in_range = _versions_between(pypi_info, current_version, target_version)
    # the sources don't depend on each other: fetch them together, then
    # combine them in a fixed order
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        if repo_info:
            owner, repo = repo_info
            f_releases = pool.submit(fetch_github_releases, owner, repo, token=github_token)
            f_docs = pool.submit(fetch_docs_release_notes, owner, repo,
                                 _docs_versions(pypi_info, current_version, target_version, lookback),
                                 seen=docs_seen)
            f_guides = pool.submit(fetch_migration_guides, owner, repo, current_version, target_version,
                                   in_range)
        f_desc = pool.submit(get_pypi_version_info, package, target_version)

        if repo_info:
            try:
                releases = f_releases.result()
                if releases:
                    ok.append("GitHub releases")
                _read_releases(releases, package, all_entries, versions_seen)
            except Exception as e:
                failed.append(f"GitHub releases ({_short_err(e)})")

            if not all_entries or not _covers(versions_seen, in_range, current_version, target_version):
                # no releases on GitHub, or not for every release in this
                # upgrade (many projects tag without writing release notes,
                # or publish only some releases there)
                try:
                    raw = fetch_raw_changelog(owner, repo, token=github_token)
                    if raw:
                        ok.append("changelog file")
                        all_entries.extend(parse_sectioned_changelog(raw, package, versions_seen))
                except Exception as e:
                    failed.append(f"changelog file ({_short_err(e)})")

            # release notes in docs/ are often far more detailed than the root
            # CHANGES file (Pillow, NumPy, pandas), so read them too
            try:
                docs = f_docs.result()
                versions_seen |= docs_seen
                if docs is not None:
                    ok.append("docs release notes")
                    all_entries.extend(docs)
            except Exception as e:
                failed.append(f"docs release notes ({_short_err(e)})")
            try:
                guides = f_guides.result()
                if guides:
                    ok.append("migration guide")
                    all_entries.extend(guides)
            except Exception as e:
                failed.append(f"migration guide ({_short_err(e)})")

        if not all_entries or not _covers(versions_seen, in_range, current_version, target_version):
            # GitHub didn't cover this upgrade: the changelog the project links from PyPI
            try:
                linked = fetch_linked_changelog(package, pypi_info)
                if linked:
                    entries = parse_sectioned_changelog(linked, package, versions_seen)
                    if entries:
                        ok.append("linked changelog")
                        all_entries.extend(entries)
            except Exception as e:
                failed.append(f"linked changelog ({_short_err(e)})")

        try:
            ver_info = f_desc.result()
            desc = ver_info.get("info", {}).get("description", "")
            ok.append("PyPI description")
            if desc:
                all_entries.extend(parse_sectioned_changelog(desc, package, versions_seen))
        except Exception as e:
            failed.append(f"PyPI description ({_short_err(e)})")

    from packaging.version import InvalidVersion, Version

    try:
        v_current = Version(current_version)
        v_target = Version(target_version)
    except InvalidVersion:
        failed.append(f"version range ({current_version} -> {target_version} not PEP 440)")
        return ChangeReport([], ok, failed)

    # a changelog several packages share (opentelemetry-python): notes
    # tagged for another of them are about that one
    all_entries = [e for e in all_entries if not _for_sibling(e, package)]
    all_entries = _promote_swept_deprecations(all_entries, v_current, v_target)
    all_entries = _promote_scheduled_removals(all_entries, v_current, v_target)
    all_entries = _promote_named_removals(all_entries, v_current, v_target)

    filtered: list[ChangeEntry] = []
    seen = set()
    skipped = 0
    for entry in all_entries:
        try:
            v_entry = Version(entry.version)
        except InvalidVersion:
            # unknown version: we can't tell if it's in range, so it's noise
            skipped += 1
            continue
        if v_current < v_entry <= v_target:
            key = (entry.kind, entry.api, entry.description)
            if key not in seen:
                seen.add(key)
                filtered.append(entry)

    history = []
    for entry in all_entries:
        try:
            if Version(entry.version) <= v_target:
                history.append(entry)
        except InvalidVersion:
            continue
    return ChangeReport(filtered, ok, failed, skipped, history,
                        sorted(v for v in versions_seen if _in_range(v, v_current, v_target)))


def _in_range(v: str, lo, hi) -> bool:
    from packaging.version import InvalidVersion, Version
    try:
        return lo < Version(v) <= hi
    except InvalidVersion:
        return False


def _seen_in_range(seen: set, current: str, target: str) -> bool:
    from packaging.version import InvalidVersion, Version
    try:
        lo, hi = Version(current), Version(target)
    except InvalidVersion:
        return bool(seen)
    return any(_in_range(v, lo, hi) for v in seen)


def _covers(seen: set, wanted: list[str], current: str, target: str) -> bool:
    """Were the notes of every release in the upgrade read? Without a list
    of releases, any release in the range counts."""
    if not wanted:
        return _seen_in_range(seen, current, target)
    from packaging.version import InvalidVersion, Version

    def norm(v: str):
        try:
            return Version(v)
        except InvalidVersion:
            return v
    have = {norm(v) for v in seen}
    return all(norm(v) in have for v in wanted)


def _has_in_range(entries: list[ChangeEntry], current: str, target: str) -> bool:
    from packaging.version import InvalidVersion, Version
    try:
        lo, hi = Version(current), Version(target)
    except InvalidVersion:
        return bool(entries)
    for e in entries:
        try:
            if lo < Version(e.version) <= hi:
                return True
        except InvalidVersion:
            continue
    return False


_DEPRECATES = re.compile(r"\bdeprecat(?!ion\s+warnings?\b)\w*", re.IGNORECASE)


def _deprecates(text: str, api: str) -> bool:
    """Is ``api`` deprecated by the sentence that names it? Not when the
    deprecation is in another sentence, or is only "a deprecation warning"
    about some behaviour ("``iri_to_uri`` shows a deprecation warning when
    passing bytes")."""
    name = api.rsplit(".", 1)[-1]
    for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z:`*(])", text):
        if _rx(rf"\b{re.escape(name)}\b").search(sent) and _DEPRECATES.search(sent):
            return True
    return False


def _explicitly_removed(entries: list[ChangeEntry]) -> dict[str, list]:
    """APIs whose own removal is in the notes, with the releases that say
    so. They went then, not in some sweep or on an announced schedule:
    jax.tree_util.tree_multimap in 0.3.16, long before 0.4.24's sweep;
    urllib3's HTTPResponse.getheaders() "will be removed in v2.1.0" but went
    in 2.6.0."""
    from packaging.version import InvalidVersion, Version

    gone: dict[str, list] = {}
    for e in entries:
        if e.kind == "removed" and e.confidence != "low" and not e.description.startswith("Removed in "):
            try:
                v = Version(e.version)
            except InvalidVersion:
                continue
            gone.setdefault(e.api, []).append(v)
            if "." in e.api:
                # under its last name too: "the ``encoding`` option" went
                # as json.encoding
                gone.setdefault(f"*.{e.api.rsplit('.', 1)[-1]}", []).append(v)
    return gone


def _removed_after(gone: dict[str, list], e: ChangeEntry) -> bool:
    """Do the notes say when ``e``, a deprecation, was actually removed?"""
    from packaging.version import InvalidVersion, Version

    try:
        v_dep = Version(e.version)
    except InvalidVersion:
        return False
    versions = [*gone.get(e.api, ()), *(gone.get(f"*.{e.api}", ()) if "." not in e.api else ())]
    return any(v >= v_dep for v in versions)


def _promote_swept_deprecations(entries: list[ChangeEntry], v_current, v_target) -> list[ChangeEntry]:
    """Many projects remove deprecated APIs with a single line ("Remove
    previously deprecated code.") instead of listing them. When such a sweep
    falls inside the upgrade range, every API deprecated before it is gone."""
    from packaging.version import InvalidVersion, Version

    sweeps = []
    for e in entries:
        # its list, if it has one, sums up ("JWS functionality") more than
        # it names: TimedJSONWebSignatureSerializer went in that sweep too
        if e.kind == "removed" and e.api == "unknown" and _SWEEP.search(e.description):
            try:
                v = Version(e.version)
            except InvalidVersion:
                continue
            if v_current < v <= v_target:
                sweeps.append(v)
    if not sweeps:
        return entries

    gone = _explicitly_removed(entries)
    # the latest release that still calls an API deprecated: a sweep in or
    # before it left it alone ("The deprecation period for the old names is
    # extended to 2.2" in the release whose sweep removed everything else)
    still: dict[str, Version] = {}
    for e in entries:
        if e.kind in ("deprecated", "renamed") and e.api != "unknown":
            try:
                v = Version(e.version)
            except InvalidVersion:
                continue
            # a bare name ("``filename`` is renamed to ``path``") stands for
            # any API it ends; a dotted one only for itself
            if e.api not in still or v > still[e.api]:
                still[e.api] = v
    out = list(entries)
    for e in entries:
        if e.kind != "deprecated" or e.api == "unknown" or e.confidence == "low" or _removed_after(gone, e):
            continue  # low: the item only mentions it, it isn't what was deprecated
        if not _deprecates(e.description, e.api) and not (e.context and _DEPRECATES.search(e.context)):
            continue  # "``f`` supports scrypt. Plain hash methods are deprecated"
        try:
            v_dep = Version(e.version)
        except InvalidVersion:
            continue
        # a sweep removes what its own deprecation window covers: the same
        # major series, or the one before for an x.0 release. Projects don't
        # keep deprecated code for decades ("Everything in ``wrappers`` is
        # deprecated" in Werkzeug 0.15 was gone long before 2.1's sweep)
        last_said = max(still.get(e.api, v_dep), still.get(e.api.rsplit(".", 1)[-1], v_dep)
                        if "." in e.api else v_dep)
        later = [v for v in sweeps if v > v_dep and v > last_said
                 and v_dep.major >= v.major - (1 if v.minor == 0 else 0)]
        if later:
            sweep_v = min(later)
            out.append(ChangeEntry(
                kind="removed", api=e.api, version=str(sweep_v),
                confidence="low" if e.confidence == "low" else "medium",
                description=f"Removed in {sweep_v} (deprecated in {e.version}: {clip(e.description, 200)})",
                replacement=e.replacement, exceptions=list(e.exceptions),
            ))
    return out


def _promote_named_removals(entries: list[ChangeEntry], v_current, v_target) -> list[ChangeEntry]:
    """A deprecation by its bare name ("``before_first_request`` is
    deprecated") whose removal the notes give under a fuller one
    ("``app.before_first_request`` ... removed" in 2.3.0): the bare name
    went then too, so code that calls it by any route breaks there."""
    from packaging.version import InvalidVersion, Version

    # removals that say the member itself went: "The `jax.Array.device_buffer`
    # ... methods have been removed", not "Non-integer arrays in
    # `scipy.special.factorial` ... now raise" (a behaviour) or
    # "`pydantic.tools.schema_of` replaced by `pydantic.deprecated.tools.schema_of`" (a move)
    gone: dict[str, list] = {}
    for r in entries:
        if r.kind != "removed" or r.confidence == "low" or "." not in r.api or r.description.startswith("Removed in "):
            continue
        last = r.api.rsplit(".", 1)[-1]
        if (r.replacement or "").rsplit(".", 1)[-1] == last or not _is_subject(r.description, last):
            continue
        try:
            gone.setdefault(last, []).append(Version(r.version))
        except InvalidVersion:
            continue
    have = {(e.api, e.version) for e in entries if e.kind == "removed"}
    out = list(entries)
    for e in entries:
        if e.kind != "deprecated" or "." in e.api or e.api == "unknown" or e.confidence == "low":
            continue
        try:
            v_dep = Version(e.version)
        except InvalidVersion:
            continue
        went = sorted(v for v in gone.get(e.api, ()) if v >= v_dep and v_current < v <= v_target)
        if went and (e.api, str(went[0])) not in have:
            have.add((e.api, str(went[0])))
            out.append(ChangeEntry(
                kind="removed", api=e.api, version=str(went[0]), confidence="medium",
                description=f"Removed in {went[0]} (deprecated in {e.version}: {clip(e.description, 200)})",
                replacement=e.replacement, exceptions=list(e.exceptions),
            ))
    return out


def _promote_scheduled_removals(entries: list[ChangeEntry], v_current, v_target) -> list[ChangeEntry]:
    """A deprecation that names its removal ("deprecated in 1.0 and will be
    removed in 1.2") is a removal in that version, whether or not that
    release's notes mention it again; many projects don't."""
    from packaging.version import InvalidVersion, Version

    gone = _explicitly_removed(entries)
    out = list(entries)
    for e in entries:
        if e.kind != "deprecated" or not e.removed_in or e.api == "unknown" or _removed_after(gone, e):
            continue
        try:
            v_rm, v_dep = Version(e.removed_in), Version(e.version)
        except InvalidVersion:
            continue
        if v_dep < v_rm and v_current < v_rm <= v_target:
            out.append(ChangeEntry(
                kind="removed", api=e.api, version=_three_part(e.removed_in),
                confidence=e.confidence,
                description=f"Removed in {e.removed_in} (deprecated in {e.version}: {clip(e.description, 200)})",
                replacement=e.replacement, exceptions=list(e.exceptions),
            ))
    return out


def _short_err(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, httpx.TimeoutException):
        return "timeout"
    if isinstance(e, httpx.HTTPError):
        return "network error"
    return type(e).__name__


def get_changes_between(package: str, current_version: str, target_version: str,
                        github_token: str | None = None) -> list[ChangeEntry]:
    """Get all breaking/deprecated changes between two versions."""
    return collect_changes(package, current_version, target_version, github_token).entries
