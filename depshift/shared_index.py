"""The shared index: dependencies' release notes, fetched every six hours for everyone.

Reading one package's release notes takes dozens of requests (GitHub
releases, changelog files, docs, migration guides), and GitHub allows an
anonymous user 60 API requests an hour. A scheduled job on pyupcheck's
repository (.github/workflows/index.yml) reads them for popular packages
the way a check does and publishes what it fetched as the files of the
``index`` pre-release: one file per package, and a manifest giving each
file's size and SHA-256. Beside each package's notes it publishes the
package's release list from PyPI (dates and yanked states, a few KB where
PyPI's own document is megabytes). It also publishes the API surfaces deep mode
compares (what each version defines, read from its code), one LZMA file per
package holding the versions whose notes it reads, so a deep check needn't
download and read those versions itself.

A check reads the manifest (kept for six hours) and, for each dependency the
index has, downloads its file once, verifies it, and adds its entries to the
local cache with the time each was fetched. The check then finds them as if
it had fetched them itself: the same results, and the same freshness rules
(notes fetched before a release came out are fetched again). Only
release-notes entries are taken, and only those of the package's own
project and repository. A release list is used only while it is as fresh
as a check's own copy would be (a day), and only once PyPI's releases feed
shows it is current; releases it lacks are added from their own documents.

``PYUPCHECK_INDEX=off`` turns it off (as does --no-cache); set to an
https address, it reads another index, built with
``python -m depshift.shared_index build`` (a company's own, say).

The index's selection and arrangement are licensed CC BY 4.0, by Oriola
Abdullahi Adeola. The release notes it copies remain their authors', under
their projects' licences.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
import threading
import time
import zlib
from typing import TypeGuard

from depshift import cache
from depshift import http as _http

INDEX_URL = "https://github.com/Astronomox/pyupcheck-Astronomox/releases/download/index/"
SCHEMA = 1
MANIFEST = "manifest.json.gz"
MANIFEST_TTL = 6 * 3600
LICENCE = "CC-BY-4.0"
CREDIT = "Oriola Abdullahi Adeola"
NOTICE = ("Selection and arrangement: CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/), "
          "Oriola Abdullahi Adeola. The release notes copied remain their authors', "
          "under their projects' licences.")
SERIES_BACK = 6  # earlier feature series whose upgrades to the latest the index reads

_MAX_MANIFEST = 4 << 20   # bytes downloaded
_MAX_FILE = 16 << 20
_MAX_EXPANDED = 96 << 20  # bytes once decompressed
_MAX_SURFACE = 32 << 20   # one version's surface, as JSON
_SURFACES_BUDGET = 64 << 20  # one package's surfaces as written in its file (quoted), under _MAX_EXPANDED

# What a file may hold, and the type of each value: release-notes entries of
# the package's own repository (key "kind:owner/repo...") or project ("kind:name...").
_REPO_KEYS: dict[str, type] = {
    "gh-releases": list, "gh-feed": list, "gh-changelog4": str, "gh-changelog-at": str,
    "gh-files": list, "gh-files-big": bool, "docs-layout7": str, "gh-raw": str,
}
_PROJECT_KEYS: dict[str, type] = {"linked-changelog2": str, "pypi2": dict}  # pypi2 for one release only
_FILE = re.compile(r"[a-z0-9][a-z0-9-]*\.[0-9a-f]{16}\.json\.gz")
_SURFACE_FILE = re.compile(r"[a-z0-9][a-z0-9-]*\.[0-9a-f]{16}\.surfaces\.json\.xz")
_PROJECT_FILE = re.compile(r"[a-z0-9][a-z0-9-]*\.[0-9a-f]{16}\.project\.json\.gz")
_MAX_PROJECT = 4 << 20  # a release list, as JSON
_SHA256 = re.compile(r"[0-9a-f]{64}")

_lock = threading.Lock()
_off = False
_manifest: tuple[float, dict] | None = None  # (when read, the manifest; {} if there is none)
_taken: set[str] = set()  # files added, or tried, this run
_added = [0, 0]           # packages and entries added this run
_surface_files: dict[str, bytes | None] = {}  # surface files read this run (compressed)
_surface_locks: dict[str, threading.Lock] = {}
_surfaces_taken = [0]     # versions' surfaces taken this run
_projects_tried: set[str] = set()  # release-list files read, or tried, this run


def disable() -> None:
    global _off
    _off = True


def added() -> tuple[int, int]:
    """How many packages, and entries, this run took from the index."""
    return _added[0], _added[1]


def surfaces_added() -> int:
    """How many versions' API surfaces this run took from the index."""
    return _surfaces_taken[0]


