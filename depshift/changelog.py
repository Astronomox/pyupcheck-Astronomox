"""Fetch changelog and deprecation data for a package version."""

import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache

import httpx

from depshift.cache import DEFAULT_TTL, IMMUTABLE_TTL, LOCATION_TTL, NOTES_TTL, cache_get, cache_set
from depshift.http import TooLarge, http_get


@dataclass
class ChangeEntry:
    """A single breaking or deprecated API change."""
    kind: str  # "removed", "deprecated", "changed", "renamed"
    api: str  # the affected API path, e.g. "requests.get.verify"
    description: str
    version: str  # version where this change happened
    confidence: str = "medium"  # "high" (explicit section / strong phrase), "medium", "low"
    # "Deprecate the ``urls`` module, except for ``iri_to_uri``": members that stay
    exceptions: list[str] = field(default_factory=list)
    replacement: str | None = None  # suggested replacement API, when the text names one
    # a deprecation's announced removal ("will be removed in 1.2")
    removed_in: str | None = None
    # the parent item a nested one was listed under, when that is what says
    # what happened ("The old names are deprecated.")
    context: str | None = None
    # "`opentelemetry-sdk`: ..." in a changelog several packages share: the
    # packages the item is tagged for, if any
    packages: tuple[str, ...] = ()


def clip(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, at a word boundary, with
    an ellipsis when anything was cut."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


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


def fetch_project_json(package: str) -> dict:
    """PyPI's full project document, not cached: every file of every release."""
    return _fetch_json(PYPI_API.format(package=package))


def get_pypi_info(package: str, fresh: bool = False) -> dict:
    """A project's PyPI metadata, slimmed (cached; ``fresh`` asks PyPI again
    and refreshes the cache, for spotting new releases)."""
    key = f"pypi2:{package}"
    cached = None if fresh else cache_get(key)
    if cached is not None:
        return cached
    data = slim_project(fetch_project_json(package))
    cache_set(key, data)
    return data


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

    releases = []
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
            break
        batch = resp.json()
        if not batch:
            break
        releases.extend(batch)
        page += 1
    if releases:
        cache_set(key, releases)
    return releases


GITHUB_RELEASES_FEED = "https://github.com/{owner}/{repo}/releases.atom"
_ATOM = "{http://www.w3.org/2005/Atom}"


def html_to_text(html_text: str) -> str:
    """Release-note HTML as the Markdown-ish text the parser reads: headings
    stay headings, list items become "- " bullets, code keeps backticks."""
    import html as _html
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", html_text)
    t = re.sub(r"(?i)<h([1-6])[^>]*>", lambda m: "\n" + "#" * int(m.group(1)) + " ", t)
    t = re.sub(r"(?i)</h[1-6]>", "\n", t)
    t = re.sub(r"(?i)<li[^>]*>", "\n- ", t)
    t = re.sub(r"(?i)</?(?:code|tt)[^>]*>", "`", t)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</ul>|</ol>|</div>|</pre>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = _html.unescape(t)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_releases_feed(xml_text: str) -> list[dict]:
    """GitHub's releases Atom feed as release dicts (``tag_name``, ``name``,
    ``body``), like the API returns."""
    # a document with a DTD is refused below, before parsing: no entity expansion
    import xml.etree.ElementTree as ET  # nosec B405
    from urllib.parse import unquote
    # an Atom feed never needs a DTD: refusing one rules out entity-expansion
    # ("billion laughs") and external-entity tricks before the parser runs
    if not xml_text or re.search(r"<!(?:DOCTYPE|ENTITY)", xml_text, re.IGNORECASE):
        return []
    try:
        root = ET.fromstring(xml_text)  # nosec B314
    except ET.ParseError:
        return []
    out = []
    for entry in root.findall(f"{_ATOM}entry"):
        link = entry.find(f"{_ATOM}link")
        href = link.get("href", "") if link is not None else ""
        tag = unquote(href.rsplit("/tag/", 1)[-1]) if "/tag/" in href else ""
        title = (entry.findtext(f"{_ATOM}title") or "").strip()
        content = entry.findtext(f"{_ATOM}content") or ""
        out.append({"tag_name": tag or title, "name": title, "body": html_to_text(content)})
    return out


def fetch_releases_feed(owner: str, repo: str) -> list[dict]:
    """The latest releases from the Atom feed (no API rate limit)."""
    try:
        resp = http_get(GITHUB_RELEASES_FEED.format(owner=owner, repo=repo), timeout=15, follow_redirects=True)
    except Exception:
        return []
    if resp.status_code != 200:
        return []
    return parse_releases_feed(resp.text)


# headings that classify the bullet points beneath them. Not "migration": it
# titles whole guides ("Migration guide", "2.0 Migration - Core Usage") whose
# renames often keep working, and table headers like NumPy's "deprecated
# member | migration guideline"; the guide's own headings say what broke.
_BREAKING_HEADING = re.compile(
    r"\b(breaking|backwards?[- ]incompatible|incompatible|removals?|removed|expired|moved|"
    r"api changes|upgrade notes?)\b", re.IGNORECASE)
_DEPRECATION_HEADING = re.compile(r"\bdeprecat", re.IGNORECASE)
_BENIGN_HEADING = re.compile(
    r"\b(bug ?fix(es)?|fixe[sd]|features?|added|new|enhancements?|improvements?|"
    r"documentation|docs|internal|misc(ellaneous)?|performance|testing|tests|"
    r"dependencies|build|ci|chores?|refactor(ing)?)\b", re.IGNORECASE)

_MD_HEADING = re.compile(r"^\s*#{1,6}\s+(.*?)\s*#*\s*$")
_BOLD_HEADING = re.compile(r"^\s*(?:\*\*|__)(.+?)(?:\*\*|__):?\s*$")
# reST allows ` too, but nobody underlines with it, and it is a markdown fence
_RST_UNDERLINE = re.compile(r"^\s*([=\-~^\"'#*+])\1{2,}\s*$")
_COLON_HEADING = re.compile(r"^\s*([A-Z][\w /&-]{2,40}):\s*$")

# a removal to come: the API is still there ("``foo`` will be removed in 3.0")
_FUTURE_REMOVAL = re.compile(
    r"\b(?:will|shall)\s+be\s+(?:removed|dropped|deleted)|\bto\s+be\s+(?:removed|dropped)|"
    r"\b(?:scheduled|slated|planned|marked)\s+(?:for|to\s+be)\s+(?:removal|removed)", re.IGNORECASE)
# a removal from the docs, not from the API: "Consider ``X`` harmful and
# remove from docs", "Removed ``foo`` from the documentation"
_DOCS_REMOVAL = re.compile(
    r"\b(?:remov|delet|drop)\w*\b(?:[^.;:]{0,80}?)\bfrom\s+(?:the\s+)?(?:[\w-]+\s+){0,3}?"
    r"(?:docs?|documentation|readme|examples?|tutorials?|guides?|docstrings?)\b", re.IGNORECASE)
# "Include ``samesite`` and ``secure`` options when removing the session
# cookie": something the code does, not an API that goes
_INCIDENTAL_REMOVAL = re.compile(
    r"\b(?:when|while|after|before|upon|during|on|for)\s+(?:(?:the|an?|any)\s+)?(?:remov|delet|drop)(?:ing|al)\b|"
    # "np.unique now supports hash-based duplicate removal": what the code can do
    r"\b(?:now\s+support|supports|supported|allows?|allowed|enables?|enabled|adds|added|implements?|implemented|"
    r"faster|speeds?\s+up)\b(?:\s+\S+){0,4}?\s+\S*removal\b", re.IGNORECASE)
# "A custom directory will not be removed automatically": nothing goes
_NOT_REMOVED = re.compile(
    r"(?:\bnot|\bnever|n't)\s+(?:be(?:en)?\s+|being\s+|get\s+)?(?:remov|delet|drop)\w*", re.IGNORECASE)
_BREAKING_PATTERNS = [
    (re.compile(r"\bremov(e|ed|es|ing|al)\b", re.IGNORECASE), "medium"),
    (re.compile(r"\bdelet(e|ed|es|ing)\b", re.IGNORECASE), "low"),
    (re.compile(r"\bdrop(ped|s|ping)?\s+(support|the|deprecated|python|compat)", re.IGNORECASE), "medium"),
    (re.compile(r"\bbreaking\s+change", re.IGNORECASE), "high"),
    (re.compile(r"\bbackwards?[- ]?incompatible", re.IGNORECASE), "high"),
    (re.compile(r"\bno\s+longer\s+(support|available|accept|exist|provide|export)", re.IGNORECASE), "high"),
    # "no longer take an ``encoding`` parameter", not "no longer takes effect"
    (re.compile(r"\bno\s+longer\s+takes?\b(?!\s+(?:effect|precedence|place|priority|into|over|part)\b)",
                re.IGNORECASE), "high"),
    (re.compile(r"\b(now|is)\s+(required|mandatory|keyword[- ]only|positional[- ]only)\b", re.IGNORECASE), "medium"),
    (re.compile(r"\bbreaks?\b", re.IGNORECASE), "low"),
]
_DEPRECATION_PATTERNS = [
    (re.compile(r"\bdeprecat(e|ed|es|ing|ion)\b", re.IGNORECASE), "medium"),
    # "``__get_validators__`` should be replaced with ``__get_pydantic_core_schema__``"
    (re.compile(r"\bshould\s+(?:now\s+)?be\s+replaced\s+(?:by|with)\b", re.IGNORECASE), "medium"),
    (_FUTURE_REMOVAL, "high"),
    (re.compile(r"\buse\s+\S+\s+instead\b", re.IGNORECASE), "low"),
]
_RENAME_PATTERNS = [
    (re.compile(r"\brenam(e|ed|es|ing)\b", re.IGNORECASE), "medium"),
    (re.compile(r"\bmoved?\s+(to|from|into)\b", re.IGNORECASE), "low"),
]
_NOT_PASSING = re.compile(r"^\W*(?:\|[\w ]+\|\W*)*(?:not|never)\s+(?:passing|specifying|providing|giving|setting)\b",
                          re.IGNORECASE)
# "Fixed a regression in :class:`TSNE` where it no longer supported ...":
# the clause after the bug says what the bug did
_BUG_CLAUSE = re.compile(
    r"^\W*fix(?:e[sd]|ing)?\s+(?:an?\s+|the\s+)?(?:[\w-]+\s+){0,2}?(?:regression|bug|issue|problem|crash|error)s?\b"
    r"(?:[^.;]|\.(?=\w))*?\b(?:where|when|whereby|in\s+which|that|which|causing)\b(?:[^.;]|\.(?=\w))*", re.IGNORECASE)
# lines that describe a fix, not an API change ("Fixed crash when removing items")
_FIX_LINE = re.compile(r"^(fix(e[sd])?|fixing|correct(ed|s)?|resolve[sd]?|prevent(ed|s)?)\b", re.IGNORECASE)

# ``@pytest.fixture`` (a decorator) names pytest.fixture
_API_BACKTICK = re.compile(
    r"`{1,2}:?(?:\w+:)*`?[~@]?\.?([a-zA-Z_][\w.]*(?:\(\))?)(?:\[(?:\w*|\"[^\"`]*\"|'[^'`]*')\])?`{1,2}")
_API_DOTTED = re.compile(r"(?:^|[\s(])([a-zA-Z_]\w*\.[a-zA-Z_][\w.]*(?:\(\))?)")
_REPLACEMENT = re.compile(
    r"(?:\b(?:use|in favou?r of|replaced (?:by|with)|superseded by|renamed to|moved to|instead,? use|"
    r"replace\s+(?:them|it|this|these|those)\s+(?:by|with)|"
    r"merged\s+into(?:\s+the)?|"
    r"alias(?:es)?(?:\s+\([^)]*\))?\s+(?:of|for)|"
    r"(?:renam|mov)\w*\s+(?:\{\w+\})?`{0,2}@?[\w.:~]+`{0,2}\s+(?:to|into))"
    # "`anystr_lower` → `str_to_lower`": an arrow, only before a quoted name,
    # so the "-> int" of a signature quoted in the text isn't one
    r"|(?:→|⇒|->|=>)(?=\s+`))\s+"
    # "use [`frozen`](config.md#frozen)": a name can be a markdown link
    r"\[?(?:\{\w+\})?`{0,2}:?(?:\w+:)*`?~?\.?@?([a-zA-Z_][\w.]*)", re.IGNORECASE)
# "Renamed ``a`` to ``b``": a replacement phrase that holds the old name too
_OLD_NAME_IN_PHRASE = re.compile(r"(?:renam|mov)\w*\s+(?:\{\w+\})?`{0,2}@?[\w.:~]+`{0,2}\s+(?:to|into)\s",
                                 re.IGNORECASE)

# words right after a replacement that make it more than a rename:
# "use ``np.asarray`` with a float dtype", "use ``X`` and pass ``y=``"
_QUALIFIED = re.compile(
    # "use ``matplotlib.colormaps[name]``": an entry of colormaps, not colormaps
    r"^\[|^`{0,2}(?:\(\))?`{0,2}\s+(?:with(?!\s+the\s+same\b)|passing|plus|and\s+(?:pass|set|specify|add|call|wrap)\w*|"
    r"together\s+with|combined\s+with|followed\s+by|on\s+the\s+result|wrapped\s+in)\b", re.IGNORECASE)


# "use ``frozen`` equivalently (inverse of current use)": the replacement
# means the opposite, so swapping one name for the other would flip it
_REPLACES = re.compile(
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*?)(?:\(\))?`{1,2}\s+(?:now\s+)?replaces\s+"
    r"(?:the\s+)?(?:(?:old|deprecated|former)\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*?)(?:\(\))?`{1,2}"
    # "``path`` replaces ``filename`` in ``send_from_directory``"
    r"(?:\s+(?:in|of|for|on)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*?)(?:\(\))?`{1,2})?",
    re.IGNORECASE)
_INVERSE = re.compile(r"\b(?:inverse|inverted|opposite|negated|negation)\b|\bthe\s+reverse\s+of\b", re.IGNORECASE)


def _replacement_at(line: str):
    """The replacement phrase of an item ("use ``X``", "renamed to ``X``",
    "``a`` → ``b``"), or None."""
    repl_at = None if NO_DROP_IN in line else _REPLACEMENT.search(line)
    if repl_at and repl_at.group(0).lower().startswith("use") \
            and repl_at.group(1).lower() in ("of", "in", "for", "with", "case", "cases", "by", "to"):
        return None  # "Positional use of some arguments...": "use" as a noun, not "use X"
    return repl_at


def _replacement_names(line: str, repl_at: "re.Match") -> list[str]:
    """The names a replacement phrase gives as replacements."""
    names = _extract_apis(line[repl_at.start():])
    if _OLD_NAME_IN_PHRASE.match(repl_at.group(0)) or (
            repl_at.group(0).lower().startswith(("renam", "mov")) and names[:1] != [repl_at.group(1)]):
        # "Renamed ``a`` to ``b``": the phrase itself contains the old
        # name. "Moved to the ``pkg`` module": a place, not the new name.
        # "Renamed to ``@b``" names only the new one.
        names = names[1:]
    return names


def _qualified(line: str, repl: "re.Match") -> bool:
    rest = line[repl.end(1):]
    sentence = re.split(r"(?<=[.!?])\s+(?=[A-Z`*(:])", rest, maxsplit=1)[0]
    return bool(_QUALIFIED.match(rest) or _INVERSE.search(sentence))


def _clause_after(line: str, m: "re.Match") -> str:
    """The text a clause opened by ``m`` covers: to the end of the line, or
    to the closing parenthesis when it opens inside one ("``DataFrame.drop``
    (other than ``labels``) and ``Series.drop``" excepts only labels)."""
    rest = line[m.end():]
    if line[:m.start()].count("(") > line[:m.start()].count(")"):
        rest = rest.split(")", 1)[0]
    return rest


# "will be removed in 1.2", "scheduled for removal in version 2.0", "to be
# dropped in v3", "removal in 1.4"; never "in a future version"
_REMOVED_IN = re.compile(
    r"\b(?:(?:will|shall|would)\s+be|to\s+be|is\s+(?:scheduled|slated|planned)\s+to\s+be|scheduled\s+for|"
    r"slated\s+for|planned\s+for|marked\s+for|for)?\s*(?:removed|removal|dropped|deleted)\s+"
    r"(?:in|from|with|by|as\s+of|starting\s+(?:with|in|from))\s+(?:(?!python\b)[A-Za-z][\w-]*\s+)?"
    r"(?:version\s+|release\s+|v)?"
    r"(\d+(?:\.\d+){0,2})(?![\d.]*\d)(?!\s+of\s+python)", re.IGNORECASE)


def removed_in_version(line: str) -> str | None:
    """The version a deprecation says its API will be removed in, if any."""
    m = _REMOVED_IN.search(line)
    return m.group(1).rstrip(".") if m else None


_RANK = {"low": 0, "medium": 1, "high": 2}
_PARAM_OF = re.compile(
    # matplotlib writes a parameter as *name*: "*canvas* parameter to ``MultiCursor``"
    r"(?:`{1,2}|(?<![*`\w])\*)([a-zA-Z_]\w*)(?:`{1,2}|\*(?![*\w]))\s+(?:option|param|parameter|argument|arg|kwarg|"
    r"keyword argument|keyword)s?\s+(?:(?:of|to|in|for|from|on)\s+(?:the\s+)?(?:(?:undocumented|private|internal)\s+)?"
    r"(?:(?:functions|methods|classes|constructors)\s+)?"
    # "``prefix`` parameter or ``Schema`` class is removed" (marshmallow
    # 3.0.0b18): a parameter and a class are no alternatives, the "or" is "of"
    r"|or\s+(?=(?::\w+:|\{\w+\})?`{1,2}~?\.?[a-zA-Z_][\w.]*(?:\(\))?`{1,2}\s+(?:class|function|method)\b))"
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*(?:\(\))?)`{1,2}",
    re.IGNORECASE)
# "Passing a string argument as ``only`` to ``fields.Nested``": Nested.only
_ARG_AS = re.compile(
    r"\b(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword)s?\s+(?:as|named|called)\s+"
    r"`{1,2}([a-zA-Z_]\w*)`{1,2}\s+(?:to|of|in|for|on)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?"
    r"([a-zA-Z_][\w.]*(?:\(\))?)`{1,2}", re.IGNORECASE)
# "*numdecs* parameter and attribute of ``LogLocator``" (a name in backticks
# is read as a member phrase, with any phrase after it)
_EMPHASIS_PARAM_ATTR = re.compile(
    r"(?<![*`\w])\*([a-zA-Z_]\w*)\*(?![*\w])\s+(?:param|parameter|argument|arg|kwarg|keyword)s?\s+(?:and|or|and/or)\s+"
    r"(?:attribute|property)s?\s+(?:of|to|in|for|on)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?"
    r"([a-zA-Z_][\w.]*(?:\(\))?)`{1,2}", re.IGNORECASE)
# "The `verbose` parameter was deprecated for :class:`impute.SimpleImputer`":
# SimpleImputer.verbose, the change between the parameter and its owner
_PARAM_VERB_OF = re.compile(
    r"(?:`{1,2}|(?<![*`\w])\*)([a-zA-Z_]\w*)(?:`{1,2}|\*(?![*\w]))\s+(?:option|param|parameter|argument|arg|kwarg|"
    r"keyword argument|keyword)s?\s+(?:(?:is|are|was|were|has\s+been|have\s+been)\s+)?(?:now\s+)?"
    r"(?:deprecated|removed|renamed|dropped|deleted)\s+(?:in|for|from|of|on)\s+(?:the\s+)?"
    r"(?:(?:undocumented|private|internal)\s+)?(?:(?:method|function|class|constructor)\s+)?"
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*(?:\(\))?)`{1,2}", re.IGNORECASE)
# "The ``foo`` and ``bar`` methods of ``Baz`` were removed": Baz.foo and
# Baz.bar. Baz is only where they were.
_MEMBER_NOUN_OF = re.compile(
    r"\s*(?:(?:param(?:eter)?s?|arguments?)\s+(?:and/or|and|or)\s+)?(?:methods?|attributes?|propert(?:y|ies)|members?|fields?|functions?|class(?:es)?|constants?|"
    r"alias(?:es)?|submodules?)\s+(?:of|in|on)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?"
    r"([A-Za-z_][\w.]*)(?:\(\))?`{1,2}", re.IGNORECASE)
_SPAN = re.compile(r"(?::\w+:|\{\w+\})?(`{1,2})[^`]+\1(?:\(\))?")
# Patterns below write a code span as (?<!`)`{1,2}[^`]+`{1,2}(?!`): a span
# doesn't start or end inside a pair of backticks. Without that, "``a``,
# ``b``" also reads as "``a`" then "`, `" then "`b``", and a pattern that
# repeats spans tries every such reading of a long list before it fails
# (twenty names took seconds, forty never finished)
# what joins names in a list; reST writes a plural as "`.Locator`\\s"
_JOINER = re.compile(r"(?:\\s)?\s*(?:(?:,|/|&|\band\b|\bor\b)\s*)*", re.IGNORECASE)


def _span_run(line: str, pos: int) -> list[str]:
    """The names of a run of code spans joined on at ``pos``: ", ``b`` and
    ``c``" after ``a``."""
    names: list[str] = []
    while True:
        joiner = _JOINER.match(line, pos)
        if not joiner or not joiner.group(0).strip():
            return names
        span = _SPAN.match(line, joiner.end())
        if not span:
            return names
        names += _extract_apis(span.group(0))
        pos = span.end()


def _run_end(line: str, pos: int) -> int:
    """Where a run of code spans joined on at ``pos`` ends. An aside between
    two names doesn't end it: "``pick`` (use ``Figure.pick`` instead),
    ``resize``, ``draw_event``"."""
    while True:
        aside = _ASIDE.match(line, pos)
        joiner = _JOINER.match(line, aside.end() if aside else pos)
        if not (joiner and joiner.group(0).strip() and (span := _SPAN.match(line, joiner.end()))):
            return pos
        pos = span.end()


_ASIDE = re.compile(r"\s+\([^()]+\)")  # not the "()" of "``get_joining_columns()``"


def _run_before(line: str, pos: int) -> tuple[int, list[str]]:
    """The code spans joined onto the one at ``pos`` from before ("``a``,
    ``b``, and " before ``c``): where they start, and their names."""
    spans = [m for m in _SPAN.finditer(line) if m.end() <= pos]
    start = pos
    names: list[str] = []
    # the span at pos itself
    here = _SPAN.match(line, pos)
    if not here:
        return pos, []
    for span in reversed(spans):
        if not _JOINER.fullmatch(line, span.end(), start) or not line[span.end():start].strip():
            break
        names = _extract_apis(span.group(0)) + names
        start = span.start()
    return start, names


# "attributes of ``axisartist`` classes": a module of the owners, not one
_HOLDS_OWNERS = re.compile(r"\s*(?:classes|objects|instances|subclasses|types|modules)\b", re.IGNORECASE)


# "methods on :class:`_sql.Select` such as ``append_whereclause()``": the
# holder first, then examples of its members
_FOLLOWING = re.compile(
    r"^\W*(?:the\s+)?following\s+(?:(?:deprecated|private|public)\s+)?(?:methods|attributes|properties|members|"
    r"fields|functions|classes|constants|aliases|submodules|APIs)\s+(?:of|in|on|from)\b", re.IGNORECASE)
_MEMBERS_SUCH_AS = re.compile(
    r"\b(?:methods|attributes|properties|members|fields|functions|classes|constants|aliases|submodules|APIs)\s+"
    r"(?:of|in|on)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?([A-Za-z_][\w.]*)(?:\(\))?`{1,2}"
    # "Remove deprecated APIs in ``easy_install``: ``get_script_args``, ..."
    r"(?:\s*,?\s*(?:such\s+as|like|including|e\.g\.,?|namely)|(?:\s+(?:module|class|package))?\s*:)\s+",
    re.IGNORECASE)
# "The `scipy.signal` functions ``bspline``, ``quadratic`` & ``cubic``": the
# holder, the kind of member, then the members
_HOLDER_NOUN = re.compile(
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([A-Za-z_][\w.]*)(?:\(\))?`{1,2}\s+"
    r"(?:methods?|attributes?|propert(?:y|ies)|members?|fields?|functions?|class(?:es)?|constants?|"
    # ":class:`cluster.MiniBatchKMeans` attributes, `counts_` and `init_size_`, are"
    r"alias(?:es)?|submodules?)\s*,?\s+(?=(?::\w+:|\{\w+\})?`)", re.IGNORECASE)
# "The property ``residues_`` of :class:`LinearRegression`", "The attributes
# ``coef_`` and ``intercept_`` are now deprecated in :class:`MultinomialNB`,
# :class:`ComplementNB`": the kind of member, the members, then whose
_NOUN_FIRST = re.compile(
    r"\b(?:methods?|attributes?|propert(?:y|ies)|members?|fields?)\s+(?=(?::\w+:|\{\w+\})?`)", re.IGNORECASE)
_TO_OWNER = re.compile(
    # "Rename the fitted attribute `base_estimator_` to `estimator_` in the
    # following classes: :class:`ensemble.BaggingClassifier`, ...": the new
    # name comes between, and the owners after a heading
    r"(?:\s+(?:to|as)\s+`{1,2}[a-zA-Z_]\w*`{1,2})?"
    r"\s*,?\s+(?:(?:(?:is|are|was|were|has\s+been|have\s+been)\s+)?(?:now\s+)?"
    r"(?:deprecated|removed|renamed|dropped|deleted)\s+)?(?:of|in|on|from|for)\s+(?:the\s+)?"
    r"(?:class(?:es)?\s+|following\s+(?:classes|estimators|functions|methods|objects)\s*:\s*)?"
    r"(?=(?::\w+:|\{\w+\})?`)", re.IGNORECASE)
# "In `~.LogLocator`, the methods ``base`` and ``subs`` for setting the
# respective parameter are deprecated": where they live, then the members
_IN_HOLDER = re.compile(
    r"^\W*(?:in|for|on)\s+(?:the\s+)?(?:(?:class|module)\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?([A-Za-z_][\w.]*)(?:\(\))?"
    r"`{1,2}(?:\s+(?:class|module|objects?))?\s*,\s+(?:the\s+)?"
    r"(?:(?:methods?|attributes?|propert(?:y|ies)|members?|fields?)\s+)?(?=(?::\w+:|\{\w+\})?`)", re.IGNORECASE)
# "``num2julian``, ``julian2num`` and ``JULIAN_OFFSET`` of the `.dates` module
# are removed", "``unit_cube`` and ``tunit_edges`` of `.Axes3D` are
# deprecated": names, then where they live, then what happened to them
_OF_OWNER = re.compile(
    r"\s+(?:of|in(?=\s+(?:the\s+)?\S+\s+(?:module|package)\b))\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?"
    r"([A-Za-z_][\w.]*)(?:\(\))?`{1,2}(?:\s+(?:module|package|submodule|namespace|class))?"
    r"(?=\s+(?:is|are|was|were|has|have|will)\b)", re.IGNORECASE)


def _members_of(line: str) -> tuple[str, list[str], bool, int, int] | None:
    """"The ``foo`` and ``bar`` methods of ``Baz`` and ``Qux``": the names'
    text, [Baz, Qux], whether those are the owners (not "of ``axisartist``
    classes"), and where the phrase starts and ends; or None. Found from the
    member noun back, span by span: one regex for the whole run backtracks
    for ever on a long list."""
    spans = list(_SPAN.finditer(line))
    for k, span in enumerate(spans):
        noun = _MEMBER_NOUN_OF.match(line, span.end()) or _OF_OWNER.match(line, span.end())
        if not noun:
            continue
        first = k
        while first > 0 and _JOINER.fullmatch(line, spans[first - 1].end(), spans[first].start()):
            first -= 1
        holders = [noun.group(1), *_span_run(line, noun.end())]
        tail = noun.end()
        while (more := _SPAN.search(line, tail)) and holders[-1] in _extract_apis(more.group(0)):
            tail = more.end()  # past the last holder
        owners = not _HOLDS_OWNERS.match(line, tail)
        return line[spans[first].start():span.end()], holders, owners, spans[first].start(), tail
    such = _MEMBERS_SUCH_AS.search(line) or _HOLDER_NOUN.search(line)
    first_span = _SPAN.match(line, such.end()) if such else None
    if such and first_span:
        end = _run_end(line, first_span.end())
        return line[first_span.start():end], [such.group(1)], True, such.start(), end
    held = _IN_HOLDER.match(line)
    first_span = _SPAN.match(line, held.end()) if held else None
    if held and first_span:
        end = _run_end(line, first_span.end())
        return line[first_span.start():end], [held.group(1)], True, held.start(), end
    for noun in _NOUN_FIRST.finditer(line):
        first_span = _SPAN.match(line, noun.end())
        end = _run_end(line, first_span.end()) if first_span else 0
        to_owner = _TO_OWNER.match(line, end) if first_span else None
        owner = _SPAN.match(line, to_owner.end()) if to_owner else None
        if first_span and owner:
            holders = [*_extract_apis(owner.group(0)), *_span_run(line, owner.end())]
            tail = _run_end(line, owner.end())
            return line[first_span.start():end], holders, not _HOLDS_OWNERS.match(line, tail), noun.start(), tail
    return None


def _all_members_of(line: str) -> list[tuple[str, list[str], bool, int, int]]:
    """Every "``a`` methods of ``X``" phrase of a note, in order: "The
    ``window`` attributes of ``A`` and ``B``, and the ``lastrect`` attribute
    of ``A``"."""
    found: list[tuple[str, list[str], bool, int, int]] = []
    pos = 0
    while (m := _members_of(line[pos:])) is not None:
        names, holders, owners, start, tail = m
        found.append((names, holders, owners, start + pos, tail + pos))
        if tail <= 0:
            break
        pos += tail
    return found


# "Rename ``DateTime``'s ``dateformat`` Meta option": DateTime.dateformat
_POSSESSIVE = re.compile(r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*?)(?:\(\))?`{1,2}['\u2019]s\s+"
                         r"`{1,2}([a-zA-Z_]\w*)`{1,2}")


_UNDONE = re.compile(
    r"^\W*(?:\|[\w ]+\|\W*)*(?:revert(?:s|ed|ing)?|undo(?:es|ne)?|undid|roll(?:s|ed)?\s+back)\b|"
    r"\bun-?deprecat\w*|\brevert(?:s|ed|ing)?\s+(?:the\s+)?(?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)\s+)?"
    r"(?:deprecation|removal)\b", re.IGNORECASE)
_TYPE_CHANGE = re.compile(
    r"\b(?:replac|chang|convert|switch)\w*\s+(?:the\s+)?(?:(?:attribute|property|return\s+value|type)\s+)?"
    r"(?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)\s+)?(?:from\s+)?`{1,2}(?:dict|list|tuple|set|str|int|float|bool|"
    r"ndarray|array|DataFrame|Series)`{1,2}\s+(?:to|into)\b", re.IGNORECASE)
_PROPOSED = re.compile(r"\bpropos(?:e|es|ed|al|als|ing)\b|\bunder\s+discussion\b", re.IGNORECASE)
_CONDITIONAL = re.compile(r"^\W*(?:if|when|whenever|unless)\b", re.IGNORECASE)


class _ParamOf:
    """A (parameter, owner) pair found in a note, shaped like _PARAM_OF's
    match; ``owner_at`` is where the owner is written, when a run of owners
    can end there ("``foo`` and ``bar`` no longer accept a ``timeout``
    argument")."""

    def __init__(self, param: str, owner: str, owner_at: int | None = None):
        self._groups = (param, owner)
        self.owner_at = owner_at

    def group(self, i: int) -> str:
        return self._groups[i - 1]


def _unaffected(line: str, pos: int) -> bool:
    """Is the sentence at ``pos`` about what stays ("This does not affect
    the *cmp* argument to `attr.s`")?"""
    start = max((m.end() for m in re.finditer(r"[.!?]\s+(?=[A-Z`*(:])", line[:pos])), default=0)
    end = re.search(r"[.!?](?:\s+(?=[A-Z`*(:])|$)", line[pos:])
    sentence = line[start:pos + (end.start() if end else len(line))]
    return _UNAFFECTED.search(sentence) is not None


_VALUES_RUN = re.compile(
    r"\b(?:strings?|(?:string\s+)?values?|literals?)\s+"
    r"((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\s*(?:,|&))?\s*(?:(?:and|or)\s+)?)+)",
    re.IGNORECASE)


def _named_values(line: str) -> set[str]:
    """The names a note gives as values ("Deprecated strings ``H`` and
    ``N`` denoting units"), which are not APIs."""
    return {a for m in _VALUES_RUN.finditer(line) for a in _extract_apis(m.group(1))}


_DOING = re.compile(
    r"^\W*(?:\|[\w ]+\|\W*)*(?:deprecat|remov|disallow)\w*\s+(?:the\s+)?"
    r"((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?(?:\s*(?:,|\band\b|\bor\b|&))?\s*)+)"
    r"(?:(?!(?:methods?|functions?|class(?:es)?|attributes?|propert(?:y|ies)|arguments?|parameters?|keywords?|"
    r"options?|aliases?|modules?|objects?|instances?|constants?|fields?|settings?|types?|exceptions?|"
    r"warnings?|decorators?|submodules?|packages?|backends?|helpers?|accessors?)\b)[a-z]+\s+)?"
    r"(?:\([^)]*\)\s*)?"
    r"(?:raising|returning|accepting|allowing|ignoring|silently|inferring|casting|coercing|treating|giving|"
    r"producing|emitting|operating|performing|keeping|defaulting|failing|behaving|being|having|when|whenever|"
    r"if|unless)\b", re.IGNORECASE)


# "Deprecated :meth:`~Series.fillna` with an incompatible value that requires
# dtype casting", "Deprecated :meth:`Series.resample` and
# :meth:`DataFrame.resample` with a :class:`PeriodIndex`": calls in that case.
# Not "with no replacement", nor "``X``, with ``Y`` suggested instead"
_WITH_CASE = re.compile(
    r"^\W*(?:\|[\w ]+\|\W*)*(?:deprecat|remov|disallow)\w*\s+(?:the\s+)?"
    r"((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?\s*(?:,|/|\band\b|\bor\b|&)\s*)*"
    r"(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?)"
    r"\s+(?:(?:methods?|functions?|class(?:es)?)\s+)?with\s+(?!no\b|any\b)", re.IGNORECASE)


def _doing_something(line: str) -> set[str]:
    """The names of "Deprecated :class:`Series` and :class:`Resampler`
    reducers (e.g. ``min``) raising a ``NotImplementedError`` when ...",
    "Deprecated :func:`concat` behavior when ...": what they do in some case
    changes, they stay."""
    m = _DOING.match(line) or _WITH_CASE.match(line)
    return set(_extract_apis(m.group(1))) if m else _run_with_a_case(line)


# ":meth:`DatetimeIndex.astype`, ... :meth:`DataFrame.astype` with
# ``datetime64`` ... dtypes no longer allow converting to integer dtypes other
# than "int64"": an item that opens with names, then the case they are in
_CASE_WITH = re.compile(r"\s+with\s+(?!no\b|any\b)", re.IGNORECASE)
_RUN_GAP = re.compile(r"\s*(?:(?:,|/|&|\band\b|\bor\b)\s*)?", re.IGNORECASE)
_ITEM_MARKS = re.compile(r"(?:[^\w:`{|]|\|[\w ]+\|)*")  # bullets, "|API|"


def _run_with_a_case(line: str) -> set[str]:
    """The names an item opens with when a "with" case follows them (the
    list may miss a comma)."""
    marks = _ITEM_MARKS.match(line)
    span = _SPAN.match(line, marks.end() if marks else 0)
    names: list[str] = []
    while span:
        names.append(span.group(0))
        if _CASE_WITH.match(line, span.end()):
            return set(_extract_apis(" ".join(names)))
        gap = _RUN_GAP.match(line, span.end())
        span = _SPAN.match(line, gap.end()) if gap else None
    return set()


@lru_cache(maxsize=16384)
def _rx(pattern: str, flags: int = 0) -> "re.Pattern[str]":
    """re.compile for the patterns built around one name. re's own cache
    holds a few hundred, and one long changelog builds thousands, which
    would otherwise be compiled again on every item."""
    return re.compile(pattern, flags)


def _only_keyed(line: str, api: str) -> bool:
    """Does the note name ``api`` only with a key ("``rcParams["boxplot.vertical"]``
    is deprecated")? One entry changes, not every use of the mapping."""
    name = re.escape(api.rsplit(".", 1)[-1])
    subs = _rx(rf"`{{1,2}}[^`]*?\b{name}(\[[^\]`]*\])?`{{1,2}}").findall(line)
    return bool(subs) and all(sub[:2] in ('["', "['") for sub in subs)