def surface(package: str, version: str, fmt: str) -> dict | None:
    """The index's copy of ``package``'s API surface at ``version``, if it
    has one in format ``fmt`` (as apisurface.surface_doc makes it; the
    caller checks its shape). The package's file is downloaded at most once
    a run and verified against the manifest."""
    if _off or cache._disabled:
        return None
    base = _base()
    if base is None:
        return None
    section = _current_manifest(base).get("surfaces")
    if not (isinstance(section, dict) and section.get("format") == fmt
            and isinstance(section.get("packages"), dict)):
        return None
    item = section["packages"].get(_normalize(package))
    if not _valid_item(item, _SURFACE_FILE) or _lzma() is None:
        return None
    with _lock:
        lock = _surface_locks.setdefault(item[0], threading.Lock())
    with lock:  # a check asks for both ends of an upgrade at once: download it once
        if item[0] not in _surface_files:
            _surface_files[item[0]] = _download(base, item)
        data = _surface_files[item[0]]
    text = (_surfaces_in(data, fmt) or {}).get(version) if data else None
    if not isinstance(text, str) or len(text) > _MAX_SURFACE:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    with _lock:
        _surfaces_taken[0] += 1
    return doc


def project(package: str) -> tuple[float, dict] | None:
    """The index's copy of ``package``'s PyPI release list, slimmed as
    changelog.slim_project makes it, and when it was fetched: only while it
    is younger than a check's own copy may be (cache.DEFAULT_TTL). The
    caller brings it up to date (changelog.get_pypi_info)."""
    if _off or cache._disabled:
        return None
    base = _base()
    if base is None:
        return None
    projects = _current_manifest(base).get("projects")
    item = projects.get(_normalize(package)) if isinstance(projects, dict) else None
    if not _valid_item(item, _PROJECT_FILE):
        return None
    with _lock:
        if item[0] in _projects_tried:
            return None  # read once a run (the cache has it after that)
        _projects_tried.add(item[0])
    data = _download(base, item)
    if data is None:
        return None
    try:
        doc = json.loads(_expand(data, _MAX_PROJECT))
    except Exception:
        return None
    if not (isinstance(doc, dict) and doc.get("schema") == SCHEMA and doc.get("package") == _normalize(package)):
        return None
    fetched, info = doc.get("fetched"), doc.get("info")
    now = time.time()
    if not (isinstance(fetched, (int, float)) and not isinstance(fetched, bool)
            and now - cache.DEFAULT_TTL < fetched <= now + 3600):
        return None  # too old to use (or from a clock far ahead)
    if not _valid_release_list(info):
        return None
    return min(float(fetched), now), info


def _valid_release_list(info) -> TypeGuard[dict]:
    """{"info": {...}, "releases": {version: [] or [{"upload_time": str, "yanked": bool}]}}"""
    if not (isinstance(info, dict) and isinstance(info.get("info"), dict)
            and isinstance(info.get("releases"), dict) and isinstance(info["info"].get("version"), str)):
        return False
    for files in info["releases"].values():
        if not (isinstance(files, list) and len(files) <= 1 and all(
                isinstance(f, dict) and isinstance(f.get("upload_time"), str) and type(f.get("yanked")) is bool
                for f in files)):
            return False
    return True


def _download(base: str, item: list) -> bytes | None:
    """One index file, if it is the size and SHA-256 the manifest says."""
    try:
        resp = _http.http_get(base + item[0], max_bytes=_MAX_FILE, timeout=30)
    except Exception:
        return None
    data = resp.content
    if resp.status_code != 200 or len(data) != item[1] or hashlib.sha256(data).hexdigest() != item[2]:
        return None
    return data


def _lzma():
    """The lzma module; None where Python was built without it (pyenv
    without liblzma), and a check extracts surfaces instead of downloading
    files it can't read."""
    try:
        import lzma
    except ImportError:
        return None
    return lzma