def _said_unaffected(line: str, api: str) -> bool:
    """Is every mention of ``api`` in a sentence about what stays?"""
    if api == "unknown":
        return False
    name = re.escape(_as_written(line, api))
    spots = [m.start() for m in _rx(rf"`{{1,2}}~?\.?(?:[\w.]*\.)?{name}(?:\(\))?`{{1,2}}").finditer(line)]
    return bool(spots) and all(_unaffected(line, p) for p in spots)


_UNAFFECTED = re.compile(r"\b(?:does|do|did|will)\s+not\s+affect\b|\b(?:is|are)\s+not\s+affected\b|\bunaffected\b|"
                         r"\bremains?\s+(?:supported|available|unchanged)\b|\bstill\s+(?:works?|supported|available)\b",
                         re.IGNORECASE)


def _param_of(line: str):
    """The parameter (or option, or member) of one API that a note is about,
    as group(1) and the API as group(2); None when the note names none."""
    m = next((m for p in (_PARAM_OF, _PARAM_VERB_OF, _EMPHASIS_PARAM_ATTR) for m in p.finditer(line)
              if not _unaffected(line, m.start())), None)
    if m:
        return m
    m = _ARG_AS.search(line)
    if m:
        return _ParamOf(m.group(1), m.group(2))
    m = _POSSESSIVE.search(line)
    if m:
        return _ParamOf(m.group(2), m.group(1))
    m = _ADJACENT_PARAM.search(line)
    if m:
        return _ParamOf(m.group(2), m.group(1))
    m = _NO_LONGER_TAKES.search(line)
    if m:
        return _ParamOf(m.group(2), m.group(1), m.start())
    return None


_KEYWORD_FROM = re.compile(
    # not "positional arguments ``name`` and ``x`` to ``BaseConstraint``":
    # how they are passed changes, the parameters stay
    r"(?<!positional\s)\b(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword)s?\s+"
    r"((?:`{1,2}[a-zA-Z_]\w*`{1,2}(?:\s*(?:,|&|\band\b|\bor\b))?\s*)+?)(?:from|of|in(?!\s+favou?r)|to|for|on)\b",
    re.IGNORECASE)
# "passing ``keep_empty=True`` to `.backend_pdf.PdfPages`": PdfPages.keep_empty.
# Not advice: "Instead pass ``chunked=True`` to", "unless user passes ``utc=True``"
_PASSING_KW = re.compile(
    r"\b(?:passing|ability\s+to\s+pass)\s+((?:`{1,2}[a-zA-Z_]\w*=[^`]*`{1,2}(?:\s*(?:,|\band\b|\bor\b))?\s*)+?)"
    r"(?:to|into)\b", re.IGNORECASE)
# "Deprecated ``axis=1`` in :meth:`DataFrame.ewm`", "Deprecate
# ``npartitions="auto"`` for ``set_index``": a keyword argument by its form.
# "Deprecate ``convert_dtype`` in ``apply``", "Removed deprecated
# ``midpoint_epoch`` in ``fold`` function": a lowercase name in a callable
_KW_VALUE_IN = re.compile(
    r"\b(?:remov|deprecat|drop|disallow)\w*\s+(?:the\s+)?(?:deprecated\s+)?(?:(?:use|usage)\s+of\s+)?"
    r"((?:`{1,2}(?:[a-zA-Z_]\w*=[^`]*|[a-z_]\w*)`{1,2}(?:\s*(?:,|\band\b|\bor\b))?\s*)+?)"
    r"(in(?!\s+favou?r)|of|from|on|for)\s", re.IGNORECASE)


_KW_VALUE_LEADS = re.compile(
    r"^\W*(?:(?:passing|setting)\s+)?((?:`{1,2}[a-zA-Z_]\w*=[^`]*`{1,2}(?:\s*(?:,|\band\b|\bor\b))?\s*)+?)"
    r"(in(?!\s+favou?r)|of|from|on|for|to)\s", re.IGNORECASE)


def _keyword_in(line: str, apis: list[str]):
    """_KW_VALUE_IN's match when the callables it names are among ``apis``."""
    m = _KW_VALUE_IN.search(line) or _KW_VALUE_LEADS.search(line)
    if m is None or (m.group(2).lower() == "for" and "=" not in m.group(1)):
        return None  # "Deprecated ``x`` for ``y``" may mean in favour of y
    clauses, _ = _param_clauses(line, m.start(1))
    owners = [o for _, os in clauses for o in os]
    return m if any(o in apis or o.rsplit(".", 1)[-1] in apis for o in owners) else None
# what may stand between a preposition and the owner: "to the private
# ``get_extra_restriction()``", "in the method `plot`"
_OWNER_LEAD = (r"(?:the\s+)?(?:(?:undocumented|private|internal)\s+)?"
               r"(?:(?:method|function|class|constructor)\s+(?=(?::\w+:|\{\w+\})?`))?")
# a list of parameters, then the callables they belong to: "``names`` and
# ``dtype`` from :meth:`Index.copy`"
_PARAMS_TO = re.compile(
    r"((?:`{1,2}[a-zA-Z_]\w*(?:=[^`]*)?`{1,2}(?:\s*(?:,|&|\band\b|\bor\b))?\s*)+?)"
    r"(?:from|of|in(?!\s+favou?r)|to|for|into|on)\s+" + _OWNER_LEAD, re.IGNORECASE)
_RENAME_VERB = re.compile(r"\brenam\w*", re.IGNORECASE)
# "Rename the parameter `base_estimator` to `estimator` in the following
# classes:": where the renamed parameter is
_RENAMED_IN = re.compile(r"\s+(?:in|of|for|from|on)\s+(?:the\s+following\s+\w+\s*:\s*)?" + _OWNER_LEAD,
                         re.IGNORECASE)
# "from the :class:`Timestamp` constructor and :meth:`Timestamp.fromordinal`"
_OWNER_NOUN = re.compile(r"\s+(?:constructors?|class(?:es)?|methods?|functions?)\b", re.IGNORECASE)


def _param_clauses(line: str, pos: int) -> tuple[list[tuple[list[str], list[str]]], int]:
    """"Remove arguments ``names`` and ``dtype`` from :meth:`Index.copy` and
    ``levels`` and ``codes`` from :meth:`MultiIndex.copy`": each clause's
    parameters, with the callables named right after them; and where the
    clauses end."""
    clauses: list[tuple[list[str], list[str]]] = []
    done = pos
    while (m := _PARAMS_TO.match(line, pos)) is not None:
        params = re.findall(r"`{1,2}([a-zA-Z_]\w*)(?:=[^`]*)?`{1,2}", m.group(1))
        owners: list[str] = []
        end = m.end()
        if re.match(r"\s*(?:to|into)\b", line[m.end(1):], re.IGNORECASE) and _RENAME_VERB.search(line, 0, m.start()):
            # renamed "to ``new``": the owner comes after the new name
            new = _SPAN.match(line, end)
            where = _RENAMED_IN.match(line, new.end()) if new else None
            if where is None:
                break
            end = where.end()
        span = _SPAN.match(line, end)
        # the run of owners ends where the next clause's parameters begin
        while span is not None and not (owners and _PARAMS_TO.match(line, span.start())):
            owners += _extract_apis(span.group(0))
            end = span.end()
            noun = _OWNER_NOUN.match(line, end)
            end = noun.end() if noun else end
            joiner = _JOINER.match(line, end)
            if not joiner or not joiner.group(0).strip():
                break
            span = _SPAN.match(line, joiner.end())
        if not owners:
            break
        # "in the method `plot` of the class :class:`LearningCurveDisplay`"
        holder = _OF_HOLDER.match(line, end)
        if holder:
            owners = [o if "." in o else f"{holder.group(1)}.{o}" for o in owners]
            end = holder.end()
        clauses.append((params, owners))
        done = end
        # the next clause must follow on: ", and ``levels`` ... from"
        joiner = _JOINER.match(line, end)
        if not joiner or not joiner.group(0).strip():
            break
        pos = joiner.end()
    return clauses, done


_OF_HOLDER = re.compile(
    r"\s+of\s+(?:the\s+)?(?:class\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?([A-Za-z_][\w.]*)(?:\(\))?`{1,2}", re.IGNORECASE)
_PARAM_OWNER = re.compile(
    r"`{1,2}:?(?:\w+:)*`?~?\.?([a-zA-Z_][\w.]*(?:\(\))?)`{1,2}(?:'s)?\s+"
    r"(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword)"
    # "some ``send_file`` parameters", "``Retry`` option ``a``": whose they
    # are; in "the ``path`` parameter" path is one itself
    r"(?:s\b|\b(?=\s*:?\s*(?::\w+:|\{\w+\})?`))", re.IGNORECASE)
_NAMES_BEFORE = re.compile(r"`{1,2}(?:['\u2019]s|\s*(?:,|\band\b|\bor\b|&|/))\s*(?::\w+:|\{\w+\})?$", re.IGNORECASE)
# "``bleach.clean``, ``Cleaner``: the ``tags`` and ``protocols`` arguments":
# owners, then their parameters
_OWNERS_PARAMS = re.compile(
    r"^\W*((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?(?:\s*(?:,|/|&|\band\b|\bor\b))?\s*)+?)"
    r"(?:-|\u2013|\u2014|:)\s+(?:the\s+|its\s+|their\s+)?"
    r"((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\s*(?:,|/|&|\band\b|\bor\b))?\s*)+?)"
    r"(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword)s?\b", re.IGNORECASE)
# "``json`` functions no longer take an ``encoding`` parameter": json.encoding
_NO_LONGER_TAKES = re.compile(
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*?)(?:\(\))?`{1,2}"
    r"(?:\s+(?:functions?|methods?|class(?:es)?|constructors?|decorators?))?\s+(?:now\s+)?"
    r"(?:no\s+longer|(?:does|do)\s+not|doesn't|don't|cannot|can't|can\s+no\s+longer)\s+"
    r"(?:takes?|accepts?|supports?)\s+(?:an?\s+|the\s+|its\s+)?`{1,2}([a-zA-Z_]\w*)`{1,2}\s+"
    r"(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword)s?\b", re.IGNORECASE)
# "The ``dump_cookie`` ``charset`` parameter": dump_cookie.charset
_ADJACENT_PARAM = re.compile(
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*?)(?:\(\))?`{1,2}\s+`{1,2}([a-zA-Z_]\w*)`{1,2}\s+"
    r"(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword)\b", re.IGNORECASE)


def _heading_text(lines: list[str], i: int) -> str | None:
    """If lines[i] is a heading, return its text."""
    line = lines[i]
    colon = _COLON_HEADING.match(line)
    m = _MD_HEADING.match(line) or _BOLD_HEADING.match(line) or (
        colon if colon and not _continues(lines, i) else None)
    if m:
        return m.group(1)
    # not a bullet over an underline, but "*canvas* parameter to ``MultiCursor``" is a heading
    if i + 1 < len(lines) and line.strip() and _RST_UNDERLINE.match(lines[i + 1]) and not _BULLET.match(line) \
            and not line.lstrip().startswith(("- ", "+ ")):
        return line.strip()
    return None


def _continues(lines: list[str], i: int) -> bool:
    """Does lines[i] carry on the text above it ("...deprecation cycle.
    This includes:") rather than start a block of its own ("Bug fixes:")?"""
    if i == 0 or not lines[i - 1].strip():
        return False
    prev = lines[i - 1]
    if _RST_UNDERLINE.match(prev) or _heading_text(lines, i - 1) is not None:
        return False
    indent = len(lines[i]) - len(lines[i].lstrip())
    bullet = _BULLET.match(prev)
    if bullet:
        return indent > len(bullet.group(1))  # the bullet's wrapped text
    return indent >= len(prev) - len(prev.lstrip())


def _section_kind(heading: str) -> str | None:
    if _BREAKING_HEADING.search(heading):
        return "removed"
    if _DEPRECATION_HEADING.search(heading):
        return "deprecated"
    if _BENIGN_HEADING.search(heading):
        return "benign"
    return None


_API_CALL_KWARG = re.compile(r"`{1,2}([a-zA-Z_][\w.]*)\(([a-zA-Z_]\w*)=[^`]*\)`{1,2}")


_BARE_AFTER_VERB = re.compile(
    r"\b(?:remov|delet|drop|deprecat|renam)\w*\s+((?:[a-z][a-z0-9]*_[a-z0-9_]+(?:\(\))?"
    r"(?:\s*(?:,|&|and|or)\s*)?)+)", re.IGNORECASE)
_SNAKE = re.compile(r"[a-z][a-z0-9]*_[a-z0-9_]+")


def _extract_apis(line: str) -> list[str]:
    apis = _extract_marked_apis(line)
    if apis:
        return apis
    # "Remove to_numpy_matrix & from_numpy_matrix (#5746)": snake_case names
    # right after the verb, unmarked. Only directly after the verb, so prose
    # like "removed the read_only flag handling" doesn't count.
    m = _BARE_AFTER_VERB.search(line)
    return _SNAKE.findall(m.group(1)) if m else []


# Sphinx cross-references to pages, sections and terms, not APIs:
# :ref:`change_12168`, :doc:`migration`, :term:`2.0 style`
_NON_API_ROLE = re.compile(r":(?:ref|doc|term|download|numref|envvar|token|keyword|option|pep|rfc):`[^`]*`")


def _extract_marked_apis(line: str) -> list[str]:
    line = _NON_API_ROLE.sub("", line)
    # ``Retry(method_whitelist=...)`` names the parameter Retry.method_whitelist
    line = _API_CALL_KWARG.sub(lambda m: f"``{m.group(1)}.{m.group(2)}``", line)
    apis = [a.rstrip("()").strip(".") for a in _API_BACKTICK.findall(line)]
    if not apis:
        apis = [a.rstrip("()").strip(".") for a in _API_DOTTED.findall(line)]
    # skip things that are clearly not APIs: versions, file names, urls
    # (nor ``_``: "name starting with ``_``" is about names, not one)
    return [a for a in apis if a.strip("_") and not re.match(r"^v?\d", a) and a not in ("None", "True", "False")
            and not re.search(r"\.(py|pyi|pyx|pxd|h|hpp|cpp|txt|md|rst|cfg|ini|toml|lock|json|yml|yaml|html|ipynb)$", a)
            # "e.g.", "i.e.", "Py2.x": prose, not names
            and a.lower() not in ("e.g", "i.e", "etc", "vs", "cf") and not re.search(r"\d\.x$", a, re.IGNORECASE)]


_BULLET = re.compile(r"^(\s*)(?:[-*\u2022+]|\d+[.)])\s+")


_TABLE_BORDER = re.compile(r"^\s*=+(?:\s+=+)+\s*$")


# ── code and markup in release notes ─────────────────────────────────────────
#
# Release notes show code: reST literal blocks (a paragraph ending in "::"),
# code directives, doctests, markdown fences. Read as prose, a line of code
# becomes a change of its own ("response.headers.setdefault(...)" removed),
# and a fence's closing ``` reads as a heading's underline. So code is left
# out before the notes are split into items, its lines kept as blank ones so
# that items end where they ended. A directive's markup goes too; Sphinx's
# version notes read as Sphinx renders them.

_FENCE = re.compile(r"^\s*(`{3,})[^`]*$")
_DIRECTIVE = re.compile(r"^(\s*)\.\.(?:\s+([\w:-]+)::(?!\S)\s*(.*?)\s*)?$|^(\s*)\.\.\s")
_DIRECTIVE_OPTION = re.compile(r"^\s*:[\w-]+:")
_CODE_DIRECTIVES = {"code-block", "code", "sourcecode", "doctest", "testcode", "testoutput", "testsetup",
                    "ipython", "jupyter-execute", "parsed-literal", "literalinclude", "math", "plot", "prompt"}
_MARKUP_DIRECTIVES = {"highlight", "include", "image", "figure", "toctree", "contents", "raw", "currentmodule",
                      "module", "py:currentmodule", "py:module", "default-role", "role", "index", "meta",
                      "towncrier-draft-entries"}
_VERSION_DIRECTIVES = {"deprecated": "Deprecated since version {}:", "versionremoved": "Removed in version {}:",
                       "versionchanged": "Changed in version {}:", "versionadded": "Added in version {}:"}
# admonitions whose first line may hold the start of their text
_ADMONITIONS = {"note", "warning", "important", "tip", "hint", "attention", "caution", "danger", "error",
                "seealso", "todo"}


# a paragraph that goes on with the sentence before the code it follows:
# "should become:", "or, with a context manager:"
_GOES_ON = re.compile(r"^[a-z]+(?=[\s:,]|$)")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _without_code(lines: list[str]) -> tuple[list[str], set[int]]:
    """``lines`` with their code and markup left out (blank), and where code
    was. reST literal blocks follow a paragraph ending in "::", which reads
    as ":" (" ::" and a bare "::" read as nothing)."""
    out = list(lines)
    code: set[int] = set()
    n = len(lines)

    def block_end(start: int, indent: int) -> int:
        """Where an indented block starting at ``start`` ends: the first line
        that has text and is indented ``indent`` or less."""
        j = start
        while j < n and (not lines[j].strip() or _indent(lines[j]) > indent):
            j += 1
        return j

    def leave_out(start: int, end: int, is_code: bool = True) -> None:
        for j in range(start, end):
            out[j] = ""
            if is_code:
                code.add(j)

    i = 0
    while i < n:
        line = lines[i]
        stripped = line.strip()
        fence = _FENCE.match(line)
        if fence:
            ticks = len(fence.group(1))
            end = next((j for j in range(i + 1, n) if re.fullmatch(rf"`{{{ticks},}}", lines[j].strip())), None)
            if end is not None:
                leave_out(i, end + 1)
                i = end + 1
            else:  # never closed: the fence line alone
                leave_out(i, i + 1)
                i += 1
            continue
        directive = _DIRECTIVE.match(line)
        if directive and directive.group(2) == "change":
            i += 1  # SQLAlchemy's change blocks: _items reads them, :tags: and all
            continue
        if directive:
            indent = len(directive.group(1) if directive.group(1) is not None else directive.group(4))
            name = (directive.group(2) or "").lower()
            args = directive.group(3) or ""
            if not name or name in _CODE_DIRECTIVES or name in _MARKUP_DIRECTIVES:
                # a code or markup directive, a comment, a link target, a
                # substitution: all of it goes
                end = block_end(i + 1, indent)
                leave_out(i, end, is_code=name in _CODE_DIRECTIVES)
                i = end
                continue
            if name in _VERSION_DIRECTIVES:
                out[i] = " " * indent + _VERSION_DIRECTIVES[name].format(args)
            elif name in _ADMONITIONS and args:
                out[i] = " " * indent + args
            else:  # its title, or nothing: a "Note" box's text is the item
                out[i] = ""
            j = i + 1
            while j < n and _DIRECTIVE_OPTION.match(lines[j]) and _indent(lines[j]) > indent:
                out[j] = ""  # :class: warning
                j += 1
            i = j
            continue
        if stripped.startswith(">>>") and (i == 0 or not out[i - 1].strip()):
            end = next((j for j in range(i, n) if not lines[j].strip()), n)
            leave_out(i, end)  # a doctest: up to the blank line after it
            i = end
            continue
        if stripped.endswith("::"):
            bullet = _BULLET.match(line)
            indent = len(bullet.group(0)) if bullet else _indent(line)
            if stripped == "::":
                out[i] = ""
            elif stripped.endswith(" ::"):
                out[i] = line.rstrip()[:-3].rstrip()
            else:
                out[i] = line.rstrip()[:-1]
            end = block_end(i + 1, indent)
            if any(lines[j].strip() for j in range(i + 1, end)):  # a literal block, not just blank lines
                leave_out(i + 1, end)
                i = end
            else:
                i += 1
            continue
        i += 1
    return out, code


def _items(text: str, default_section: str | None = None) -> list[tuple[str | None, str]]:
    """Split release notes into (section kind, item text) pairs.

    A bullet plus its wrapped continuation lines is one item; so is a plain
    paragraph, and so is each row of a reST simple table ("old name | use
    instead"). Headings set the section for the items below them; a
    sub-heading the classifier doesn't recognise ("Constants") inherits its
    parent's section ("Backwards incompatible changes").
    """
    lines, code_at = _without_code(text.splitlines())
    out: list[tuple[str | None, str]] = []
    stack: list[tuple[int, str | None]] = []   # (level, section kind)
    rst_levels: list[str] = []                    # underline chars in order seen
    cur: list[str] = []
    cur_section: str | None = None
    cur_indent: int | None = None  # indent of the bullet that started the item
    table_borders = 0
    table_col2 = 0                     # where a reST table's second column starts
    table_row: list = []               # the row being read: [kind, old, new]
    table_kind: str | None = None      # what a reST table's header row says
    table_header = ""
    para_indent = 0                    # indent of the paragraph being read
    md_table_rows = 0                     # 0: none, -1: header seen, >=1: body
    md_header_kind: str | None = None
    md_header = ""

    # SQLAlchemy/Alembic/Mako ".. change::" blocks say what each entry is in a
    # ":tags: usecase, sql" line
    change_kind: list[str | None] = [None]
    # the current ".. change::" block: (its indent, how many headings were
    # open outside it). A heading inside a block ("Typing improvements:" over
    # a list) is the block's own and ends with it.
    in_change: list[tuple[int, int] | None] = [None]

    def section() -> str | None:
        for _, kind in reversed(stack):
            if kind is not None:
                return kind
        return change_kind[0] or default_section

    # statement-parents of the current nested item: (indent, text, list).
    # A paragraph's list is (indent, marker) of its first item: a list in
    # another marker is another list ("*" after "-"), not one it introduced
    parents: list[tuple[int, str, tuple[int, str] | None]] = []
    # whether the current paragraph goes on with the item before the code it
    # follows: "For example <code> should become: <code>"
    goes_on = [False]
    # a heading that names APIs, until an item follows it. Matplotlib writes
    # "``num2julian``, ``julian2num`` and ``JULIAN_OFFSET``" over "... of the
    # `.dates` module are removed": the paragraph finishes the heading
    named_heading: list[str | None] = [None]

    def flush():
        if cur:
            text = " ".join(cur)
            if goes_on[0] and out:
                kind, last = out[-1]
                head, ctx, parent = last.partition(_CTX)
                out[-1] = (kind, f"{head} {text}{ctx}{parent}")
            else:
                if parents:
                    # the parent says what kind of change this is ("The old
                    # names are deprecated."); the child names the APIs
                    text += _CTX + parents[-1][1]
                out.append((cur_section, text))
            cur.clear()
            named_heading[0] = None
        goes_on[0] = False

    skip_next = False
    code_before = follows_code = False  # code left out since the last line with text
    points_back_at = -1  # a "These methods are:" line kept with the text above it
    for i, raw in enumerate(lines):
        if skip_next:
            skip_next = False
            continue
        if i in code_at:
            code_before = True
        elif raw.strip():
            follows_code, code_before = code_before, False
        if _TABLE_BORDER.match(raw):
            flush()
            if table_row:
                item = _table_row_item(table_row[1], table_row[2], table_row[0], table_header)
                if item:
                    out.append((table_row[0], item))
                table_row = []
            cols_at = re.match(r"\s*\S+\s+", raw)
            table_col2 = cols_at.end() if cols_at else 0
            table_borders += 1
            continue
        heading = None if _in_table(table_borders) or i == points_back_at else _heading_text(lines, i)
        if heading is not None:
            flush()
            parents.clear()
            if in_change[0] is not None and len(raw) - len(raw.lstrip()) <= in_change[0][0]:
                in_change[0] = None  # a heading outside the block: the blocks are over
            md = _MD_HEADING.match(raw)
            if md:
                level = len(raw.strip()) - len(raw.strip().lstrip("#"))
            elif i + 1 < len(lines) and _RST_UNDERLINE.match(lines[i + 1]):
                ch = lines[i + 1].strip()[0]
                if ch not in rst_levels:
                    rst_levels.append(ch)
                level = rst_levels.index(ch) + 1
                skip_next = True
            else:
                level = (stack[-1][0] + 1) if stack else 1
            while stack and stack[-1][0] >= level:
                stack.pop()
            named_heading[0] = heading if "`" in heading else None
            kind = _section_kind(heading)
            if kind == "benign" and section() in ("removed", "deprecated"):
                # "Miscellaneous" under "Features deprecated in 3.0" is still
                # about deprecations
                kind = None
            stack.append((level, kind))
            continue
        if _in_table(table_borders):
            # one row = one item: first column is the API, the rest says what
            # replaces it. The header row ("removed member | guideline") can
            # say what the whole table is.
            row = raw.strip()
            if row and table_borders % 3 == 1:
                table_kind, table_header = _section_kind(row), row
            elif row and table_row and table_col2 and not raw[:table_col2].strip():
                # a wrapped cell: the first column is blank, so the text
                # goes on with the row above ("``ImageCms.versions()`` |
                # :py:func:`PIL.features.version_module` with" / "| ``feature=...``")
                table_row[2] = f"{table_row[2]} {row}".strip()
            elif row:
                if table_row:
                    item = _table_row_item(table_row[1], table_row[2], table_row[0], table_header)
                    if item:
                        out.append((table_row[0], item))
                cols = re.split(r"\s{2,}", row, maxsplit=1)
                kind = table_kind if table_kind in ("removed", "deprecated") else section()
                table_row = [kind, cols[0], cols[1] if len(cols) > 1 else ""]
            continue
        md_row = _MD_TABLE_ROW.match(raw)
        if md_row:
            flush()
            cells = [c.strip() for c in raw.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c):
                md_table_rows = 1  # separator: the row before it was the header
                continue
            if md_table_rows == 0:
                md_header = " ".join(cells)
                md_header_kind = _section_kind(md_header)
                md_table_rows = -1  # header seen, waiting for the separator
                continue
            if md_table_rows >= 1 and cells:
                kind = md_header_kind if md_header_kind in ("removed", "deprecated") else section()
                item = _table_row_item(cells[0], cells[1] if len(cells) > 1 else "", kind, md_header)
                if item:
                    out.append((kind, item))
            continue
        md_table_rows = 0
        if _CHANGE_DIRECTIVE.match(raw):
            flush()
            if in_change[0] is not None:
                del stack[in_change[0][1]:]  # the last block's own headings
            in_change[0] = (len(raw) - len(raw.lstrip()), len(stack))
            change_kind[0] = None
            parents.clear()  # each change is a block of its own
            continue
        tag_line = _CHANGE_TAGS.match(raw)
        if tag_line:
            flush()
            change_kind[0] = _tags_kind({t.strip().lower() for t in tag_line.group(1).split(",")})
            continue
        if _CHANGE_FIELD.match(raw):
            continue
        if not raw.strip():
            j = next((k for k in range(i + 1, len(lines)) if lines[k].strip()), len(lines))
            nb = _BULLET.match(lines[j]) if j < len(lines) else None
            if cur and cur_indent is not None and nb and len(nb.group(1)) > cur_indent:
                continue  # blank line before a nested list stays inside the item
            if cur and cur_indent is None and nb and len(nb.group(1)) >= para_indent \
                    and _introduces_list(cur) and not any(k in code_at for k in range(i, j)):
                continue  # "The following settings were removed:" and its list
            if cur and j < len(lines) and _points_back(lines, i, j, cur_indent, para_indent, code_at):
                points_back_at = j
                continue  # "...in a number of methods." / "These methods are:" / the list
            flush()
            continue
        if _RST_UNDERLINE.match(raw):
            flush()
            continue
        bullet = _BULLET.match(raw)
        if bullet:
            # a top-level bullet, or a nested one: each nested change is an
            # item, with its parent's text as context. A parent that is a
            # statement of its own ("Remove previously deprecated code.")
            # stays an item too, a bare sweep that removes everything
            # deprecated before it. One that introduces its list ("The
            # following are removed:", "The ``is_dst`` argument is removed
            # from:") says nothing alone: it is read with each of its items.
            ind = len(bullet.group(1))
            nested = bool(cur) and cur_indent is not None and ind > cur_indent
            # a paragraph ending "...:" right before a list introduces it
            intro = bool(cur) and _introduces_list(cur) and (nested or (cur_indent is None and ind >= para_indent))
            parent_text = _CTX_SPLIT(" ".join(cur)) if nested or intro else None
            # where the parent sits: a list at or past a paragraph's indent is its own
            parent_at = cur_indent if cur_indent is not None else para_indent - 1
            if intro and parent_text is not None:
                # what it says before introducing the list ("``foo`` is
                # deprecated. Use one of these:") is an item of its own
                said = _sentences(parent_text)[:-1]
                cur[:] = [" ".join(said)] if said else []
            flush()
            marker = "1" if raw.lstrip()[:1].isdigit() else raw.lstrip()[:1]
            while parents and (parents[-1][0] >= ind or (
                    parents[-1][2] is not None and ind <= parents[-1][2][0] and marker != parents[-1][2][1])):
                parents.pop()
            if parent_text is not None:
                parents.append((parent_at, parent_text, (ind, marker) if cur_indent is None else None))
            cur_section = section()
            cur_indent = len(bullet.group(1))
            cur.append(_BULLET.sub("", raw, count=1).strip())
        else:
            if not cur:
                cur_section = section()
                cur_indent = None
                para_indent = len(raw) - len(raw.lstrip())
                # a paragraph no deeper than a list's items ends that list
                while parents and (para_indent <= parents[-1][0] or (
                        parents[-1][2] is not None and para_indent <= parents[-1][2][0])):
                    parents.pop()
                goes_on[0] = follows_code and bool(_GOES_ON.match(raw.strip()))
                dots = re.match(r"(?:\.\.\.|\u2026)\s*", raw.strip())
                if dots and named_heading[0]:
                    cur.append(f"{named_heading[0]} {raw.strip()[dots.end():]}")
                    continue
            cur.append(raw.strip())
    flush()
    return out


_CHANGE_DIRECTIVE = re.compile(r"^\s*\.\.\s+change::\s*$")
_CHANGE_TAGS = re.compile(r"^\s*:tags:\s*(.+?)\s*$")
_CHANGE_FIELD = re.compile(r"^\s*:(?:tickets|versions|title|changeset|pullreq|references):")


def _tags_kind(names: set) -> str | None:
    if names & {"removed", "remove"}:
        return "removed"
    if any(n.startswith("deprecat") for n in names):
        return "deprecated"
    if names & _BENIGN_TAGS:
        return "benign"
    return None


# separates an item from its parent's text (context for its kind only)
_CTX = "\x1f"


def _CTX_SPLIT(text: str) -> str:
    return text.split(_CTX, 1)[0]


_TRAILING_REFS = re.compile(r"(?:\s*:(?:pr|issue|ghissue|bpo|user|cve):`[^`]*`)+\s*$")


def _introduces_list(parts: list[str]) -> bool:
    """Does the item so far end by introducing a list ("...are:")?"""
    text = _TRAILING_REFS.sub("", " ".join(parts)).rstrip()
    return text.endswith(":")


# "These methods are:", "This includes:", "The functions in question are:":
# a line that points back at the text above it and on to the list below
_POINTS_BACK = re.compile(
    r"^\s*(?:(?:this|these|those|they|it|which)\s+(?:also\s+)?(?:includes?|are|were|is|was)|"
    r"(?:these|those|the)\s+(?:affected\s+)?[a-z]+(?:\s+in\s+question)?\s+(?:are|were|include))\s*:\s*$",
    re.IGNORECASE)


def _points_back(lines: list[str], blank: int, j: int, item_indent: int | None, para_indent: int,
                 code_at: set[int]) -> bool:
    """After a blank line, is lines[j] a "These methods are:" that belongs
    to the item above it (it says what the list is) rather than a heading
    over the list? Pandas writes "Deprecated the automatic downcasting ...
    in a number of methods.", a blank line, "These methods are:", the list."""
    if not _POINTS_BACK.match(lines[j]):
        return False
    indent = len(lines[j]) - len(lines[j].lstrip())
    # under a bullet, the line must be the bullet's own text
    if (indent <= item_indent) if item_indent is not None else (indent < para_indent):
        return False
    after = next((k for k in range(j + 1, len(lines)) if lines[k].strip()), len(lines))
    return after < len(lines) and bool(_BULLET.match(lines[after])) \
        and not any(k in code_at for k in range(blank, after))


_LEADING_REFS = re.compile(
    r"^\s*(?:(?:`#\d+\s*<[^>]*>`_|:(?:issue|pr|ghissue|bpo|user|cve):`[^`]*`|#\d+)\s*[,:]?\s*)+")
_LIST_IS_WHAT_CHANGED = re.compile(
    r"^\W*(?:(?:remov|deprecat|renam|drop|delet|expir|mov)\w*\s+)?(?:(?:the|all|of|other)\s+)*"
    r"(?:following|these|those|several|some|many|a\s+(?:number|few|couple)\s+of)\b", re.IGNORECASE)
# "The ``is_dst`` argument is removed from:", "Passing a ``spider`` argument
# to the following methods is deprecated:": a parameter of each listed API
_LISTED_PARAM = re.compile(
    r"`{1,2}([a-zA-Z_]\w*)`{1,2}\s+(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword|"
    r"(?:fitted\s+)?attribute)s?\b|"
    r"\b(?:option|param|parameter|argument|arg|kwarg|keyword argument|keyword|(?:fitted\s+)?attribute)s?\s+"
    r"`{1,2}([a-zA-Z_]\w*)`{1,2}", re.IGNORECASE)


_LEADING_NAMES = re.compile(
    r"^\W*?((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?(?:\s*(?:,|/|&|\band\b|\bor\b)\s*)*)+)")


def _leading_apis(line: str) -> list[str]:
    """The names an item opens with: "``a``, ``b`` and ``c`` — ..." gives
    a, b and c."""
    m = _LEADING_NAMES.match(line)
    return list(dict.fromkeys(_extract_apis(m.group(1)))) if m else []


# what holds a list's items: "removed from ``Field``:", "The following
# methods of ``Headers``", "the following functions in ``numpy.lib``"; not
# "in favour of ``X``" or "instead of ``X``", which name replacements
# an item that opens with where its names live: "From ``jax.core``: ``a``, ``b``"
_ITEM_CONTAINER = re.compile(
    r"^\W*(?:from|in)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?([A-Za-z_][\w.]*)(?:\(\))?`{1,2}"
    r"(?:\s+(?:module|package|namespace|submodule|class))?\s*:\s*", re.IGNORECASE)
_LIST_CONTAINER = re.compile(
    r"(?:\b(?:from|in|within|on)|\b(?:methods?|attributes?|members?|functions?|parameters?|arguments?|"
    r"options?|properties|fields?|settings?|names?|classes|keywords?)\s+of)\s+(?:the\s+)?"
    r"(?::\w+:|\{\w+\})?`{1,2}~?\.?@?([A-Za-z_][\w.]*)(?:\(\))?`{1,2}", re.IGNORECASE)