def _surfaces_in(data: bytes, fmt: str) -> dict | None:
    """A surface file's versions, each surface's JSON text by version."""
    lzma = _lzma()
    if lzma is None:
        return None
    try:
        d = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
        raw = d.decompress(data, _MAX_EXPANDED)
        if not d.eof:
            return None  # cut short, or more than _MAX_EXPANDED
        doc = json.loads(raw)
    except Exception:  # not a surface file: extract them instead
        return None
    if not (isinstance(doc, dict) and doc.get("schema") == SCHEMA and doc.get("format") == fmt
            and isinstance(doc.get("surfaces"), dict)):
        return None
    return {v: t for v, t in doc["surfaces"].items() if isinstance(v, str) and isinstance(t, str)}


def seed(package: str, repo: tuple[str, str] | None) -> int:
    """Add the index's entries for ``package``, whose repository is ``repo``
    ("owner", "name"), to the cache. Returns how many were added."""
    if _off or cache._disabled:
        return 0
    base = _base()
    if base is None:
        return 0
    item = (_current_manifest(base).get("packages") or {}).get(_normalize(package))
    if not _valid_item(item):
        return 0
    with _lock:
        if item[0] in _taken:
            return 0
        _taken.add(item[0])
    scope = f"{repo[0]}/{repo[1]}" if repo else None
    n = _take(base, item, package, scope)
    if n:
        with _lock:
            _added[0] += 1
            _added[1] += n
    return n


def _base() -> str | None:
    setting = os.environ.get("PYUPCHECK_INDEX", "").strip()
    if setting.lower() in ("0", "off", "no", "false", "none"):
        return None
    if not setting:
        return INDEX_URL
    return setting if setting.endswith("/") else setting + "/"


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _current_manifest(base: str) -> dict:
    """The manifest, read once per run (and again after MANIFEST_TTL, for watch)."""
    global _manifest
    with _lock:
        if _manifest is None or time.monotonic() - _manifest[0] > MANIFEST_TTL:
            _manifest = (time.monotonic(), _read_manifest(base))
        return _manifest[1]


def _read_manifest(base: str) -> dict:
    key = f"index-manifest:{base}"
    doc = cache.cache_get(key, MANIFEST_TTL)
    if _valid_manifest(doc):
        return doc
    try:
        resp = _http.http_get(base + MANIFEST, max_bytes=_MAX_MANIFEST, timeout=15)
        if resp.status_code != 200:
            return {}
        doc = json.loads(_expand(resp.content))
    except Exception:
        return {}  # no index this run: everything is fetched as before
    if not _valid_manifest(doc):
        return {}
    cache.cache_set(key, doc)
    return doc


def _valid_manifest(doc) -> TypeGuard[dict]:
    return isinstance(doc, dict) and doc.get("schema") == SCHEMA and isinstance(doc.get("packages"), dict)


def _valid_item(item, name: re.Pattern = _FILE) -> TypeGuard[list]:
    """[file, size, sha256, built]: a file name that is safe in a URL."""
    return (isinstance(item, list) and len(item) >= 3
            and isinstance(item[0], str) and bool(name.fullmatch(item[0]))
            and type(item[1]) is int and 0 < item[1] <= _MAX_FILE
            and isinstance(item[2], str) and bool(_SHA256.fullmatch(item[2])))


def _take(base: str, item: list, package: str, scope: str | None) -> int:
    """Download one package's file, verify it, and add its entries to the
    cache; once per file (a marker in the cache says it was added)."""
    marker = f"index-file:{item[0]}"
    if cache.cache_get(marker, cache.IMMUTABLE_TTL):
        return 0
    data = _download(base, item)
    if data is None:
        return 0
    try:
        doc = json.loads(_expand(data))
    except Exception:
        return 0
    n = cache.merge(_entries(doc, package, scope))
    if n < 0:
        return 0  # the cache was busy: download it again next run
    cache.cache_set(marker, True)
    return n


def _expand(data: bytes, limit: int | None = None) -> bytes:
    """Decompress gzip, refusing more than ``limit`` bytes (_MAX_EXPANDED)."""
    d = zlib.decompressobj(wbits=47)  # gzip or zlib, detected
    out = d.decompress(data, _MAX_EXPANDED if limit is None else limit)
    if d.unconsumed_tail or not d.eof:
        raise ValueError("compressed data too large or cut short")
    return out