# "Use one of the following instead:": a list of what to use, not of changes
_LIST_OF_REPLACEMENTS = re.compile(
    r"\b(?:use|try|switch\s+to|migrate\s+to)\s+(?:one\s+of\s+)?(?:the\s+following|these|those)\b|"
    r"^\W*(?:alternatives?|replacements?)\b|\b(?:instead,?\s+use|use\s+instead)\s*:?\s*$", re.IGNORECASE)


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+(?=[A-Z`*(:])", text.strip())


# "Functions removed in favour of ...:", "Classes that were deprecated:": a
# kind of thing, then what happened to the listed ones
_CATEGORY_CHANGED = re.compile(
    r"^\W*(?:(?:the|all|some|other|several|many|these|those|deprecated|public|private|internal|old|legacy|"
    r"previously|formerly|already)\s+)*"
    r"(?:[\w-]+\s+)?(?:functions|methods|classes|modules|attributes|members|names|apis|parameters|arguments|"
    r"options|settings|properties|aliases|constants|features|types|objects|keywords|hooks|fields|commands|"
    r"decorators|exceptions|warnings|functionality)"
    # "Four methods of the ``ndarray.ctypes`` object have been deprecated"
    r"(?:\s+(?:of|in|on|from)\s+(?:the\s+)?(?::\w+:|\{\w+\})?`{1,2}[^`]+`{1,2}"
    r"(?:\s+(?:object|class|module|package|namespace|type))?)?"
    r"\s+(?:(?:that\s+)?(?:have|has)\s+been\s+|"
    r"(?:that\s+)?(?:were|are|is|was)\s+(?:now\s+)?)?(?:remov|deprecat|renam|drop|delet|expir|mov)", re.IGNORECASE)
# the list is what something happens in or to: "deprecated in these
# functions", "passing a ``spider`` argument to the following methods",
# "implementations of one of the following hooks"
_LIST_AS_COMPLEMENT = re.compile(
    r"\b(?:in|for|from|to|on|by)\s+(?:all\s+of\s+)?(?:the\s+following|these|those)\b|"
    r"\b(?:use|usage|behaviou?r|implementations?|calls?|instances?|subclasses)\s+of\s+(?:\w+\s+of\s+)?"
    r"(?:the\s+following|these|those)\b", re.IGNORECASE)


# "..., including, but not limited to:", "such as:": examples of what the
# sentence says, unless they are where it happened ("in several functions,
# including:")
_EXAMPLES_FOLLOW = re.compile(
    r"\b(?:including|includes|such\s+as|e\.g\.|for\s+(?:example|instance)|namely)"
    r"(?:\s*,?\s*but\s+not\s+limited\s+to)?\s*[:,]?\s*$", re.IGNORECASE)
_IN_SOME = re.compile(
    r"\b(?:in|from|to|on|for|of|by)\s+(?:the\s+|all\s+|several\s+|some\s+|many\s+|various\s+|multiple\s+|"
    r"(?:a\s+)?(?:number|few)\s+of\s+)+(?:\S+\s+){0,2}?(?:functions|methods|classes|apis|modules|places|objects|"
    r"calls|types|parameters|arguments)\b", re.IGNORECASE)
# "...have been removed. This includes:", "These are:": the list belongs to
# the sentence before, which says what happened to its items
_LIST_IS_EXAMPLES = re.compile(
    r"^\W*(?:(?:this|these|that|those|they|it|which)\s+)?(?:also\s+)?"
    r"(?:includes?|including|are|is|were|was|e\.g\.|for\s+(?:example|instance)|such\s+as|namely)\s*:?\s*$",
    re.IGNORECASE)


# "These methods are:", "The functions in question are:": the list is what
# an earlier sentence spoke of ("... downcasting in a number of methods.")
_LIST_IS_THOSE = re.compile(
    r"^\W*(?:these|those|the)\s+(?:affected\s+)?([a-z]+)(?:\s+in\s+question)?\s+(?:are|were|include)\s*:?\s*$",
    re.IGNORECASE)


def _list_sentence(parent: str) -> str:
    """The sentence of a list's parent that says what its items are: the
    last one, the one before a bare "This includes:", or the one a "These
    methods are:" points back to (the last that speaks of methods)."""
    sents = _sentences(_LEADING_REFS.sub("", parent))
    if len(sents) > 1 and _LIST_IS_EXAMPLES.match(sents[-1]):
        return sents[-2]
    those = _LIST_IS_THOSE.match(sents[-1]) if len(sents) > 1 else None
    if those:
        noun = those.group(1).lower()
        stem = noun[:-2] if noun.endswith(("sses", "xes", "ches", "shes")) else \
            noun[:-1] if noun.endswith("s") and not noun.endswith("ss") else noun
        spoken_of = re.compile(rf"\b{re.escape(stem)}(?:e?s)?\b", re.IGNORECASE)
        return next((s for s in reversed(sents[:-1]) if spoken_of.search(s)), sents[-2])
    return sents[-1]


def _list_role(parent: str) -> str:
    """What a parent that introduces a list says about its items, going by
    its last sentence (the one that introduces the list): "changed" ("The
    following are removed:", "Deprecated these:", "Other renames:"), "about"
    (something about each item: "The ``x`` argument is removed from:",
    "Directly constructing the following classes is deprecated:", "Affected
    functions are:"), or "replacements" ("Use one of the following
    instead:")."""
    last = _list_sentence(parent)
    if _LIST_OF_REPLACEMENTS.search(last):
        return "replacements"
    if _LIST_AS_COMPLEMENT.search(last):
        return "about"
    if _LIST_IS_WHAT_CHANGED.match(last) or _CATEGORY_CHANGED.match(last) \
            or (len(last.split()) <= 3 and _kind_of(_prose(last))[0]):
        return "changed"
    return "about"


def _in_table(borders: int) -> bool:
    """reST simple tables have three borders: top, under the header, bottom."""
    return borders % 3 in (1, 2)


def _kind_of(text: str):
    """The kind of change a sentence describes, and how sure that is. A
    removal to come ("``foo`` will be removed in 3.0", "are deprecated, and
    will be removed in a future release:") is a deprecation, not a removal."""
    now = _NOT_REMOVED.sub(" ", _INCIDENTAL_REMOVAL.sub(" ", _DOCS_REMOVAL.sub(" ", _FUTURE_REMOVAL.sub(" ", text))))
    for patterns, k in ((_BREAKING_PATTERNS, "removed"),
                        (_DEPRECATION_PATTERNS, "deprecated"),
                        (_RENAME_PATTERNS, "renamed")):
        for p, c in patterns:
            if p.search(now if k == "removed" else text):
                return k, c
    return None, "low"


# words in code spans are names, not verbs: "column names such as ``add``,
# ``remove``" removes nothing
_CODE_SPAN = re.compile(r"(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)")
# SQLAlchemy/Mako-style category tags: "**[sql] [usecase]** ..."
_TAGS = re.compile(r"^\W*?(?:\*\*)?((?:\[[\w ]+\]\s*)+)(?:\*\*)?\s*")
# "`opentelemetry-sdk`: ...", "**dagster-dbt**: ...", "[dagster-dbt] ...":
# the package an item is about, in a changelog several packages share. A
# tag names a distribution (it has a hyphen), so "logs:" or "Fix:" isn't one
_LEAD_COLON = re.compile(r"^(?:[-*+]\s+)?[^\w`*\[\n]{0,3}([^:\n]{1,120}?):(?:\s|$)")
_LEAD_BRACKETS = re.compile(r"^(?:[-*+]\s+)?[^\w`*\[\n]{0,3}\[([^\]\n]{1,120})\]\s")
_DIST_NAME = re.compile(r"(?:`{1,2}|\*\*)?([A-Za-z][\w.]*(?:-[\w.]+)+)(?:`{1,2}|\*\*)?")


def _package_tags(text: str) -> tuple[str, ...]:
    """The distributions a release-note item opens by naming as its
    subject, normalized ("opentelemetry-sdk"), or () when it doesn't."""
    m = _LEAD_COLON.match(text) or _LEAD_BRACKETS.match(text)
    if not m:
        return ()
    tags = []
    for part in re.split(r"\s*(?:,|&|/|\band\b)\s*", m.group(1).strip()):
        name = _DIST_NAME.fullmatch(part)
        if not name:
            return ()  # "Fix: ...", "The `a-b` option: ..."
        tags.append(_dist_key(name.group(1)))
    return tuple(tags)


def _dist_key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _for_sibling(entry: "ChangeEntry", package: str) -> bool:
    """Is this note tagged only for other packages of the family
    ``package`` belongs to (``opentelemetry-sdk`` when checking
    ``opentelemetry-api``)? Those are about the other package."""
    if not entry.packages:
        return False
    me = _dist_key(package)
    family = me.split("-")[0]
    return all(t != me and t.split("-")[0] == family for t in entry.packages)


_BENIGN_TAGS = {"feature", "usecase", "bug", "performance", "typing", "tests", "misc",
                "documentation", "doc", "docs", "installation", "platform"}
# "Remove deprecated ``a`` and ``b`` from ``FastAPI``": a and b belong to FastAPI
_FROM_OWNERS = re.compile(
    r"\bfrom\s+(?:the\s+)?((?:(?::\w+:|\{\w+\})?`{1,2}~?\.?[A-Za-z_][\w.]*(?:\(\))?`{1,2}"
    r"(?:\s*,\s*|\s*,?\s*(?:and|or)\s+)?)+)", re.IGNORECASE)


def _prose(text: str) -> str:
    return _CODE_SPAN.sub("NAME", text)


def _looks_like_code(text: str) -> bool:
    """A pasted example ("select( func.sum(table.c.value).over(...") or a bare
    cross-reference, not a sentence about a change."""
    if any(not span.startswith((":ref:", ":doc:")) for span in _CODE_SPAN.findall(text)):
        return False  # "- ``pkg.a``" under a Removed heading names an API
    words = re.findall(r"(?<![\w.(=])[A-Za-z]{2,}(?![\w(=.])", _CODE_SPAN.sub(" ", text))
    return not words


def _classify_item(line: str, section: str | None, version: str) -> list[ChangeEntry]:
    """Turn one release-note item into change entries (one per API it names)."""
    line, _, parent = line.partition(_CTX)
    packages = _package_tags(line) or (_package_tags(parent) if parent else ())
    # an item of a list its parent introduces. "The following settings have
    # been renamed:" says what each item is. "The ``is_dst`` argument is
    # removed from:" and "Directly constructing the following classes is
    # deprecated:" say what happened to something about each item, so the
    # two are read as one sentence, and only the item's own names count
    listed = intro = None
    role = _list_role(parent) if parent and _introduces_list([parent]) else None
    if role == "replacements":
        return []
    examples = False
    if role == "about" and not _kind_of(_prose(line))[0]:
        # an item that says nothing itself ("``make_aware()``") completes its
        # parent's sentence; one that does ("``X`` is removed") stands alone
        listed, intro = line, parent
        line, parent = f"{parent} {line}", ""
        # "Migrated the codebase to remove all pre-2.0 behaviors, including,
        # but not limited to: The ``.bind`` attribute": what the item names
        # is what was removed (not so "in several functions, including:")
        sentence = _list_sentence(intro)
        examples = bool(_EXAMPLES_FOLLOW.search(sentence) and _kind_of(_prose(sentence))[0]
                        and not _IN_SOME.search(sentence))
    tags = _TAGS.match(line)
    if tags:
        names = {t.strip().lower() for t in re.findall(r"\[([\w ]+)\]", tags.group(1))}
        line = line[tags.end():]
        if section is None:
            section = _tags_kind(names)
    if _looks_like_code(line):
        return []
    # "Fixed a regression in :class:`TSNE` where it no longer supported
    # metrics ...": what the bug did, which the fix undoes
    kind, conf = _kind_of(_prose(_BUG_CLAUSE.sub(" ", line, count=1)))
    context = None
    parent_words = len(_TRAILING_REFS.sub("", parent).split())
    # a list's introduction ("The following ... are removed:") is about its
    # list, however long
    if parent and (parent_words <= 20 or _SWEEP.search(parent) or _introduces_list([parent])):
        # only a short statement ("Remove previously deprecated code.", "The
        # old names are deprecated.") says what its list is; a paragraph that
        # mentions "removal of a deprecated keyword" in passing doesn't.
        # A list's own sentence says what its items are ("``foo`` is
        # deprecated. The following were removed:"), else the whole parent.
        p_kind, p_conf = _kind_of(_prose(_list_sentence(parent))) if role else (None, "low")
        if not p_kind:
            p_kind, p_conf = _kind_of(_prose(parent))
        # "``pass_context`` replaces ``contextfunction``" under "The old
        # names are deprecated."; "``contextfunction`` is replaced by
        # ``pass_context``" under "Remove previously deprecated code.":
        # the parent says what happened to the names the child lists
        parent_decides = kind is None or (p_kind == "removed" and kind in ("renamed", "deprecated")
                                          and not _FUTURE_REMOVAL.search(line))
        if p_kind and parent_decides:
            kind, conf, context = p_kind, p_conf, parent
    # under "The following settings have been removed:" each item is what
    # changed: the names it opens with, not those its explanation mentions
    lead_apis: list[str] = []
    held_by = None
    if role == "changed":
        in_item = _ITEM_CONTAINER.match(line)
        if in_item:
            held_by, lead_apis = in_item.group(1), _leading_apis(line[in_item.end():])
        else:
            held = _LIST_CONTAINER.search(_list_sentence(parent or context or ""))
            held_by, lead_apis = (held.group(1) if held else None), _leading_apis(line)
    leads = {a.rsplit(".", 1)[-1] for a in lead_apis}
    subjects: set[str] = set()  # names a "``a`` methods of ``X``" phrase makes the subject

    apis = _extract_apis(line)
    # everything named after "in favor of" / "use" / "replaced by" is a
    # replacement, not something that changed
    repl_at = _replacement_at(line)
    replacements: list[str] = []
    if repl_at:
        replacements = _replacement_names(line, repl_at)
        # only replacements named: nothing identifies what changed
        apis = [a for a in apis if a not in replacements]
    # "``download_name`` replaces ``attachment_filename``": the new name first
    swaps: list[tuple[str, str]] = []
    swap_owned: list[str] = []
    for m in _REPLACES.finditer(line):
        old_name, new_name, holder = m.group(2), m.group(1), m.group(3)
        if holder:
            swap_owned.append(f"{holder}.{old_name}")
            apis = [swap_owned[-1] if a == old_name else a for a in apis if a != holder]
            old_name = swap_owned[-1]
        swaps.append((old_name, new_name))
    if swaps:
        replacements += [new for _, new in swaps]
        apis = [a for a in apis if a not in replacements]
    replacements = list(dict.fromkeys(replacements))
    # "a, b and c are deprecated in favour of x, y and z respectively": pair by
    # order, and only when the counts agree. One replacement for several old
    # names is ambiguous, so none of them gets one.
    paired: dict[str, str] = {}
    if replacements:
        own = _PARAM_OWNER.search(line)
        # "``Retry`` options ``a``, ``b`` in favour of ``x``, ``y``": the owner
        # isn't one of the things being replaced
        olds = [a for a in apis if not (own and a == own.group(1).rstrip("()"))]
        if repl_at and len(replacements) == len(olds) and not _qualified(line, repl_at):
            paired = dict(zip(olds, replacements, strict=True))
        for old_name, new_name in swaps:
            paired.setdefault(old_name, new_name)

    if section == "removed":
        # everything under a "Breaking changes" heading breaks, except explicit
        # deprecations; a rename there has no compatibility alias
        if kind == "deprecated" and re.search(r"\bdeprecat", line, re.IGNORECASE) \
                and not re.search(r"\bremov", line, re.IGNORECASE):
            pass  # an explicit deprecation listed under "Breaking changes"
        elif kind == "deprecated" and _FUTURE_REMOVAL.search(line):
            pass  # "``Reader`` will be removed": not yet, whatever the heading
        elif kind == "deprecated":
            kind = "removed"  # "use X instead" under "Removals" is advice, not a deprecation
        elif kind == "renamed":
            kind = "changed"
        else:
            kind = "removed"
        conf = "high"
    elif section == "deprecated":
        kind = "removed" if kind == "removed" and re.search(r"\bremoved\b", line, re.IGNORECASE) \
            and not re.search(r"will be removed", line, re.IGNORECASE) else "deprecated"
        conf = "high"
    elif kind is None:
        return []
    else:
        if section == "benign" or _FIX_LINE.match(line):
            # keyword hits under "Bug fixes"/"Features" are mostly noise
            # ("Fixed crash when removing an item"); keep only strong wording
            if _RANK[conf] < 2:
                return []
            conf = "medium"
        if not apis:
            conf = "low"

    if _UNDONE.search(line):
        # "Reverted deprecation of ``fill_method=None`` in ...", "Match
        # ``pandas`` reverting ``apply`` deprecation": nothing changes
        return []
    if _TYPE_CHANGE.search(line):
        # "Replace attribute ``named_steps`` ``dict`` to :class:`utils.Bunch`":
        # what the attribute holds changes, the attribute stays
        conf = "low"
    if _PROPOSED.search(re.sub(r"https?://\S+", " ", line)):  # (not "slep009/proposal.html")
        # "A current PDEP proposes the deprecation and removal of the
        # keywords ``inplace`` and ``copy``": not decided yet
        conf = "low"
    if _CONDITIONAL.match(_prose(line)):
        # "If only a name is passed to ``option()``, Click suggests...": what
        # happens under a condition, not a change to every use of the API
        conf = "low"

    repl = _REPLACEMENT.search(line)
    replacement = repl.group(1).rstrip(".") if repl else None
    targets = [a for a in apis if a != replacement] or (apis[:1] if apis else ["unknown"])
    if repl and _qualified(line, repl):
        replacement = None  # advice ("use X with a float dtype"), not a drop-in
    # "Not passing a *container* argument to `.BboxBase.anchored` is now
    # deprecated": the calls that leave it out, which no parameter names
    not_passing = _NOT_PASSING.search(line)
    lead_params = None if not_passing else _OWNERS_PARAMS.match(line)
    param_of = None if lead_params or not_passing else _param_of(line)
    kw_from = None if (param_of or lead_params or not_passing) else (
        _KEYWORD_FROM.search(line) or _PASSING_KW.search(line) or _keyword_in(line, apis))
    if lead_params:
        # ":hook:`pytest_ignore_collect` - the ``path`` parameter";
        # "``bleach.clean``, ``Cleaner``: the ``tags`` and ``protocols`` arguments"
        params = _extract_apis(lead_params.group(2))
        targets = [f"{o.rstrip('()')}.{p}" for o in _extract_apis(lead_params.group(1)) for p in params]
        subjects |= set(params)
    elif param_of:
        # "The ``even`` argument of ``simpson`` has been removed": simpson.even;
        # "The ``kind`` argument to ``sort`` and ``argsort``": both
        owners = [param_of.group(2)]
        params = [param_of.group(1)]
        if isinstance(param_of, _ParamOf) and param_of.owner_at is not None:
            owners = [*_run_before(line, param_of.owner_at)[1], *owners]
        if isinstance(param_of, re.Match):
            owners += _span_run(line, param_of.end())
            # "Passing the `condition`, `x`, and `y` parameters to `where`":
            # every parameter of the list, and the phrase is one subject
            first, before = _run_before(line, param_of.start())
            params = [*before, *params]
            end = _run_end(line, param_of.end())
            collapsed = f"{line[:first]}``members``{line[end:]}"
            if _is_subject(collapsed, "members") or _main_verb_changes(collapsed, first + len("``members``")):
                subjects.update(params)
        # "of undocumented ``ModelAdmin.log_addition()``, ``log_change()``":
        # a bare owner listed after a dotted one lives beside it
        beside = _siblings(line, [o.rstrip("()") for o in owners if "." in o])
        owners = [beside.get(o.rstrip("()"), o) for o in owners]
        # "The ``where_class`` property of ``Query`` and the ``where_class``
        # argument to the private ``get_extra_restriction()`` methods of
        # ``ForeignObject``": a member phrase before it is a change of its
        # own; one that names the owner says whose it is
        earlier: list[str] = []
        if isinstance(param_of, re.Match):
            for names_text, holders_found, owners_named, _, tail in _all_members_of(line):
                holders = [h.rstrip("()") for h in holders_found]
                names_here = [a for a in _extract_apis(_ASIDE.sub(" ", names_text)) if a not in holders]
                if not owners_named:
                    continue
                if tail <= param_of.start():
                    earlier += [n if "." in n else f"{h}.{n}" for n in names_here for h in holders]
                else:
                    owners = [q for o in owners for q in (
                        [f"{h}.{o.rstrip('()')}" for h in holders]
                        if "." not in o and o.rstrip("()") in names_here else [o])]
        # "The `sample_weight` parameter in `predict` for :meth:`cluster.KMeans.predict`":
        # the dotted names say whose predict
        named = set(owners)
        owners = [q for o in owners for q in ([a for a in targets if "." in a and "." not in o and a not in named
                                               and a.rsplit(".", 1)[-1] == o.rstrip("()")] or [o])]
        lasts = {o.rstrip("()").rsplit(".", 1)[-1] for o in owners}
        others = [a for a in targets if "." in a and a not in owners and a.rsplit(".", 1)[-1] not in lasts
                  and _is_subject(line, a.rsplit(".", 1)[-1])]
        targets = [f"{o.rstrip('()')}.{p}" for o in dict.fromkeys(owners) for p in dict.fromkeys(params)]
        # "The ``Map`` ``charset`` parameter and ``Request.url_charset``
        # property are deprecated": the property too
        targets += [a for a in [*earlier, *others] if a not in targets]
        if _NO_LONGER_TAKES.search(line):
            subjects.add(param_of.group(1))  # what the functions no longer take
    elif kw_from:
        # "Remove keyword ``mangle_dupe_cols`` from ``read_csv`` and ``read_table``",
        # "Deprecated unused arguments ``encoding`` and ``verbose`` in
        # :meth:`Series.to_excel`", "passing ``keep_empty=True`` to `.PdfPages`"
        clauses, clauses_end = _param_clauses(line, kw_from.start(1))
        params = [p for ps, _ in clauses for p in ps]
        clause_owners = [o for _, os in clauses for o in os]
        beside = _siblings(line, [o for o in clause_owners if "." in o])
        with_params = [f"{beside.get(o, o)}.{p}" for ps, os in clauses for o in os
                       if o in apis or o.rsplit(".", 1)[-1] in apis for p in ps]
        if not with_params and kw_from.re is _KEYWORD_FROM:
            # owners named further on: "parameter ``n`` of several
            # distributions, ... the distribution ``moment`` method"
            params = re.findall(r"`{1,2}([a-zA-Z_]\w*)`{1,2}", kw_from.group(1))
            with_params = [f"{o}.{p}" for o in _extract_apis(line[kw_from.end():]) if o in apis and o not in params
                           for p in params]
        if with_params:
            # and what the item names before: "Removed deprecated
            # :attr:`Timestamp.freqstr` and argument ``freq`` from ..."
            named_first = [a for a in _extract_apis(line[:kw_from.start()]) if a in apis and a not in params]
            targets = list(dict.fromkeys([*named_first, *with_params]))
            # passing ``x=...`` is what changes; the clauses are one subject
            collapsed = f"{line[:kw_from.start(1)]}``members`` {line[max(clauses_end, kw_from.end(1)):]}"
            if kw_from.re is not _KEYWORD_FROM or _is_subject(collapsed, "members"):
                subjects.update(params)
    holders_only: set[str] = set()  # named only as where something changed
    owner = None if (param_of or kw_from or lead_params) else _PARAM_OWNER.search(line)
    if owner and _NAMES_BEFORE.search(line[:owner.start()]):
        # "``samesite`` and ``secure`` options": the names are the options;
        # "``cryptography``'s ``CertificateRevocationList`` arguments": a type
        owner = None
    if owner:
        # "Removed ``Retry`` options ``method_whitelist``": the parameters are
        # what changed, not ``Retry`` itself
        o = owner.group(1).rstrip("()")
        params = [a for a in targets if a != o and "." not in a]
        if params:
            targets = [f"{o}.{a}" for a in params] + [a for a in targets if a in swap_owned]
    from_owners = None if (param_of or kw_from or owner or lead_params) else _FROM_OWNERS.search(line)
    if from_owners and kind in ("removed", "deprecated") and not _IMPORT_FROM.search(line) \
            and not _IMPORTING_FROM.search(line):
        # "Remove deprecated ``openapi_prefix`` from ``FastAPI``": FastAPI.openapi_prefix,
        # not FastAPI itself. "``**extra`` removed from ``Path``, ``Query``": only
        # catch-all arguments named, which release notes can't pin to a call
        owners_ = _extract_apis(from_owners.group(1))
        members = [a for a in _extract_apis(line[:from_owners.start()]) if a not in owners_]
        if members:
            targets = [m if "." in m else f"{o}.{m}" for o in owners_ for m in members]
        elif re.search(r"`\*{1,2}\w+`", line[:from_owners.start()]):
            return []
        else:
            # "Support for seven data type string aliases has been removed
            # from ``np.dtype``": something about np.dtype went, not np.dtype.
            # Unless the note says so elsewhere: "The ``mpl_toolkits.axes_grid``
            # module has been removed. All functionality from ``mpl_toolkits.axes_grid`` ..."
            in_from = [a for f in _FROM_OWNERS.finditer(line) for a in _extract_apis(f.group(1))]
            mentioned = _extract_apis(line)
            holders_only.update(o for o in owners_ if mentioned.count(o) == in_from.count(o))
    phrases = [] if (param_of or kw_from or owner or from_owners or lead_params) else _all_members_of(line)
    members_of = phrases[0] if phrases else None
    if phrases:
        # "The ``foo`` and ``bar`` methods of ``Baz`` were removed": Baz.foo
        # and Baz.bar, not Baz. "The ``define_*`` methods of ``config``":
        # names no code can contain, and config itself is still there. An
        # owner code names by another name ("properties on ``app``", "the
        # ``dt`` accessor") leaves the members bare, matched wherever they are
        composed: list[str] = []
        member_names: list[str] = []
        all_holders: list[str] = []
        for names_text, holders_found, owners_named, _, _ in phrases:
            holders = [h.rstrip("()") for h in holders_found]
            names_here = [a for a in _extract_apis(_ASIDE.sub(" ", names_text)) if a not in holders]
            member_names += names_here
            all_holders += holders
            for name in names_here:
                for h in (holders if owners_named else []) or [""]:
                    typed = "." in h or h[:1].isupper()
                    composed.append(name if "." in name or not typed else f"{h}.{name}")
        # (and what else a phrase names is part of it: "the attribute ``a``
        # to ``b`` in ``X``" renames a to b)
        in_phrases = {a for _, _, _, start, tail in phrases for a in _extract_apis(line[start:tail])}
        others = [a for a in targets if a not in all_holders and a not in member_names and a not in in_phrases
                  and not (a.startswith("__") and a.endswith("__"))]
        targets = list(dict.fromkeys(composed)) + others or ["unknown"]
        # each phrase is one subject however long its lists: "The ``a``,
        # ``b`` and ``c`` methods of ``X`` and ``Y`` (and ...) are deprecated"
        collapsed, pos = "", 0
        for _, _, _, start, tail in phrases:
            collapsed += f"{line[pos:start]}``members``"
            pos = tail
        collapsed += re.sub(r"^(?:\\s)?\s*(?:\([^()]*\))?", " ", line[pos:])
        if _is_subject(collapsed, "members") or _main_verb_changes(collapsed, collapsed.find("``members``") + 11) \
                or (section in ("removed", "deprecated") and _FOLLOWING.match(line)):
            # (under "Removals", "The following methods of `.RendererCairo`:
            # ``set_ctx_from_surface`` and ``set_width_height``" lists them)
            subjects = {a.rsplit(".", 1)[-1] for a in member_names}
    # "Import it from ``jsonschema.protocols.Validator`` instead" names where
    # the API lives now, not what changes
    new_home = _IMPORT_FROM.search(line)
    home = new_home.group(1).strip(".") if new_home else None
    dotted = [a for a in targets if "." in a and a != home]
    if dotted and not members_of:
        if _LISTED_AFTER_FIRST.search(line) and "." in targets[0]:
            # "``django.utils.translation.ugettext()``, ``ugettext_lazy()``, and
            # ``ungettext()`` are removed": the short names are siblings of the first
            parent = targets[0].rsplit(".", 1)[0]
            targets = [a if "." in a else f"{parent}.{a}" for a in targets]
        else:
            # "`pkg.connect` takes a `Config` object": the dotted names are the
            # subject. A bare name listed right after a dotted one lives beside
            # it ("the ``json.JSONEncoder`` and ``JSONDecoder`` classes"); one
            # the item opens with stays if it is what changes
            # ("``SQLALCHEMY_COMMIT_ON_TEARDOWN`` is deprecated. ... Call
            # ``db.session.commit()`` directly instead."), unless it only
            # names part of a dotted one
            beside = _siblings(line, dotted)
            opening = _OPENING_NAMES.match(line)
            opens = _extract_apis(opening.group(1)) if opening else []
            targets = list(dict.fromkeys(
                beside.get(a, a) for a in targets
                if "." in a or a in beside or (
                    a in opens and _is_subject(line, a)
                    and not any(d.startswith(f"{a}.") or d.endswith(f".{a}") or f".{a}." in d for d in dotted))))
    # "Import them directly from ``markupsafe`` instead": same names, new package
    if home:
        old_home = _IMPORTING_FROM.search(line)
        modules = {home, old_home.group(1).strip(".") if old_home else None}
        targets = [a for a in targets if a not in modules] or targets
    exc = _EXCEPT.search(line)
    excepted = [a.rsplit(".", 1)[-1] for a in _extract_apis(_clause_after(line, exc))] if exc else []
    if excepted:
        targets = [a for a in targets if a.rsplit(".", 1)[-1] not in excepted] or targets
    if _CALL_STYLE.search(line):
        # "Disallow passing non-keyword arguments to :func:`read_excel` except
        # ``io`` and ``sheet_name``" excepts parameters, which stay positional,
        # not members of read_excel. "Arguments other than ``renderer`` to
        # ``get_tightbbox``": only the names right after the phrase
        gap = re.match(r"\s*", line[exc.end():]) if exc else None
        still = _SPAN.match(line, exc.end() + gap.end()) if exc and gap else None
        if still:
            kept = {a.rsplit(".", 1)[-1] for a in [*_extract_apis(still.group(0)), *_span_run(line, still.end())]}
            targets = [a for a in targets if a not in kept] or targets
        excepted = []
    if listed is not None and intro is not None:
        # only the item's own names, not its parent's: "The ``is_dst``
        # argument is removed from: ``make_aware()``" is make_aware's is_dst
        # its own replacements: in "Removed in favour of ``x``: ``y``" y is
        # what was removed, though it follows the phrase
        swap = _replacement_at(listed)
        swapped = _replacement_names(listed, swap) if swap else []
        items_own = [a for a in _extract_apis(listed) if a not in swapped and a.rsplit(".", 1)[-1] not in excepted]
        # names the item itself composed: "``.bind`` ... from ``MetaData``"
        composed_here = [t for t in targets if "." in t and t.rsplit(".", 1)[0] in items_own
                         and t.rsplit(".", 1)[1] in items_own]
        listed_param = _LISTED_PARAM.search(intro)
        if listed_param and items_own and not composed_here:
            items_own = [f"{a}.{listed_param.group(1) or listed_param.group(2)}" for a in items_own]
        targets = composed_here or items_own or ["unknown"]
        if examples:
            bare = re.sub(r"^\W*(?:(?:the|a|an|all|any|its|legacy|old|standalone|deprecated)\s+)*", "", listed,
                          flags=re.IGNORECASE)
            subjects |= {a.rsplit(".", 1)[-1] for a in _leading_apis(bare)}
    if lead_apis:
        # an item of "The following settings were removed:" is what it opens
        # with, not what its explanation mentions; under "... removed from
        # ``Field``:" a bare name is a member of Field
        targets = [a if "." in a or not held_by else f"{held_by}.{a}" for a in lead_apis]
        # what its explanation says is gone goes too: "`field`: this argument
        # used to be a `ModelField` object, which ... no longer exists"
        targets += [a for a in apis if a not in targets and a not in lead_apis and _gone(line, a)]
    # "This does not affect the *cmp* argument to `attr.s`": attr.s stays
    targets = [a for a in targets if not _said_unaffected(line, a)] or targets
    if kind == "removed" and _FUTURE_REMOVAL.search(line) and re.search(r"\bdeprecat", line, re.IGNORECASE):
        # "Deprecates X in 1.0 and it will be removed in 1.2": a notice of a
        # removal to come, not a removal in this release
        kind = "deprecated"
    scheduled = removed_in_version(line) if kind == "deprecated" else None
    # the removal date belongs to what its own sentence names: in
    # ":class:`A` gains a method. `plot_a` is deprecated ... removed in 1.2",
    # only plot_a goes away
    scheduled_apis = set()
    removal = _REMOVED_IN.search(line) if scheduled else None
    if removal:
        m = removal
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z:`*(])", line)
        pos = 0
        for sent in sentences:
            start = line.find(sent, pos)
            pos = start + len(sent)
            if start <= m.start() < pos:
                scheduled_apis = {a.rsplit(".", 1)[-1] for a in _extract_apis(sent)}
                break
    values = _named_values(line)
    doing = _doing_something(line)
    seen = set()
    entries = []
    for api in targets[:32]:
        if api in seen:
            continue
        seen.add(api)
        c = conf
        if not_passing or api in holders_only or _holds_unnamed(line, api) or _of_some(line, api) \
                or api in values or api in doing or _only_keyed(line, api):
            c = "low"
        elif api != "unknown" and api.rsplit(".", 1)[-1] not in leads and _ways_of(line, api.rsplit(".", 1)[-1]):
            c = "low"  # "Legacy forms of ``select`` removed": how it was called, not select
        elif api != "unknown" and kind in ("removed", "changed", "deprecated", "renamed") and _BEHAVIOUR.search(line) \
                and api.rsplit(".", 1)[-1] not in subjects and not _is_subject(line, _as_written(line, api)) \
                and not _signature_change(line, api.rsplit(".", 1)[-1]):
            # "`scipy.spatial.distance` now enforces that the input vectors
            # are one-dimensional", in a list of expired deprecations: it
            # behaves differently, it didn't go
            c = "low"
        elif api != "unknown" and kind in ("removed", "changed", "deprecated", "renamed") \
                and (context is None or leads) and api.rsplit(".", 1)[-1] not in leads | subjects \
                and not _is_subject(line, _as_written(line, api)) \
                and not _signature_change(line, api.rsplit(".", 1)[-1]) \
                and not (section in ("removed", "deprecated") and _leads_with(line, api)):
            # the item mentions the API but isn't about removing it
            # ("Passing dtype=... to ``DataFrame`` now raises"): a behaviour
            # change worth a warning, not proof the call breaks
            c = "low"
        entries.append(ChangeEntry(
            kind=kind, api=api, description=clip(line, 300), version=version,
            confidence=c, exceptions=excepted, replacement=_pick_replacement(api, paired)
            or (_moved_to(home, api) if home and api != "unknown" else None),
            removed_in=scheduled if c != "low" and api.rsplit(".", 1)[-1] in scheduled_apis else None,
            context=context, packages=packages,
        ))
    return entries


# the names an item opens with, perhaps after an article or a change verb:
# "``X`` is deprecated", "The ``cookie_jar`` attribute", "Remove ``detect_utf_encoding``, ..."
_OPENING_NAMES = re.compile(
    r"^\W*(?:(?:the|a|an)\s+|(?:remov|deprecat|drop)\w*\s+(?:the\s+)?(?:deprecated\s+)?)?"
    r"((?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?(?:\s*(?:,|/|&|\band\b|\bor\b)\s*)*)+)", re.IGNORECASE)


def _siblings(line: str, dotted: list[str]) -> dict[str, str]:
    """"The ``json.htmlsafe_dumps`` and ``htmlsafe_dump`` functions": each bare
    name listed right after a dotted one, with the name it has beside it
    (json.htmlsafe_dump)."""
    found: dict[str, str] = {}
    seen: set[str] = set()
    parent: str | None = None
    end = 0
    for span in _SPAN.finditer(line):
        names = _extract_apis(span.group(0))
        name = names[0] if names else ""
        joined = parent is not None and bool(line[end:span.start()].strip()) \
            and _JOINER.fullmatch(line, end, span.start()) is not None
        # not a name already named on its own ("`upcaseTokens` and
        # `downcaseTokens` - convert to using `pyparsing_common.upcaseTokens`
        # and `downcaseTokens`"), nor a reference Sphinx resolves ("`.Index`")
        relative = re.search(r"`~?\.", span.group(0)) is not None
        if joined and name and "." not in name and name not in seen and not relative:
            found.setdefault(name, f"{parent}.{name}")
        else:
            parent = name.rsplit(".", 1)[0] if name in dotted else None
        seen.add(name)
        end = span.end()
    return found


# the item opens with a list of marked names: ``a.b.c()``, ``d()``, and ``e()``
_LISTED_AFTER_FIRST = re.compile(
    r"^\W*(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\s*,\s*(?:and\s+|or\s+)?(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`))+"
    r"\s*,?\s*(?:and|or)?\s*(?::\w+:|\{\w+\})?`{0,2}")
_EXCEPT = re.compile(r"\b(?:except(?:\s+for)?|other\s+than|apart\s+from)\b", re.IGNORECASE)
_IMPORT_FROM = re.compile(
    r"\bimport\s+(?:them|it|this|these|those|the\s+\w+)?\s*(?:directly\s+)?from\s+"
    r"(?::\w+:|\{\w+\})?`{0,2}~?([a-zA-Z_][\w.]*)`{0,2}", re.IGNORECASE)
_IMPORTING_FROM = re.compile(
    r"\bimporting\b.*?\bfrom\s+(?::\w+:|\{\w+\})?`{0,2}~?([a-zA-Z_][\w.]*)`{0,2}", re.IGNORECASE)


def _moved_to(home: str, api: str) -> str:
    """Where ``api`` lives in its new home: markupsafe.escape for ``escape``
    "imported from ``markupsafe``"; the home itself when it names the API
    ("Import it from ``jsonschema.protocols.Validator``")."""
    last = api.rsplit(".", 1)[-1]
    return home if home.rsplit(".", 1)[-1] == last else f"{home}.{last}"


def _pick_replacement(api: str, paired: dict[str, str]) -> str | None:
    """The replacement paired with this API (or with its last segment, for
    ``Retry.method_whitelist`` built from ``method_whitelist``)."""
    repl = paired.get(api) or paired.get(api.rsplit(".", 1)[-1])
    return repl.rstrip(".") if repl and repl != api else None


_CHANGE_VERB = r"(?:remov|delet|drop|deprecat|renam|expir|replac|supersed)\w*"


def _leads_with(line: str, api: str) -> bool:
    """Does the item open with this API? In a list under "Removals"
    ("``matplotlib.cm.get_cmap``; use ...") the leading name is the subject."""
    # a listing ("``get_cmap``; use ...", "``get_cmap``, ``register_cmap``"),
    # not a sentence about the API ("``connect`` takes a Config object")
    # ':' is out ("``read_csv``: ... now raises" describes a behaviour change),
    # and so is a bare name with nothing after it (it says nothing)
    m = re.match(r"\s*(?::\w+:|\{\w+\})?`{0,2}~?\.?([a-zA-Z_][\w.]*)(?:\(\))?`{0,2}\s*([;,\u2014-])\s*\S", line)
    if m is None:
        return False
    ours = (api, api.rsplit(".", 1)[-1])
    if m.group(2) != ",":
        return m.group(1) in ours
    # "``get_cmap``, ``register_cmap``" lists; ":meth:`DataFrame.values`,
    # :meth:`DataFrame.xs` ... no longer silently consolidate" is a sentence
    # about them, and its verb says what changed. Every name of the run
    # leads it, not only the first
    pos, names = m.start(2), [m.group(1)]
    while more := _LISTED_NEXT.match(line, pos):
        names += _extract_apis(more.group(0))
        pos = more.end()
    if not set(ours) & set(names):
        return False
    if _LISTING_ENDS.match(line, pos):
        return True
    # "``np.geterrobj``, ``np.seterrobj`` and the related ufunc keyword
    # argument ``extobj=`` have been removed": its clause says they went
    clause = re.split(r"[.;](?:\s|$)", line[pos:], maxsplit=1)[0]
    return _kind_of(_prose(clause))[0] is not None and not _BEHAVIOUR.search(clause) \
        and not _REFUSES_SOME.match(clause)


# ":func:`read_excel`, :func:`read_json`, ... no longer accept raw string or
# byte representation of the data": they refuse some input and stay, as
# "``read_json`` no longer accepts raw strings" does (see _changed_after).
# Not "no longer accept positional arguments", which is how every call is made
_REFUSES_SOME = re.compile(
    r"\s*(?:now\s+)?(?:no\s+longer|(?:do|does)\s+not|don't|doesn't|cannot|can't|can\s+no\s+longer)\s+"
    r"(?:supports?|accepts?|takes?|allows?|handles?)\s+"
    r"(?!(?:any\s+)?(?:positional|non-keyword)\s+(?:arguments?|args?|parameters?)\b)", re.IGNORECASE)


_LISTED_NEXT = re.compile(r"\s*(?:,|\band\b|\bor\b|&|/)\s*(?:(?:and|or)\s+)?"
                          r"(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?", re.IGNORECASE)
_LISTING_ENDS = re.compile(r"\s*(?:$|[;:\u2014(]|-\s|\.(?:\s|$)|,?\s*(?:use|see|replaced|instead|in\s+favou?r)\b|"
                           # "``FigureCanvasBase.resize``, which has no effect; use ..."
                           r",\s*(?:which|whose)\b)", re.IGNORECASE)


def _is_subject(line: str, name: str) -> bool:
    """Is ``name`` what the item removes/deprecates/renames, rather than
    something it merely mentions?"""
    # what only a relative clause names isn't the subject: in
    # "``rcParams["x"]``, which controlled the orientation of ``boxplot``, is
    # deprecated" the verb is the parameter's. (A clause about the name
    # itself stays: "a `ModelField` object, which ... no longer exists")
    outside = _RELATIVE_CLAUSE.sub(",", line)
    if outside != line and not _rx(rf"(?<![\w\"']){re.escape(name)}(?!\w)").search(outside):
        return False
    act = _ACTION_OPENING.match(line)
    if act and (act.group(1) or "").lower() not in _NOT_ACTIONS \
            and not any(re.match(_CHANGE_VERB, g, re.IGNORECASE) for g in act.groups() if g):
        # "Subtracting a :class:`Timedelta` from a :class:`.Day` is no longer
        # supported", "Support for metrics ... in :class:`NearestNeighbors`
        # is deprecated": the names in the phrase take part in what changed.
        # Only "Using ``X``" straight on is a change to X itself, and
        # "Support for ``X``" is X
        verb = _phrase_end(line, act.end())
        stop = verb.start() if verb else len(line)
        doing = {g.lower() for g in act.groups() if g}
        first = _SPAN.search(line, act.end()) if doing & (_USES | {"passing"}) else None
        case = _CONDITION.match(line, _run_end(line, first.end())) if first else None
        if case:
            # "Using ``fftn`` ... with the ``s`` parameter set to ... and the
            # ``axes`` parameter set to ``None`` has been deprecated": the
            # case's names are part of it, up to what changes
            change = re.compile(r"\b" + _CHANGE_VERB, re.IGNORECASE).search(line, case.end())
            if _rx(r"(?::\w+:|\{\w+\})?`{1,2}~?\.?@?(?:[\w.]*\.)?" + _as_name(name) + r"(?:\(\))?`{1,2}").search(
                    line, case.end(), change.start() if change else len(line)):
                return False
        place = _rx(r"(?::\w+:|\{\w+\})?`{1,2}~?\.?@?(?:[\w.]*\.)?" + _as_name(name) + r"(?:\(\))?`{1,2}"
                    ).search(line, 0, stop)
        if place and place.start() >= act.start():
            between = line[act.end():place.start()]
            doing = {g.lower() for g in act.groups() if g}
            if not doing:
                return re.fullmatch(r"\s*(?:the\s+)?(?:(?!\w+ing\b)\w+\s+)?", between, re.IGNORECASE) is not None \
                    and _changed_after(line, name)
            first_named = _RUN_SO_FAR.fullmatch(between) is not None
            if first_named and "passing" in doing:
                # "Passing the `condition`, `x`, and `y` parameters to
                # `jax.numpy.where` by keyword": what is passed. Not
                # "Passing ``datetime64`` values with resolution other than
                # ...", "Passing ``nanoseconds`` greater than 999": some values
                return _PASSED.match(line, _run_end(line, place.end())) is not None
            if first_named and doing & _USES:
                rest = line[_run_end(line, place.end()):]
                return not _CONDITION.match(rest) \
                    and re.match(r"[^.;]*\b" + _CHANGE_VERB, rest, re.IGNORECASE) is not None
            # "Passing the instance using the `inst` keyword argument is deprecated"
            return _changed_using(line, name)
    return _changed_before(line, name) or _changed_after(line, name) or _changed_using(line, name)


# The patterns below are built around one name. Each is compiled the first
# time a name needs it (one long changelog has a thousand names), and only
# for a line that has the words it starts from.
_BEFORE_VERB = re.compile(r"(?:" + _CHANGE_VERB + r"|no\s+longer\s+(?:support|accept|take|export|provid)\w*)\b",
                          re.IGNORECASE)
_AFTER_VERB = re.compile(_CHANGE_VERB + r"|no\s+longer\s", re.IGNORECASE)
_USING_VERB = re.compile(r"\b(?:using|calling|accessing|importing|instantiating|creating)\s", re.IGNORECASE)


@lru_cache(maxsize=4096)
def _as_name(name: str) -> str:
    """``name`` as _is_subject's patterns look for it."""
    n = re.escape(name)
    if name.isalpha() and name.islower():
        # an ordinary word ("the same name multiple times is deprecated")
        # counts only as code: marked, dotted ("nx.info") or in a call
        n = rf"(?:(?:(?<=`)|(?<=`~)|(?<=`\.)|(?<=`@)){n}(?=(?:\(\))?`)|(?:(?<=[\w)]\.)|(?<=\()){n}\b(?![.*]))"
    # names are case-sensitive ("connections removed" isn't Connection), and
    # the head of a dotted name is not the name: "``Text.get_prop_tup`` is
    # removed" keeps Text
    # nor is a glob of it ("``matplotlib.tri.*`` submodules"), nor a longer
    # name it starts ("``HTTPConnection.request_chunked()``" is not request)
    return rf"(?-i:{n})(?!\w|\.[\w*])"


def _changed_before(line: str, name: str) -> bool:
    """"no longer supports ``x``": x goes, not what no longer supports it,
    and every name of the run it opens: "Deprecated the methods
    :meth:`Series.bool` and :meth:`DataFrame.bool`"."""
    return _BEFORE_VERB.search(line) is not None and _rx(
        r"(?:" + _CHANGE_VERB + r"|no\s+longer\s+(?:support|accept|take|export|provid)\w*)"
        r"\b" + _LEAD_IN + r"\s+" + _EARLIER_IN_RUN + r"\S*" + _as_name(name) + r"\b",
        re.IGNORECASE).search(line) is not None


# a word of the same sentence: "``getformat``. Additionally, the ``.A`` and
# ``.H`` attributes were deprecated" deprecates A and H, not getformat
_WORD = r"(?:[^\s.]|\.(?!\s+(?-i:[A-Z])))+"


def _changed_after(line: str, name: str) -> bool:
    """"``x`` is no longer supported", "``x`` no longer exists"; not "`Field`
    no longer supports arbitrary keyword arguments", which keeps Field (but
    "``@pytest.fixture`` no longer supports positional arguments": calling it
    that way breaks, and only those calls are matched)."""
    # (only worth compiling when the name comes before a verb)
    last = max((m.start() for m in _AFTER_VERB.finditer(line)), default=-1)
    first = _rx(_as_name(name)).search(line)
    return first is not None and first.start() < last and _rx(
        r"\b" + _as_name(name) + rf"(?:{_WORD})?(?:\s+{_WORD}){{0,6}}?\s+(?:{_WORD}\s+)?(?:" + _CHANGE_VERB +
        r"|no\s+longer\s+(?:supported|available|accepted|exists?|exported|importable|provided|"
        r"works?|usable)|no\s+longer\s+(?:supports?|accepts?|takes?|allows?)\s+(?:any\s+)?"
        r"positional\s+(?:arguments?|args?|parameters?))\b", re.IGNORECASE).search(line) is not None


def _changed_using(line: str, name: str) -> bool:
    """"Using the `Hub` directly ... has been deprecated"."""
    return _USING_VERB.search(line) is not None and _rx(
        r"\b(?:using|calling|accessing|importing|instantiating|creating)\s+"
        r"(?:the\s+|an?\s+)?(?::\w+:|\{\w+\})?`{1,2}~?\.?@?(?:[\w.]*\.)?" + _as_name(name) + r"(?:\(\))?`{1,2}"
        # not under a condition: "Calling ``f`` with an empty *offsets*"
        r"(?!\s+(?:with|without|when|on|in|for|from|by|as|to|if|after|before)\b)"
        r"[^.;]*\b" + _CHANGE_VERB, re.IGNORECASE).search(line) is not None


# an item about doing something with APIs, or about support for something:
# "Subtracting a ...", "Calling an axisartist Axes to mean ...", "The
# support for metrics other than ..."
_ACTION_OPENING = re.compile(
    # after any badges: scikit-learn's "|API|", "|Fix|". "The supporting
    # ``AsgiRequest``" is a thing, not something done
    r"^\W*(?:\|[\w ]+\|\W*)*(?:([A-Za-z]+ing)(?:\s+(?:or|and|and/or)\s+([A-Za-z]+ing))?\b|"
    r"(?:the\s+)?(?:support|ability|possibility)\s+(?:for|to|of)\b)", re.IGNORECASE)
# doing these to ``X`` is using X: "Importing ``escape`` and ``Markup`` from
# ``flask`` is deprecated", "Setting or accessing ``json_encoder`` raises a
# deprecation warning". Not under a condition: "Accessing ``event.guiEvent``
# after event handlers return", "Using ``Dataset.astype`` as a context manager"
_USES = {"using", "calling", "accessing", "importing", "instantiating", "creating"}
_CONDITION = re.compile(r"\s+(?:with|without|when|whenever|if|unless|after|before|while|during|outside|inside|on|in|"
                        r"for|to|by|as)\b", re.IGNORECASE)
# what may stand between a change verb and what it acts on: "Removed the
# deprecated", "Deprecated the methods", "Removal of", "Remove support for".
# Not a preposition otherwise: in "Remove special-casing in ``fields.List``",
# "Deprecated ``axis=1`` in :meth:`DataFrame.ewm`" and "replacing it with
# ``lambda_eval()``" the name after it isn't what changes
# A doing word makes it an action: "Deprecated constructing a
# :class:`DataFrame` from a list of sequences with mismatched lengths",
# "Deprecated explicit support for subclassing :class:`Index`". Using or
# calling a name is using the name ("Deprecated calling ``f``")
_LEAD_IN = (r"(?:\s+of\b)?(?:\s+(?:(?:support|use|usage|access)\s+(?:for|of|to)\b|"
            r"(?!(?:in|of|for|from|on|to|with|within|into|by|at|via|onto|under|over)\b)"
            r"(?!(?!(?:using|calling|accessing|importing|instantiating|creating|" + "|".join(sorted(
                {"thing", "nothing", "something", "everything", "anything", "string", "existing", "remaining",
                 "following", "pending", "missing", "matching", "outstanding", "starting", "during", "including",
                 "corresponding", "underlying", "leading", "trailing", "preceding", "wrapping",
                 "warning"})) + r")\b)[A-Za-z]+ing\b(?!\s+[a-z]+s\b))\S+)){0,3}?")
# the names of a run before the one looked for: "``a``, ``b`` and "
_EARLIER_IN_RUN = (r"(?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?\s*(?:,|\band\b|\bor\b|&)\s*"
                   r"(?:(?:and|or)\s+)?)*")
_PASSED = re.compile(r"(?:\s+(?:param(?:eter)?s?|arguments?|args?|keywords?|kwargs?|options?))?\s+"
                     r"(?:to|into|by|is|are|was|were|has|have|will|positionally)\b", re.IGNORECASE)
_RUN_SO_FAR = re.compile(
    r"\s*(?:the\s+)?(?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\s*(?:,|\band\b|\bor\b|&))?\s*)*",
    re.IGNORECASE)
# words ending in -ing that do nothing ("Everything in ``wrappers`` is
# deprecated"), or open a clause about something else ("Starting with 2.0, ...")
_NOT_ACTIONS = {"thing", "nothing", "something", "everything", "anything", "string", "during", "according",
                "regarding", "concerning", "including", "excluding", "following", "pending", "notwithstanding",
                "warning", "spring", "bring", "king", "ring", "sing", "wing", "ping", "swing", "ceiling", "morning",
                "evening", "beginning", "starting", "missing", "existing", "remaining", "outstanding", "matching"}
# where the phrase ends: its verb, or the end of its clause
_MAIN_VERB = re.compile(r"[,;]|:(?=\s)|\b(?:is|are|was|were|has|have|had|will|would|can|cannot|could|should|must|may|"
                        r"now|no\s+longer|does|do|did)\b|\b" + _CHANGE_VERB, re.IGNORECASE)


def _phrase_end(line: str, pos: int) -> "re.Match[str] | None":
    """Where the phrase from ``pos`` ends: _MAIN_VERB, past the commas of a
    list of names ("Using ``fftn``, ``ifftn`` ... or ``irfft2`` with the
    ``s`` parameter set to ... has been deprecated")."""
    for m in _MAIN_VERB.finditer(line, pos):
        if m.group(0) == "," and re.search(r"`(?:\(\))?\s*$", line[:m.start()]) \
                and re.match(r"\s*(?:(?:and|or)\s+)?(?::\w+:|\{\w+\})?`", line[m.end():]):
            continue
        return m
    return None


_RELATIVE_CLAUSE = re.compile(r",\s*(?:which|who)\b[^,;.]*(?:,|(?=[;.]|$))", re.IGNORECASE)
_FINITE = re.compile(r"\b(?:is|are|was|were|has|have|had|will|shall|would|should|can|could|may|might|must)\b",
                     re.IGNORECASE)


def _main_verb_changes(line: str, pos: int) -> bool:
    """Is the main verb after ``pos`` a change: "The *transOffset* parameter
    of `.Collection.set_offset_transform` and the various
    ``create_collection`` methods of legend handlers has been renamed",
    "The *cleared* parameter of ``get_renderer``, which only existed for
    AGG-based backends, has been deprecated"?"""
    rest = re.sub(r"^[^,;.]*?,\s*(?:which|that|who)\b[^,;]*,", " ", line[pos:], count=1, flags=re.IGNORECASE)
    clause = re.split(r"[.;:](?:\s|$)|\(", rest, maxsplit=1)[0]
    verb = _FINITE.search(clause)
    return verb is not None and re.match(
        r"(?:\s+(?:been|be|being|now|also|already|soon))*\s+(?:" + _CHANGE_VERB +
        r"|no\s+longer\s+(?:supported|available|accepted|exists?|exported|importable|provided|used))\b",
        clause[verb.end():], re.IGNORECASE) is not None


def _as_written(line: str, api: str) -> str:
    """The name to look for in the note: the whole dotted name where the note
    writes it ("``offsetbox.bbox_artist`` is deprecated ... call
    `.patches.bbox_artist`" deprecates only the first), else its last part
    (``Retry.method_whitelist`` from "``Retry`` options ``method_whitelist``")."""
    if "." in api and (_rx(rf"`{{1,2}}~?\.?{re.escape(api)}(?:\(\))?`{{1,2}}").search(line)
                       or _rx(rf"(?<![\w.`]){re.escape(api)}(?![\w`])").search(line)):
        # "the Optional class has been renamed to Opt, since it clashes with
        # the common typing.Optional type specifier": not typing.Optional
        return api
    return api.rsplit(".", 1)[-1]


# "Legacy forms of", "Some parameters in", "Remove parameters in the", "The
# parameter of": what follows is whose ways of being used changed
_WAYS_OF = re.compile(
    # "Deprecated the behavior of :meth:`Series.argmax` ... with all-NAs":
    # what it does in some case, not the method
    r"(?:\b(?:forms?|styles?|usages?|uses|ways|patterns|signatures|behaviou?rs?|"
    r"calling\s+(?:conventions?|styles?|forms?))\s+of|"
    # "Some parameters in ``send_file`` were renamed": not send_file
    r"\b(?:some|several|many|certain|a\s+few|other|extra|additional|unused|unknown|arbitrary)\s+"
    r"(?:keyword\s+)?(?:param(?:eter)?s|arguments|options|keywords)\s+(?:of|in|to|for)|"
    # "Remove parameters in the `save_model` call": which ones, it doesn't say
    r"\b(?:remov|deprecat|drop)\w*\s+(?:the\s+)?(?:\w+\s+)?(?:param(?:eter)?s|arguments|options|keywords)\s+"
    r"(?:of|in|to|for|from)|"
    # "The parameter of ``Annotation.contains`` is renamed": one of its parameters
    r"^\W*(?:the|an?)\s+(?:(?:first|second|third|last|positional|keyword)\s+)?(?:param(?:eter)?|argument)\s+"
    r"(?:of|in|to|for))\s+(?:the\s+)?(?:(?:legacy|old|deprecated)\s+)?", re.IGNORECASE)


def _ways_of(line: str, name: str) -> bool:
    """"Legacy forms of :func:`_sql.select` removed": ways of using ``name``
    changed, not ``name`` itself."""
    # "in ``send_file`` and ``send_from_directory``": each of them
    tail = _rx(r"(?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\(\))?\s*(?:,|\band\b|\bor\b)\s*"
               r"(?:and\s+|or\s+)?)*"
               rf"(?::\w+:|\{{\w+\}})?`{{1,2}}~?\.?(?:[\w.]*\.)?{re.escape(name)}(?:\(\))?`{{1,2}}", re.IGNORECASE)
    pos = 0
    while (head := _WAYS_OF.search(line, pos)) is not None:
        if tail.match(line, head.end()):
            return True
        pos = head.start() + 1
    return False


# "The following backported functions in :mod:`sklearn.utils` have been
# removed": what is in the module went, not the module
# "A number of constants and a function in :py:mod:`.ImageCms` have been
# deprecated": what is in the module
_UNNAMED_MEMBERS_IN = (
    r"\b(?:methods?|attributes?|propert(?:y|ies)|members?|fields?|functions?|class(?:es)?|constants?|aliases|"
    r"submodules?|helpers?|utilities|features)\s+(?:of|in|on|from)\s+(?:the\s+)?"
    r"(?:(?:class|module|package)\s+)?(?:(?::\w+)+:|\{\w+\})?`{1,2}~?\.?")
_UNNAMED_MEMBERS_HEAD = re.compile(_UNNAMED_MEMBERS_IN, re.IGNORECASE)


def _holds_unnamed(line: str, api: str) -> bool:
    """Is ``api`` named only as where unnamed members are ("functions in
    :mod:`sklearn.utils`")? Members a note names before the noun ("the
    ``a`` methods of ``X``") are composed with X elsewhere."""
    if api == "unknown":
        return False
    name = re.escape(api)
    spans = _rx(rf"`{{1,2}}~?\.?(?:[\w.]*\.)?{name}(?:\(\))?`{{1,2}}").findall(line)
    tail = _rx(rf"(?:[\w.]*\.)?{name}(?:\(\))?`{{1,2}}", re.IGNORECASE)
    held, pos = 0, 0
    while (head := _UNNAMED_MEMBERS_HEAD.search(line, pos)) is not None:
        found = tail.match(line, head.end())
        held += found is not None
        pos = found.end() if found else head.start() + 1
    return bool(held) and held == len(spans) and not re.search(
        r"`{1,2}\s+(?:methods|attributes|properties|members|fields|functions|classes|constants)\s+(?:of|in|on|from)\b",
        line, re.IGNORECASE)


def _of_some(line: str, api: str) -> bool:
    """"The ``decision_function`` on all regressors was deprecated": a member
    of some kind of object the note doesn't name, so not every object that has
    one (``SVC().decision_function`` is a classifier's)."""
    if "." in api or api == "unknown":
        return False
    return _rx(
        rf"`{{1,2}}{re.escape(api)}(?:\(\))?`{{1,2}}\s+(?:(?:methods?|attributes?|propert(?:y|ies))\s+)?"
        r"(?:on|of|for|in)\s+(?:all\s+|any\s+|some\s+)?(?:the\s+)?[a-z]+s\b(?!\s*(?::\w+:)?`)").search(line) is not None


def _gone(line: str, name: str) -> bool:
    """"a ``ModelField`` object, which was a quasi-internal class that no
    longer exists": a clause of the name's own says it is gone."""
    return _rx(
        rf"`{{1,2}}~?\.?{re.escape(name)}(?:\(\))?`{{1,2}}[^.;`]{{0,40}}?\b(?:which|that)\b[^.;`]{{0,60}}?"
        r"\b(?:no\s+longer\s+exists?|(?:has|have)\s+been\s+removed|(?:was|were|is|are)\s+(?:now\s+)?removed)\b",
        re.IGNORECASE).search(line) is not None


# what an item says an API now does ("`scipy.spatial.distance` now enforces
# that the input vectors are one-dimensional"): a change of behaviour, even
# in a list of expired deprecations. Not an error that says it is gone
_BEHAVIOUR = re.compile(
    r"\bnow\s+(?:enforces?|raises?|requires?|checks?|validates?|warns?|rejects?|returns?|errors?|fails?|emits?|"
    r"always|only|must|defaults?|uses?|coerces?|casts?|converts?|preserves?|respects?|honou?rs?|ignores?)\b"
    r"(?!\s+(?:an?\s+)?(?::\w+:)?`{0,2}(?:AttributeError|ImportError|ModuleNotFoundError)\b)", re.IGNORECASE)


_CALL_STYLE = re.compile(r"\bkeyword[- ]only\b|\bpositional[- ]only\b|\bpositionally\b|"
                         r"\b(?:positional|non-keyword)\s+(?:arguments?|args?|parameters?)\b|\bby\s+position\b",
                         re.IGNORECASE)


def _signature_change(line: str, name: str) -> bool:
    """"All parameters to ``MultiCursor`` starting from *useblit* are
    becoming keyword-only": a change to how ``name`` is called, though the
    parameters are the grammatical subject."""
    # "Passing positional arguments ``name`` and ``violation_error_message``
    # to :class:`BaseConstraint`", "arguments to ``Signer`` and ``TimestampSigner``"
    return bool(_CALL_STYLE.search(line)) and _rx(
        r"\b(?:parameters?|arguments?|args?)(?:\s+(?:(?:other\s+than|except(?:\s+for)?|but)\s+)?" + _SPANS + r")?"
        r"\s+(?:to|of|for|in)\s+(?:the\s+)?"
        r"(?:(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)\s*(?:,|\band\b|\bor\b)\s*(?:and\s+|or\s+)?)*"
        rf"(?::\w+:|\{{\w+\}})?`{{1,2}}~?\.?(?:[\w.]*\.)?{re.escape(name)}(?:\(\))?`{{1,2}}",
        re.IGNORECASE).search(line) is not None


_SPANS = (r"(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`)(?:\s*(?:,|\band\b|\bor\b)\s*(?:and\s+|or\s+)?"
          r"(?::\w+:|\{\w+\})?(?<!`)`{1,2}[^`]+`{1,2}(?!`))*")


# marks advice that isn't a drop-in replacement ("use X with a float dtype")
NO_DROP_IN = " [no drop-in replacement]"
_MD_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_STRICT_REPLACEMENT = re.compile(
    r"^(?:use\s+|it'?s\s+still\s+available\s+(?:as|under)\s+|now\s+(?:it'?s\s+)?available\s+(?:as|under)\s+)?"
    r"\[?(?:(?::\w+)+:|\{\w+\})?`{1,2}~?\.?([a-zA-Z_][\w.]*)(?:\(\))?`{1,2}\]?(?:\([^)]*\)|\[[^\]]*\])?"
    r"(?:\s+instead)?\.?$", re.IGNORECASE)


# a table header that maps old names to new ones: "Pydantic V1 | Pydantic
# V2", "Old | New", "1.x | 2.0", "Before | After", "Deprecated | Replacement"
_MAPPING_HEADER = re.compile(
    r"\b(?:old|new|before|after|previous(?:ly)?|now|replacements?|replaced|instead|"
    r"v\d+(?:\.\d+)*|\d+\.(?:\d+|x)(?:\.\d+)?)\b", re.IGNORECASE)


def _table_row_item(old: str, new: str, kind: str | None = "removed", header: str = "") -> str | None:
    """One table row ("old | what to do") as release-note text.

    Only a plain "use ``X`` instead" / "still available as ``X``" / bare
    ``X`` cell names a drop-in replacement. A cell with conditions ("Use
    ``np.asarray`` with a float dtype") still marks a removal but gives no
    replacement, so migrate never rewrites one behaviour into another.

    A table that neither its header nor its section calls a list of changes
    is a rename table if its header maps one version to another ("Pydantic
    V1 | Pydantic V2") and the row maps a name to a name. Any other row (a
    table of options, of timings) is no change at all: None.
    """
    old = old.strip().replace("\\_", "_").replace("\\*", "*")  # reST escapes: unicode\_
    new = new.replace("\\_", "_")
    if re.fullmatch(r"[a-zA-Z_][\w.]*(?:\(\))?", old):
        old = f"``{old}``"  # bare name in the first column
    new = new.strip()
    # ``ImageCms.FLAGS["MATRIXINPUT"]``: one entry of FLAGS, which no name
    # swap can rewrite
    m = None if "[" in old else _STRICT_REPLACEMENT.match(new)
    if kind not in ("removed", "deprecated"):
        if m and _MAPPING_HEADER.search(header) and m.group(1) not in ("True", "False", "None") \
                and _extract_apis(old):
            return f"{old} renamed to ``{m.group(1)}``"
        return None
    if m:
        return f"{old} replaced by ``{m.group(1)}``"
    plain = re.sub(r"`+", "", new)  # keep the advice, drop the API markers
    # a row of a deprecations table is a deprecation, whatever its cell says
    went = "deprecated" if kind == "deprecated" else "removed"
    return f"{old} {went} ({plain}){NO_DROP_IN}" if plain else f"{old} {went}"


def parse_changelog_text(text: str, version: str,
                         default_section: str | None = None) -> list[ChangeEntry]:
    """Parse a changelog/release notes body for breaking/deprecated changes.

    Understands section headings (Markdown, reST, bold, ``Heading:``): bullets
    under "Breaking changes" / "Removed" are breaking even without keywords,
    bullets under "Deprecations" are deprecations, and keyword matches under
    benign sections (bug fixes, features, docs) are discarded unless the
    wording is unambiguous.
    """
    entries: list[ChangeEntry] = []
    if not text:
        return entries
    for section, item in _items(text, default_section):
        entries.extend(_classify_item(item, section, version))
    return entries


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
            text = _follow_pointer(owner, repo, text) or text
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
        for fname, resp in zip(names, results, strict=True):
            if isinstance(resp, Exception):
                errors += 1
            elif resp.status_code == 200 and len(resp.text) > 50:
                text = _follow_pointer(owner, repo, resp.text) or resp.text
                cache_set(key, text)
                cache_set(where_key, fname)
                return text
            elif resp.status_code not in (404, 400):
                errors += 1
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
        except Exception:
            errors += 1
            continue
        ctype = resp.headers.get("content-type", "")
        if resp.status_code == 200 and len(resp.text) > 50 and "html" not in ctype:
            cache_set(key, resp.text)
            return resp.text
        if resp.status_code not in (404, 400, 403):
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
    changelog is in doc/en/changelog.rst"): that file, if it's in the repo."""
    if len(text) > 1000:
        return None
    for path in _POINTER_PATH.findall(text):
        if path.lower().startswith(("readme", "license")):
            continue
        try:
            target = _raw(owner, repo, path)
        except Exception:
            continue
        if target and len(target) > len(text):
            return target
    return None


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
        errors = [r for r in found if isinstance(r, Exception)]
        for (kind, pattern, _path), text in zip(candidates, found, strict=True):
            if text is not None and not isinstance(text, Exception):
                layout = f"{kind}|{pattern}"
                break
        if not layout and errors:
            raise errors[0]  # a failed probe isn't proof there's no layout: don't cache it
        cache_set(key, layout)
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


class _Shift:
    """A named-header match whose version is its second group, presented
    like a plain one (version in group 1)."""

    def __init__(self, m):
        self._m = m

    def group(self, i):
        return self._m.group(i + 1) if i else self._m.group(0)

    def start(self):
        return self._m.start()

    def end(self):
        return self._m.end()


def parse_sectioned_changelog(text: str, package: str, seen: set | None = None) -> list[ChangeEntry]:
    """Parse a full changelog file that's divided by version headers.
    ``seen`` collects the version of every section found, changes or not."""
    entries: list[ChangeEntry] = []

    # version headers: "Version 3.0.0", "## 3.0.0", "3.0.0 (2024-01-01)", and
    # Keep a Changelog "## [3.0.0] - 2024-01-01", linked "## [3.0.0](url)",
    # "# Release 3.0.0 (date)", "pytest 8.3.0 (2024-07-20)", "**3.0.0**"
    name = re.escape(package).replace(r"\-", "[-_]")
    ver = r"(\d+\.\d+(?:\.\d+)*(?:(?:a|b|rc|alpha|beta|\.?post|\.?dev)\.?\d*)?)"
    version_header = re.compile(
        # " 4.3.0 (date)": towncrier centres reST titles with one space
        r"^ ?(?:#{1,4}\s+)?(?:\*\*|`)?\[?(?:(?:version|release|revision)\s+|" + name + r"\s+)?v?"
        + ver + r"\b(?!\.\d)",
        re.IGNORECASE | re.MULTILINE,
    )
    # "- 0.10.0: Add support for ..." (tabulate): a version as a list item
    item_header = re.compile(r"^[-*]\s+v?" + ver + r":", re.MULTILINE)
    # "# Apache Arrow 26.0.1 (2026-11-03)": a display name before the version
    # in a Markdown heading, the version then dated or alone on the line
    named_header = re.compile(
        r"^#{1,4}\s+((?:[A-Za-z][\w.+-]*\s+){1,3})v?" + ver + r"\b(?!\.\d)\s*(?:\(|-|\u2013|\u2014|$)",
        re.MULTILINE,
    )
    found: dict[int, re.Match[str] | _Shift] = {m.start(): m for m in version_header.finditer(text)}
    for m in item_header.finditer(text):
        found.setdefault(m.start(), m)
    for m in named_header.finditer(text):
        if m.start() not in found and not re.search(r"\bpython\b", m.group(1), re.IGNORECASE):
            found[m.start()] = _Shift(m)

    splits = [found[k] for k in sorted(found)]
    if not splits:
        return entries

    for i, heading in enumerate(splits):
        ver = heading.group(1)
        if seen is not None:
            seen.add(ver)
        start = heading.end()
        end = splits[i + 1].start() if i + 1 < len(splits) else len(text)
        section = text[start:end]
        section_entries = parse_changelog_text(section, ver)
        entries.extend(section_entries)

    return entries


_TAG_VERSION = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+(?:[._-]?(?:a|b|rc|alpha|beta|post|dev)\.?\d*)?)(?![\w])",
                          re.IGNORECASE)


def version_from_tag(tag: str, package: str = "") -> str | None:
    """Pull a PEP 440 version out of a release tag.

    Handles ``v2.0.1``, ``2.0``, ``flask-3.0.1``, ``release-2.0``,
    ``pkg==1.2`` and ``Version 4.0``. Returns None for tags with no version.
    """
    from packaging.version import InvalidVersion, Version
    tag = (tag or "").strip()
    if not tag:
        return None
    for m in _TAG_VERSION.finditer(tag):
        try:
            return str(Version(m.group(1)))
        except InvalidVersion:
            continue
    return None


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

    try:
        pypi_info = get_pypi_info(package)
    except Exception as e:
        return ChangeReport([], [], [f"PyPI metadata ({_short_err(e)})"])

    repo_info = extract_github_repo(pypi_info)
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
                                 seen=versions_seen)
            f_guides = pool.submit(fetch_migration_guides, owner, repo, current_version, target_version,
                                   in_range)
        f_desc = pool.submit(get_pypi_version_info, package, target_version)

        if repo_info:
            try:
                releases = f_releases.result()
                if releases:
                    ok.append("GitHub releases")
                for rel in releases:
                    tag = rel.get("tag_name", "") or rel.get("name", "")
                    ver = version_from_tag(tag, package) or version_from_tag(rel.get("name", ""), package)
                    body = rel.get("body", "") or ""
                    if ver is None:
                        # sectioned bodies still carry their own version headers
                        all_entries.extend(parse_sectioned_changelog(body, package, versions_seen))
                        continue
                    versions_seen.add(ver)
                    all_entries.extend(parse_changelog_text(body, ver))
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