def _entries(doc, package: str, scope: str | None) -> list[tuple[str, float, object]]:
    """A file's entries that are this package's, with their fetch times
    (never in the future: that would keep an entry fresh for ever)."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("entries"), list):
        return []
    latest = time.time() + 3600  # clocks differ a little
    out = []
    for e in doc["entries"]:
        if not (isinstance(e, list) and len(e) == 3 and isinstance(e[0], str)):
            continue
        key, written, value = e
        if type(written) not in (int, float) or not 0 < written <= latest:
            continue
        if _allowed(key, value, package, scope):
            out.append((key, float(written), value))
    return out


def _allowed(key: str, value, package: str, scope: str | None) -> bool:
    kind, _, rest = key.partition(":")
    want = _REPO_KEYS.get(kind)
    if want is not None:
        if scope is None or not _shaped(kind, value, want):
            return False
        return rest == scope or (kind == "gh-raw" and rest.startswith(scope + "/"))
    want = _PROJECT_KEYS.get(kind)
    if want is None or not _shaped(kind, value, want):
        return False
    if kind == "pypi2":
        name, sep, version = rest.partition(":")
        return bool(sep and version) and name == package
    return rest == package


def _shaped(kind: str, value, want: type) -> bool:
    if type(value) is not want:
        return False
    if isinstance(value, list) and kind in ("gh-releases", "gh-feed"):
        return all(isinstance(r, dict) for r in value)
    if isinstance(value, list) and kind == "gh-files":
        return all(isinstance(p, str) for p in value)
    return True


# ── building the index (the scheduled job) ────────────────────────────────────

def ranges(info: dict) -> list[tuple[str, str]]:
    """The upgrades whose notes the index reads: to the latest release, from
    the last release of each of the SERIES_BACK feature series before its
    own, and from the first release of its own. Checks of upgrades from
    those series to the latest then find what they read in the index."""
    from packaging.version import InvalidVersion, Version
    finals: dict = {}
    for ver, files in (info.get("releases") or {}).items():
        try:
            v = Version(ver)
        except InvalidVersion:
            continue
        if files and not v.is_prerelease and not v.is_devrelease and not all(f.get("yanked") for f in files):
            finals[v] = ver
    if len(finals) < 2:
        return []
    order = sorted(finals)
    latest = order[-1]
    series: dict[tuple[int, int], list] = {}
    for v in order:
        series.setdefault((v.major, v.minor), []).append(v)
    names = sorted(series)
    starts = [series[s][-1] for s in names[:-1][-SERIES_BACK:]]
    if series[names[-1]][0] != latest:
        starts.append(series[names[-1]][0])
    return [(finals[s], finals[latest]) for s in starts]


def build(names, out: str, previous: str | None = INDEX_URL, minutes: float = 40, log=print,
          surface_minutes: float = 20) -> dict:
    """Read each package's release notes the way a check does and write the
    index to ``out``: files/ (one per package), the manifest, and keep.txt
    (the files to keep published: this build's and the previous one's, which
    checks that read the manifest before this build still ask for).

    It starts from the ``previous`` index's entries, so only what has aged
    (or a new release made stale) is fetched again; a package that can't be
    read in time keeps its previous file. Then, for up to
    ``surface_minutes``, it adds the API surfaces of the versions whose notes
    it read; those never change, so only new versions are extracted."""
    from depshift import __version__, changelog
    global _off
    _off = True  # the checks below read the network, not the index they make
    cache._ttl_scale = 0.5  # fetched again at half its life: checks get the other half
    changelog._NOTHING_THERE = (404, 400)  # a site's 403 to this machine may not be one to people
    deadline = time.monotonic() + minutes * 60
    old = _read_manifest(previous) if previous else {}
    old_items = old.get("packages") or {}
    old_projects = {n: i for n, i in (old.get("projects") or {}).items() if _valid_item(i, _PROJECT_FILE)} \
        if isinstance(old.get("projects"), dict) else {}
    files = os.path.join(out, "files")
    os.makedirs(files, exist_ok=True)
    manifest: dict = {"schema": SCHEMA, "built": round(time.time()), "pyupcheck": __version__,
                      "licence": LICENCE, "credit": CREDIT, "notice": NOTICE, "packages": {}, "projects": {}}
    wanted = {_normalize(n) for n in names if n.strip()}
    # the longest unbuilt first: a build that runs out of time leaves the freshest
    for name in sorted(wanted, key=lambda n: (_built(old_items.get(n)), n)):
        item = listed = None
        if time.monotonic() < deadline:
            try:
                fetched = time.time()
                info = changelog.get_pypi_info(name, fresh=True)
                listed = _write_project(name, files, info, fetched)
                item = _build_one(name, files, old_items.get(name), previous, changelog, info)
            except Exception as e:
                log(f"{name}: {type(e).__name__}: {e}")
        if item is None and _valid_item(old_items.get(name)):
            item = old_items[name]  # still published: keep it
        if item is not None:
            manifest["packages"][name] = item
        listed = listed or old_projects.get(name)  # checks judge its age themselves
        if listed is not None:
            manifest["projects"][name] = listed
    manifest["surfaces"] = _build_surfaces(wanted, files, old, previous, surface_minutes, log)
    with open(os.path.join(out, MANIFEST), "wb") as f:
        f.write(_pack(manifest))
    keep = {MANIFEST} | {i[0] for i in manifest["packages"].values()}
    keep |= {i[0] for i in old_items.values() if _valid_item(i)}
    keep |= {i[0] for i in manifest["projects"].values()} | {i[0] for i in old_projects.values()}
    keep |= {i[0] for i in manifest["surfaces"]["packages"].values()}
    keep |= {i[0] for i in _surface_items(old, any_format=True).values()}
    with open(os.path.join(out, "keep.txt"), "w", encoding="utf-8") as f:
        f.write("".join(f"{k}\n" for k in sorted(keep)))
    return manifest


def _built(item, name: re.Pattern = _FILE) -> int:
    return item[3] if _valid_item(item, name) and len(item) > 3 and type(item[3]) is int else 0


def _surface_items(manifest: dict, any_format: bool = False) -> dict:
    """A manifest's surface files, if they are in this pyupcheck's format
    (or in any, for the files to keep published)."""
    from depshift.apisurface import SURFACE_FORMAT
    section = manifest.get("surfaces")
    if not (isinstance(section, dict) and isinstance(section.get("packages"), dict)
            and (any_format or section.get("format") == SURFACE_FORMAT)):
        return {}
    return {n: i for n, i in section["packages"].items() if _valid_item(i, _SURFACE_FILE)}


def surface_versions(info: dict) -> list[str]:
    """The versions whose API surfaces the index carries, newest first: both
    ends of each upgrade whose notes it reads."""
    from packaging.version import Version
    versions = {v for pair in ranges(info) for v in pair}
    return sorted(versions, key=Version, reverse=True)


def _build_surfaces(wanted, files: str, old: dict, previous: str | None, minutes: float, log) -> dict:
    from depshift.apisurface import SURFACE_FORMAT
    deadline = time.monotonic() + minutes * 60
    old_items = _surface_items(old)
    out = {}
    for name in sorted(wanted, key=lambda n: (_built(old_items.get(n), _SURFACE_FILE), n)):
        item = None
        if time.monotonic() < deadline:
            try:
                item = _build_package_surfaces(name, files, old_items.get(name), previous, deadline)
            except Exception as e:
                log(f"{name} (API surfaces): {type(e).__name__}: {e}")
        if item is None:
            item = old_items.get(name)  # still published: keep it
        if item is not None:
            out[name] = item
    return {"format": SURFACE_FORMAT, "packages": out}


def _build_package_surfaces(name: str, files: str, old_item, previous: str | None, deadline: float) -> list | None:
    """One package's surface file: the previous file's surfaces of versions
    still wanted (a release's code never changes), and the others extracted."""
    from depshift import apisurface, changelog
    wanted = surface_versions(changelog.get_pypi_info(name))
    have: dict[str, str] = {}
    data = _download(previous, old_item) if previous and old_item else None
    if data is not None:
        have = {v: t for v, t in (_surfaces_in(data, apisurface.SURFACE_FORMAT) or {}).items() if v in wanted}
    for version in wanted:
        if version not in have and time.monotonic() < deadline:
            surf = apisurface.extract_surface(name, version)
            if surf is not None:
                have[version] = json.dumps(apisurface.surface_doc(surf), separators=(",", ":"), sort_keys=True)
    kept, size = {}, 0
    for version in wanted:  # newest first, as many as a check will read back
        text = have.get(version)
        if text is None or len(text) > _MAX_SURFACE:
            continue
        quoted = len(json.dumps(text))  # its size in the file
        if size + quoted <= _SURFACES_BUDGET:
            kept[version] = text
            size += quoted
    if not kept:
        return None
    data = _pack_xz({"schema": SCHEMA, "package": name, "format": apisurface.SURFACE_FORMAT, "surfaces": kept})
    digest = hashlib.sha256(data).hexdigest()
    if old_item and old_item[2] == digest:
        return old_item  # the same file, already published
    file = f"{name}.{digest[:16]}.surfaces.json.xz"
    with open(os.path.join(files, file), "wb") as f:
        f.write(data)
    return [file, len(data), digest, round(time.time())]


def _write_project(name: str, files: str, info: dict, fetched: float) -> list:
    """The package's release list, as fetched at ``fetched``, as a file."""
    data = _pack({"schema": SCHEMA, "package": name, "fetched": round(fetched, 3), "info": info})
    digest = hashlib.sha256(data).hexdigest()
    file = f"{name}.{digest[:16]}.project.json.gz"
    with open(os.path.join(files, file), "wb") as f:
        f.write(data)
    return [file, len(data), digest, round(time.time())]


def _build_one(name: str, files: str, old_item, previous: str | None, changelog, info: dict) -> list | None:
    repo = changelog.extract_github_repo(info)
    scope = f"{repo[0]}/{repo[1]}" if repo else None
    if previous and _valid_item(old_item):
        _take(previous, old_item, name, scope)
    keys: set[str] = set()
    cache.record(keys)
    try:
        for current, latest in ranges(info):
            changelog.collect_changes(name, current, latest, lookback=True)
    finally:
        cache.record(None)
    entries = [[k, round(w, 3), v] for k, w, v in cache.export(keys) if _allowed(k, v, name, scope)]
    if not entries:
        return None
    data = _pack({"schema": SCHEMA, "package": name, "entries": entries})
    digest = hashlib.sha256(data).hexdigest()
    file = f"{name}.{digest[:16]}.json.gz"
    with open(os.path.join(files, file), "wb") as f:
        f.write(data)
    return [file, len(data), digest, round(time.time())]


def _pack(doc: dict) -> bytes:
    """Compressed JSON; the same document gives the same bytes (and file name)."""
    return gzip.compress(json.dumps(doc, separators=(",", ":"), sort_keys=True).encode(), 9, mtime=0)


def _pack_xz(doc: dict) -> bytes:
    """LZMA, which finds what versions of a package's API have in common:
    sqlalchemy's 9 surfaces take 407 KB instead of 1.7 MB as gzip. Preset 6
    needs 9 MiB to read back, where 9 would need 65."""
    import lzma
    return lzma.compress(json.dumps(doc, separators=(",", ":"), sort_keys=True).encode(),
                         format=lzma.FORMAT_XZ, preset=6)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m depshift.shared_index",
                                 description="Build pyupcheck's shared release-notes index.")
    sub = ap.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="read the packages' release notes and write the index")
    b.add_argument("packages", help="a file naming one package per line (# starts a comment)")
    b.add_argument("out", help="the folder to write the index to")
    b.add_argument("--previous", default=INDEX_URL, help="the published index to start from ('' for none)")
    b.add_argument("--minutes", type=float, default=40,
                   help="stop reading after this long; packages not reached keep their last files")
    b.add_argument("--surface-minutes", type=float, default=20,
                   help="then extract API surfaces for this long; versions not reached are added next time")
    args = ap.parse_args(argv)
    with open(args.packages, encoding="utf-8") as f:
        names = [line.split("#", 1)[0].strip() for line in f]
    manifest = build([n for n in names if n], args.out, previous=args.previous or None, minutes=args.minutes,
                     surface_minutes=args.surface_minutes)
    print(f"{len(manifest['packages'])} packages, {len(manifest['surfaces']['packages'])} with API surfaces, "
          f"in {args.out}")
    return 0


if __name__ == "__main__":
    from depshift.shared_index import main as _main  # the module the rest of pyupcheck imports
    sys.exit(_main())