# "Remove previously deprecated code.", "All APIs deprecated in 3.x have been
# removed": everything deprecated before goes. Not "Removed the deprecated
# AsgiHandler" or "The previously deprecated configuration APIs have been
# removed": those say what they remove.
_SWEPT = (r"(?:code|apis?|functions?|functionality|features?|methods?|classes|modules?|items|things|"
          r"behaviou?rs?|parameters|arguments|options|names|aliases|attributes|properties|settings|"
          r"members|interfaces|parts|objects|usages?|code\s+paths?)")
# the general word ends its phrase: "Remove deprecated function
# is_string_like" names one, "Remove deprecated arguments from docs" is
# about somewhere else; "deprecated in 2.x" or "(#123)" may follow
_SWEPT_END = (r"(?=\s*(?:[.;,:!(]|$|(?:that|which|since|have|has|were|are|was|is|now)\b|"
              r"deprecated\s+(?:in|since|before)\b|"
              r"(?:in|from|before)\s+(?:v(?:ersion)?\s*)?\d))")
_SWEEP = re.compile(
    rf"\bremov\w*\s+(?:(?:all|the|any|of)\s+)*(?:(?:previously|formerly|already)\s+)?deprecated\s+{_SWEPT}\b"
    rf"{_SWEPT_END}|"
    rf"\bremov\w*\s+(?:(?:all|the|any)\s+)*{_SWEPT}\s+(?:that\s+(?:were|was|had\s+been)\s+)?"
    rf"(?:previously\s+)?deprecated\b(?!\s+[`\w]+\s+(?:function|method|class|module)s?\b)|"
    rf"(?:^\W*|\b(?:all|the|any)\s+)(?:(?:previously|formerly|already)\s+)?deprecated\s+{_SWEPT}\b{_SWEPT_END}"
    rf".*\b(?:(?:have|has)\s+been|are|were|is|was)\s+(?:now\s+)?removed\b|"
    rf"\b(?:all|any)\s+{_SWEPT}\s+(?:that\s+(?:were|was|had\s+been)\s+)?(?:previously\s+)?deprecated\b"
    rf".*\b(?:(?:have|has)\s+been|are|were)\s+(?:now\s+)?removed\b", re.IGNORECASE)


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
