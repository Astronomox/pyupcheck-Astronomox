"""Extract and diff the public API surface between two versions of a package.

This is the accuracy core of pyupcheck. Instead of guessing breaking changes
from changelog prose, we download both versions, extract their actual public
API (modules, classes, functions, and signatures), and compute a precise diff:
what was removed, what changed signature, what parameters disappeared.
"""

import ast
import io
import os
import re
import struct
import sys
import tarfile
import threading
import warnings
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

from depshift import deprecations
from depshift.cache import IMMUTABLE_TTL, cache_get, cache_set
from depshift.changelog import fetch_project_json, get_pypi_version_info
from depshift.http import http_get


@dataclass
class FuncSig:
    """A function or method signature."""
    name: str  # dotted path within the package, e.g. "Session.get"
    params: list[str]  # ordered parameter names
    has_varargs: bool = False
    has_kwargs: bool = False
    is_async: bool = False
    required: list[str] = field(default_factory=list)  # params with no default (excl. self/cls)
    kwonly: list[str] = field(default_factory=list)     # keyword-only params
    posonly: list[str] = field(default_factory=list)    # positional-only params
    returns: str | None = None  # simple class name of the annotated return type


@dataclass
class APISurface:
    """The extracted public API of one version of a package."""
    version: str
    modules: set[str] = field(default_factory=set)       # importable module paths
    classes: set[str] = field(default_factory=set)       # dotted class names
    functions: dict[str, FuncSig] = field(default_factory=dict)  # dotted name -> sig
    names: set[str] = field(default_factory=set)          # all top-level public names
    # module -> names it makes importable without defining them (from x import y, __all__)
    exports: dict[str, set[str]] = field(default_factory=dict)
    # dotted class -> base class simple names
    bases: dict[str, list[str]] = field(default_factory=dict)
    # public module-level / class-level constants, dotted
    attributes: set[str] = field(default_factory=set)
    # attributes a class's methods set on instances (``self.root_path = ...``):
    # only ever evidence that an attribute still exists, never a removal
    instance_attributes: set[str] = field(default_factory=set)
    # what the package's own code says is deprecated (depshift.deprecations):
    # dotted function, method or class -> the package's message ("" if none)
    deprecated: dict[str, str] = field(default_factory=dict)
    # dotted function -> {parameter: message}: passing it is deprecated
    deprecated_params: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class APIChange:
    """A precise difference between two API surfaces."""
    kind: str  # "removed_function", "removed_class", "removed_module",
               # "removed_param", "signature_changed"
    api: str   # dotted path
    detail: str
    param: str | None = None
    replacement: str | None = None  # where a moved/renamed API now lives
    position: int | None = None     # for became_keyword_only: positional index lost
    still_at: list[str] = field(default_factory=list)  # import paths that keep working
    member_of: str | None = None  # short class name when the API is a method/attribute
    # for a member: short names of the classes that inherited it from its
    # class in the old version and don't have it in the new one
    inherited_by: frozenset[str] = field(default_factory=frozenset, repr=False, compare=False)
    # for a module-level API: the old version's modules. It is reached as
    # ``<module>.<name>`` (where it is defined, or a module re-exporting it),
    # never through a class or an object. Empty: unknown
    old_modules: frozenset[str] = field(default_factory=frozenset, repr=False, compare=False)
    # a deprecated name a module ``__getattr__`` serves: importing it warns
    # (a deprecated function or class warns when it is used, not imported)
    on_import: bool = field(default=False, repr=False, compare=False)


MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024  # skip absurdly large distributions
# what an archive may make pyupcheck read, whatever its headers claim: a
# "zip bomb" must not exhaust memory
MAX_MEMBER_BYTES = 16 * 1024 * 1024      # one source file
MAX_TOTAL_BYTES = 768 * 1024 * 1024      # all source files of one distribution
MAX_MEMBERS = 200_000

_SDIST_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")
_SOURCE_SUFFIXES = (".py", ".pyi")
_EXT_SUFFIXES = (".so", ".pyd")
# directories inside an sdist that are never part of the importable package
_SDIST_SKIP_DIRS = {"test", "tests", "testing", "docs", "doc", "examples", "example",
                    "benchmarks", "benchmark", "scripts", "tools", "ci", ".github"}


def _wheel_score(filename: str) -> int:
    """Rank wheels: pure-python first, then CPython 3 / manylinux, then anything."""
    fn = filename.lower()
    if fn.endswith(("-py3-none-any.whl", "-py2.py3-none-any.whl", "-py3.py2-none-any.whl")):
        return 0
    if "-none-any.whl" in fn:
        return 1
    if "cp3" in fn and ("manylinux" in fn and "x86_64" in fn):
        return 2
    if "cp3" in fn:
        return 3
    return 4


def _find_sdist_or_wheel_url(package: str, version: str) -> tuple[str, str] | None:
    """Return (url, kind) for a downloadable wheel or sdist for this version.

    Wheels are preferred because their layout maps directly onto import paths.
    Any wheel works (including platform-specific ones) since only the
    Python sources and extension module names are read, never executed.
    """
    key = f"disturl3:{package}:{version}"
    cached = cache_get(key, IMMUTABLE_TTL)
    if cached is not None:
        return tuple(cached) if cached else None

    files: list[dict] = []
    lookup_failed = False
    try:
        files = get_pypi_version_info(package, version).get("urls", []) or []
    except Exception:
        files = []
        lookup_failed = True
    if not files:
        try:
            # the full project document lists every release's files (the
            # cached metadata keeps only dates and yanked states)
            files = fetch_project_json(package).get("releases", {}).get(version, []) or []
            lookup_failed = False
        except Exception:
            files = []
            lookup_failed = True

    # A yanked release is still the code that release contained; use it when
    # it is all there is (the user asked for this exact version).
    usable = [f for f in files if not f.get("yanked")] or files

    wheels = []
    sdist = None
    for f in usable:
        fn = f.get("filename", "")
        url = f.get("url", "")
        size = f.get("size") or 0
        if size and size > MAX_DOWNLOAD_BYTES:
            continue
        if fn.endswith(".whl"):
            wheels.append((_wheel_score(fn), url))
        elif fn.lower().endswith(_SDIST_SUFFIXES) and sdist is None:
            sdist = (url, "sdist")

    result = None
    if wheels:
        wheels.sort(key=lambda w: w[0])
        result = (wheels[0][1], "wheel")
    elif sdist:
        result = sdist
    # Cache a "not found" result as [] rather than None: cache_get() cannot
    # distinguish a cached None from a cache miss, so None here would defeat
    # negative caching and re-trigger a network fetch on every call.
    if result or not lookup_failed:  # never remember a network failure as "no files"
        cache_set(key, list(result) if result else [])
    return result


def _download(url: str) -> bytes | None:
    try:
        resp = http_get(url, max_bytes=MAX_DOWNLOAD_BYTES, timeout=120, follow_redirects=True)
        resp.raise_for_status()
        return resp.content
    except Exception:
        return None


def _wheel_rel_path(name: str) -> str | None:
    """Path of a wheel member relative to the install root, or None to skip."""
    parts = name.replace("\\", "/").split("/")
    if parts[0].endswith(".dist-info"):
        return None
    if parts[0].endswith(".data"):
        # only purelib/platlib end up importable
        if len(parts) > 2 and parts[1] in ("purelib", "platlib"):
            return "/".join(parts[2:])
        return None
    return "/".join(parts)


def _sdist_rel_path(name: str) -> str | None:
    """Path of an sdist member relative to its import root, or None to skip."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if len(parts) < 2:
        return None
    parts = parts[1:]  # drop the "name-version/" top directory
    if parts[0] in ("src", "lib", "python") and len(parts) > 1:
        parts = parts[1:]
    if len(parts) == 1 and parts[0] in ("setup.py", "conftest.py", "noxfile.py",
                                        "tasks.py", "fabfile.py", "versioneer.py"):
        return None
    if any(p in _SDIST_SKIP_DIRS for p in parts[:-1]):
        return None
    return "/".join(parts)


def _module_path(rel: str) -> str | None:
    """Convert 'pkg/sub/mod.py' (or .pyi/.so/.pyd) to 'pkg.sub.mod'."""
    parts = rel.split("/")
    last = parts[-1]
    if last.endswith(_SOURCE_SUFFIXES):
        stem = last.rsplit(".", 1)[0]
    elif last.endswith(_EXT_SUFFIXES):
        stem = last.split(".", 1)[0]  # foo.cpython-311-x86_64-linux-gnu.so -> foo
    else:
        return None
    parts = parts[:-1] if stem == "__init__" else [*parts[:-1], stem]
    if parts and parts[0].endswith("-stubs") and parts[0][:-len("-stubs")].isidentifier():
        # a stub-only package (PEP 561): requests-stubs/api.pyi is requests.api
        parts = [parts[0][:-len("-stubs")], *parts[1:]]
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def _collect(members: list[tuple[str, bytes]]) -> tuple[dict[str, list[str]], set[str]]:
    """Return ({module_path: [sources]}, {compiled extension module paths})."""
    sources: dict[str, list[str]] = {}
    extensions: set[str] = set()
    for rel, raw in members:
        mod = _module_path(rel)
        if not mod:
            continue
        if rel.endswith(_EXT_SUFFIXES):
            extensions.add(mod)
            continue
        sources.setdefault(mod, []).append(raw.decode("utf-8", errors="ignore"))
    return sources, extensions


def _wanted(rel: str | None) -> TypeGuard[str]:
    return rel is not None and rel.endswith(_SOURCE_SUFFIXES + _EXT_SUFFIXES)


class _Budget:
    """Bytes and files an archive may still make us read."""

    def __init__(self):
        self.bytes, self.files = MAX_TOTAL_BYTES, MAX_MEMBERS

    def take(self, size: int) -> bool:
        if size > MAX_MEMBER_BYTES or size > self.bytes or self.files <= 0:
            return False
        self.bytes -= size
        self.files -= 1
        return True


def _zip_members(data: bytes, rel_path) -> list[tuple[str, bytes]]:
    out = []
    budget = _Budget()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist()[:MAX_MEMBERS]:
            rel = rel_path(info.filename)
            if not _wanted(rel) or info.is_dir():
                continue
            if rel.endswith(_EXT_SUFFIXES):
                out.append((rel, b""))  # only its name matters
                continue
            if not budget.take(info.file_size):
                continue
            try:
                # reads at most file_size bytes, and checks the CRC
                with zf.open(info) as f:
                    raw = f.read(MAX_MEMBER_BYTES + 1)
                if len(raw) <= MAX_MEMBER_BYTES:
                    out.append((rel, raw))
            except Exception:
                continue
    return out


def _read_wheel(data: bytes) -> list[tuple[str, bytes]]:
    try:
        return _zip_members(data, _wheel_rel_path)
    except Exception:
        return []


# ── an installed copy instead of a download ───────────────────────────────────
# The project's own environment usually has the version it runs installed:
# one end of every upgrade. Its files are the wheel's files, so instead of
# downloading the wheel, its table of contents (the end of the zip, a few KB
# by ranged request) is read, and each source file is taken from the
# installed copy if its size and CRC-32 are the wheel's. If any isn't
# (edited, built differently, missing), the wheel is downloaded as before:
# the surface is always the wheel's own.

_TAIL = 64 * 1024        # bytes read from the end of a wheel: its table of contents, usually all of it
_MAX_TOC = 16 << 20      # a table of contents larger than this: download the wheel
_ENVIRONMENTS = (".venv", "venv", "env", ".env")
_sites_lock = threading.Lock()
_projects: list[str] = []          # project folders whose environments are read
_site_dirs: list[Path] | None = None
_this_python = True                # also read the running Python's own site-packages


def look_in(directory: str) -> None:
    """Also take installed copies from the virtual environments of the
    project in ``directory`` (.venv, venv, env)."""
    global _site_dirs
    with _sites_lock:
        if directory not in _projects:
            _projects.append(directory)
            _site_dirs = None


def _sites() -> list[Path]:
    """The site-packages folders to look in: the project's environments,
    the active one ($VIRTUAL_ENV, $CONDA_PREFIX), and this Python's own."""
    global _site_dirs
    with _sites_lock:
        if _site_dirs is None:
            roots = [Path(d) / name for d in _projects for name in _ENVIRONMENTS]
            roots += [Path(os.environ[v]) for v in ("VIRTUAL_ENV", "CONDA_PREFIX") if os.environ.get(v)]
            found: list[Path] = []
            for root in roots:
                if (root / "pyvenv.cfg").is_file() or (root / "conda-meta").is_dir():
                    found += [root / "Lib" / "site-packages", *sorted(root.glob("lib/python3*/site-packages"))]
            if _this_python:
                found += [Path(p) for p in sys.path if p.endswith(("site-packages", "dist-packages"))]
            out: list[Path] = []
            for path in found:
                try:
                    real = path.resolve()
                except OSError:
                    continue
                if real not in out and real.is_dir():
                    out.append(real)
            _site_dirs = out
        return list(_site_dirs)


def _installed(package: str, version: str) -> Path | None:
    """The site-packages folder that has ``package`` installed at exactly
    ``version``, if one does."""
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version
    try:
        want, wanted = canonicalize_name(package), Version(version)
    except InvalidVersion:
        return None
    for site in _sites():
        try:
            infos = [p.name for p in site.iterdir() if p.name.endswith(".dist-info")]
        except OSError:
            continue
        for info in infos:
            name, sep, ver = info[:-len(".dist-info")].rpartition("-")
            try:
                if sep and canonicalize_name(name) == want and Version(ver) == wanted:
                    return site
            except InvalidVersion:
                continue
    return None


def _content_range_total(value: str | None) -> int | None:
    m = re.fullmatch(r"bytes \d+-\d+/(\d+)", (value or "").strip())
    return int(m.group(1)) if m else None


def _wheel_contents(url: str) -> list[tuple[str, int, int]] | bytes | None:
    """The wheel's members as (name, size, CRC-32), in the order of its
    table of contents, read from the end of the file; the whole wheel
    when the server sends all of it; None when it can't be read that way
    (split or ZIP64 archives, a server without ranges)."""
    try:
        resp = http_get(url, max_bytes=MAX_DOWNLOAD_BYTES, timeout=60, follow_redirects=True,
                        headers={"Range": f"bytes=-{_TAIL}"})
        if resp.status_code == 200:
            return resp.content  # it sent the whole file
        total = _content_range_total(resp.headers.get("content-range"))
        tail = resp.content
        if resp.status_code != 206 or total is None or len(tail) > total:
            return None
        end = tail.rfind(b"PK\x05\x06")
        if end < 0 or len(tail) - end < 22:
            return None
        _sig, disk, cd_disk, n_disk, count, cd_size, cd_offset, comment = struct.unpack_from("<4s4H2LH", tail, end)
        tail_start = total - len(tail)
        if (disk or cd_disk or n_disk != count or count == 0xFFFF or 0xFFFFFFFF in (cd_size, cd_offset)
                or end + 22 + comment != len(tail) or cd_offset + cd_size != tail_start + end or cd_size > _MAX_TOC):
            return None  # not one plain archive, or not where its end record says
        if cd_offset >= tail_start:
            toc = tail[cd_offset - tail_start:end]
        else:
            resp = http_get(url, max_bytes=cd_size, timeout=60, follow_redirects=True,
                            headers={"Range": f"bytes={cd_offset}-{cd_offset + cd_size - 1}"})
            toc = resp.content
            if resp.status_code != 206 or len(toc) != cd_size:
                return None
    except Exception:
        return None
    return _table_of_contents(toc, count)


def _table_of_contents(toc: bytes, count: int) -> list[tuple[str, int, int]] | None:
    """A zip's central directory as zipfile reads it: (name, size, CRC-32)."""
    out = []
    pos = 0
    for _ in range(count):
        if toc[pos:pos + 4] != b"PK\x01\x02" or pos + 46 > len(toc):
            return None
        fields = struct.unpack_from("<4s6H3L5HLL", toc, pos)
        flags, crc, csize, size, n_name, n_extra, n_comment, offset = (
            fields[3], fields[7], fields[8], fields[9], fields[10], fields[11], fields[12], fields[16])
        if 0xFFFFFFFF in (csize, size, offset):
            return None  # ZIP64: download the wheel
        raw = toc[pos + 46:pos + 46 + n_name]
        name = raw.decode("utf-8" if flags & 0x800 else "cp437", errors="replace")
        name = name.split("\x00", 1)[0]
        if os.sep != "/":
            name = name.replace(os.sep, "/")
        out.append((name, size, crc))
        pos += 46 + n_name + n_extra + n_comment
    return out


def _installed_members(site: Path, contents: list[tuple[str, int, int]]) -> list[tuple[str, bytes]] | None:
    """What _zip_members reads from the wheel, each source file read from
    the copy installed in ``site``; None if any differs from the wheel's."""
    out = []
    budget = _Budget()
    for name, size, crc in contents[:MAX_MEMBERS]:
        rel = _wheel_rel_path(name)
        if not _wanted(rel) or name.endswith("/"):
            continue
        if rel.endswith(_EXT_SUFFIXES):
            out.append((rel, b""))  # only its name matters, and the wheel's names it
            continue
        if not budget.take(size):
            continue
        try:
            path = (site / rel).resolve()
            if not path.is_relative_to(site):
                return None
            with open(path, "rb") as f:
                raw = f.read(MAX_MEMBER_BYTES + 1)
        except (OSError, ValueError):
            return None
        if len(raw) != size or zlib.crc32(raw) != crc:
            return None
        out.append((rel, raw))
    return out


def _from_installed(package: str, version: str, url: str) -> list[tuple[str, bytes]] | None:
    """The wheel's members, from an installed copy of this exact version
    when there is one and it is the wheel's (None otherwise)."""
    site = _installed(package, version)
    if site is None:
        return None
    contents = _wheel_contents(url)
    if contents is None:
        return None
    if isinstance(contents, bytes):
        return _read_wheel(contents)
    return _installed_members(site, contents)


def _read_sdist(data: bytes) -> list[tuple[str, bytes]]:
    out = []
    budget = _Budget()
    try:
        # members are read into memory one by one: nothing is ever extracted
        # to disk, so paths like ../../x or symlinks can't escape anywhere
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            for seen, member in enumerate(tf):
                if seen >= MAX_MEMBERS:
                    break
                if not member.isfile():
                    continue
                rel = _sdist_rel_path(member.name)
                if not _wanted(rel):
                    continue
                if rel.endswith(_EXT_SUFFIXES):
                    out.append((rel, b""))
                    continue
                if not budget.take(member.size):
                    continue
                try:
                    f = tf.extractfile(member)
                    if f:
                        out.append((rel, f.read(MAX_MEMBER_BYTES)))
                except Exception:
                    continue
        if out:
            return out
    except Exception:
        pass
    try:
        return _zip_members(data, _sdist_rel_path)
    except Exception:
        return out


class _SurfaceVisitor(ast.NodeVisitor):
    """Extract public classes, functions with signatures, re-exports and
    constants from a module AST."""

    def __init__(self, module_path: str):
        self.module = module_path
        self.classes: set[str] = set()
        self.functions: dict[str, FuncSig] = {}
        self.names: set[str] = set()
        self.exports: set[str] = set()
        self.bases: dict[str, list[str]] = {}
        self.attributes: set[str] = set()
        self.instance_attributes: set[str] = set()
        self._class_stack: list[str] = []
        self._depth = 0  # >0 would mean inside a function body (never visited)
        self._literals: dict[str, set[str]] = {}  # module-level NAME = [..]/{..} string literals
        self._deferred: set[str] = set()          # names __getattr__ checks `in` (resolved later)
        self.star_imports: list[tuple[int, str]] = []  # (relative level, module) of `from x import *`
        self.all_names: set[str] | None = None      # __all__, when the module defines one
        # names imported under another name: Flask 3's
        # `from .sansio.blueprints import Blueprint as SansioBlueprint`
        self._aliases: dict[str, str] = {}
        # deprecations the code declares: (dotted, parameter or None, the
        # warning category still to check or None, message)
        self.deprecations: list[tuple[str, str | None, str | None, str]] = []
        self._getattr_deprecated: dict[str, tuple[str | None, str]] = {}
        self._deferred_deprecated: dict[str, tuple[list[ast.stmt], str]] = {}

    def finalize(self):
        """Resolve names a module ``__getattr__`` serves from module-level literals."""
        for ref in self._deferred:
            self.exports.update(n for n in self._literals.get(ref, ()) if self._public(n))
        for ref, branch in self._deferred_deprecated.items():
            for n in self._literals.get(ref, ()):
                warned = deprecations.of_branch(branch, n)
                if warned is not None:
                    self._getattr_deprecated.setdefault(n, warned)
        for name, (category, message) in self._getattr_deprecated.items():
            if name in self.exports:  # served, not a tombstone that raises
                self.deprecations.append((name, None, category, message))

    def _getattr_names(self, node):
        """Names a PEP 562 module ``__getattr__(name)`` answers for.

        Packages use it to keep deprecated names importable (pandas'
        Int64Index, Pillow's ANTIALIAS, flask's Markup); those names are API
        until they disappear from it.
        """
        if not node.args.args:
            return
        names, refs = deprecations.of_getattr(node)
        self._getattr_deprecated.update(names)
        self._deferred_deprecated.update(refs)
        param = node.args.args[0].arg
        local: dict[str, set[str]] = {}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 \
                    and isinstance(sub.targets[0], ast.Name):
                lit = _string_literals(sub.value)
                if lit:
                    local[sub.targets[0].id] = lit
        # `if name == "load_boston": raise ImportError(...)` is a tombstone:
        # the name is gone and the module only explains where it went
        tombstones: set[int] = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.If):
                body = [n for stmt in sub.body for n in ast.walk(stmt)]
                raises = any(isinstance(n, ast.Raise) for n in body)
                returns = any(isinstance(n, (ast.Return, ast.Yield)) for n in body)
                # numpy's `if attr in __future_scalars__: warnings.warn(...)`
                # only warns, and the function then ends by raising: np.object
                # is gone, not served. A branch that assigns could hand the
                # name on to a later return, so only warn-only branches count
                warns_only = isinstance(node.body[-1], ast.Raise) and all(
                    isinstance(s, (ast.Expr, ast.Pass, ast.Import, ast.ImportFrom)) for s in sub.body)
                if not returns and (raises or warns_only):
                    tombstones.update(id(n) for n in ast.walk(sub.test) if isinstance(n, ast.Compare))
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Compare) or not isinstance(sub.left, ast.Name) \
                    or sub.left.id != param or id(sub) in tombstones:
                continue
            for op, comp in zip(sub.ops, sub.comparators, strict=True):
                if isinstance(op, (ast.Eq, ast.In)):
                    lit = _string_literals(comp)
                    if lit:
                        self.exports.update(n for n in lit if self._public(n))
                    elif isinstance(comp, ast.Name):
                        if comp.id in local:
                            self.exports.update(n for n in local[comp.id] if self._public(n))
                        else:
                            self._deferred.add(comp.id)

    def _public(self, name: str) -> bool:
        return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))

    def visit_ClassDef(self, node: ast.ClassDef):
        if self._depth:
            return
        dotted = ".".join([*self._class_stack, node.name])
        # a private class too: what it defines is inherited by public ones
        # (scikit-learn's PCA.transform is _BasePCA's). The diff never
        # reports a private API itself
        self.classes.add(dotted)
        if self._public(node.name):
            self.names.add(node.name)
        # a base imported under an alias is looked up by its real name, or
        # everything it defines would look removed from the subclass
        self.bases[dotted] = [self._aliases.get(name, name) for name in map(_base_name, node.bases) if name]
        message = deprecations.of_class(node)
        if message is not None:
            self.deprecations.append((dotted, None, None, message))
        self._class_stack.append(node.name)
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._add_func(item)
            elif isinstance(item, ast.ClassDef):
                self.visit_ClassDef(item)
            elif isinstance(item, (ast.Assign, ast.AnnAssign)):
                self._add_assign(item)
        self._class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        if not self._class_stack and not self._depth:
            self._add_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        if not self._class_stack and not self._depth:
            self._add_func(node)

    def visit_Import(self, node: ast.Import):
        if self._class_stack or self._depth:
            return
        for a in node.names:
            if a.asname and self._public(a.asname):
                self.exports.add(a.asname)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if self._class_stack or self._depth:
            return
        for a in node.names:
            if a.name == "*":
                self.star_imports.append((node.level or 0, node.module or ""))
                continue
            local = a.asname or a.name
            if a.asname and a.asname != a.name:
                self._aliases[a.asname] = a.name.rsplit(".", 1)[-1]
            if self._public(local):
                self.exports.add(local)

    def visit_Assign(self, node):
        if not self._class_stack and not self._depth:
            self._add_assign(node)

    def visit_AnnAssign(self, node):
        if not self._class_stack and not self._depth:
            self._add_assign(node)

    def _add_assign(self, node):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for t in targets:
            for n in (t.elts if isinstance(t, ast.Tuple) else [t]):
                if not isinstance(n, ast.Name):
                    continue
                if n.id == "__all__" and not self._class_stack:
                    val = getattr(node, "value", None)
                    if isinstance(val, (ast.List, ast.Tuple)):
                        self.all_names = set(self.all_names or ())
                        for el in val.elts:
                            if isinstance(el, ast.Constant) and isinstance(el.value, str):
                                self.exports.add(el.value)
                                self.all_names.add(el.value)
                    continue
                if not self._class_stack:
                    lit = _string_literals(getattr(node, "value", None))
                    if lit:
                        self._literals[n.id] = lit
                if n.id.startswith("_"):
                    continue
                self.attributes.add(".".join([*self._class_stack, n.id]))

    def _add_func(self, node):
        if node.name == "__getattr__" and not self._class_stack:
            self._getattr_names(node)
            return
        if self._class_stack:
            # self.NAME = ... anywhere in a method: an instance attribute
            cls = ".".join(self._class_stack)
            for sub in ast.walk(node):
                targets = sub.targets if isinstance(sub, ast.Assign) else \
                    [sub.target] if isinstance(sub, (ast.AnnAssign, ast.AugAssign)) else []
                for t in targets:
                    if (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self"
                            and not t.attr.startswith("_")):
                        self.instance_attributes.add(f"{cls}.{t.attr}")
        if not self._public(node.name):
            return
        dotted = ".".join([*self._class_stack, node.name])
        args = node.args
        positional = list(args.posonlyargs) + list(args.args)
        params = [a.arg for a in positional] + [a.arg for a in args.kwonlyargs]
        n_no_default = len(positional) - len(args.defaults)
        required = [a.arg for a in positional[:n_no_default]]
        required += [a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None]
        is_method = bool(self._class_stack) and not any(
            _base_name(d) == "staticmethod" for d in node.decorator_list)
        if is_method and positional and positional[0].arg in ("self", "cls", "mcs", "metacls"):
            required = [r for r in required if r != positional[0].arg]
        sig = FuncSig(
            name=dotted,
            params=params,
            has_varargs=args.vararg is not None,
            has_kwargs=args.kwarg is not None,
            is_async=isinstance(node, ast.AsyncFunctionDef),
            required=required,
            kwonly=[a.arg for a in args.kwonlyargs],
            posonly=[a.arg for a in args.posonlyargs],
            returns=_return_name(node.returns),
        )
        if any(_base_name(d) == "overload" for d in node.decorator_list):
            sig.required = []  # overload variants don't define what's required
        self.functions[dotted] = sig
        for param, category, message in deprecations.of_function(node, params):
            self.deprecations.append((dotted, param, category, message))
        self.names.add(node.name)
        # bodies are not visited: nested defs are implementation details


def _return_name(ann) -> str | None:
    """Class name a return annotation names: ``-> Engine``, ``-> "Engine"``,
    ``-> Optional[Engine]``, ``-> Engine | None``. None for builtins/unknown."""
    if ann is None:
        return None
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
    if isinstance(ann, ast.Subscript) and _base_name(ann.value) == "Optional":
        return _return_name(ann.slice)
    if isinstance(ann, ast.BinOp):
        return _return_name(ann.left) or _return_name(ann.right)
    if isinstance(ann, (ast.Name, ast.Attribute)):
        name = _base_name(ann)
        if name and name[:1].isupper() and name not in ("None", "Any", "Self"):
            return name
    return None


def _string_literals(node) -> set[str]:
    """String elements of a list/tuple/set literal, or keys of a dict literal."""
    out: set[str] = set()
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.add(node.value)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out.update(e.value for e in node.elts
                   if isinstance(e, ast.Constant) and isinstance(e.value, str))
    elif isinstance(node, ast.Dict):
        out.update(k.value for k in node.keys
                   if isinstance(k, ast.Constant) and isinstance(k.value, str))
    return {n for n in out if n.isidentifier()}


def _base_name(node) -> str | None:
    """Simple name of a base class / decorator expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _base_name(node.func)
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return None


def build_surface(version: str, sources: dict[str, list[str]],
                  extensions: set[str] | None = None) -> APISurface:
    """Build an API surface from module sources ({dotted module: [source, ...]})."""
    extensions = extensions or set()
    stars: dict[str, list[tuple[int, str]]] = {}
    all_of: dict[str, set[str]] = {}
    declared: list[tuple[str, str, str | None, str | None, str]] = []
    surface = APISurface(version=version)
    surface.modules.update(extensions)
    for module_path, srcs in sources.items():
        surface.modules.add(module_path)
        if any(seg in ("tests", "test") for seg in module_path.split(".")):
            continue  # a bundled test suite is never public API: don't parse it (pandas has ~1000 files)
        for src in srcs:  # a module may have both a .py and a .pyi stub
            try:
                with warnings.catch_warnings():
                    # old packages' invalid escapes ("\\420") are their business, not ours
                    warnings.simplefilter("ignore", SyntaxWarning)
                    tree = ast.parse(src)
                visitor = _SurfaceVisitor(module_path)
                visitor.visit(tree)
                visitor.finalize()
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                # Python 2-only sources, or a module nested too deeply to parse
                # (MemoryError is the parser's "too complex"): skip that module
                continue
            declared.extend((module_path, *d) for d in visitor.deprecations)
            if visitor.star_imports:
                stars.setdefault(module_path, []).extend(visitor.star_imports)
            if visitor.all_names is not None:
                all_of[module_path] = visitor.all_names
            if visitor.exports:
                surface.exports.setdefault(module_path, set()).update(visitor.exports)
            for cls, bases in visitor.bases.items():
                surface.bases[f"{module_path}.{cls}"] = bases
            for attr in visitor.attributes:
                surface.attributes.add(f"{module_path}.{attr}")
            for attr in visitor.instance_attributes:
                surface.instance_attributes.add(f"{module_path}.{attr}")
            for cls in visitor.classes:
                surface.classes.add(f"{module_path}.{cls}")
            for fname, sig in visitor.functions.items():
                full = f"{module_path}.{fname}"
                sig.name = full
                existing = surface.functions.get(full)
                if existing is not None:
                    # merge overloads / stub+impl: union of params, most permissive flags
                    for p in sig.params:
                        if p not in existing.params:
                            existing.params.append(p)
                    existing.has_varargs = existing.has_varargs or sig.has_varargs
                    existing.has_kwargs = existing.has_kwargs or sig.has_kwargs
                    # stub + impl / overloads: only what every variant requires
                    existing.required = [r for r in existing.required if r in sig.required]
                    existing.kwonly = [k for k in existing.kwonly if k in sig.kwonly]
                else:
                    surface.functions[full] = sig
            surface.names.update(visitor.names)

    _resolve_star_imports(surface, stars, all_of)
    _add_deprecations(surface, declared)
    return surface


def _add_deprecations(surface: APISurface, declared) -> None:
    """Keep what the code declares deprecated, a warning only if its
    category is a deprecation category: Python's, one of the package's own
    classes derived from one (Django's RemovedInDjango60Warning, Pydantic's
    PydanticDeprecatedSince20), or one named as such from another package."""
    categories = set(deprecations.DEPRECATION_CATEGORIES)
    for _ in range(10):
        more = {cls.rsplit(".", 1)[-1] for cls, bases in surface.bases.items()
                if categories.intersection(bases)} - categories
        if not more:
            break
        categories |= more
    for module, dotted, param, category, message in declared:
        if category is not None and category not in categories and not deprecations.is_category_name(category):
            continue
        full = f"{module}.{dotted}"
        if param is None:
            surface.deprecated.setdefault(full, message)
        else:
            surface.deprecated_params.setdefault(full, {}).setdefault(param, message)


def _resolve_star_imports(surface: APISurface, stars: dict[str, list[tuple[int, str]]],
                          all_of: dict[str, set[str]]):
    """``from ._quadrature import *`` in scipy/integrate/__init__.py makes
    every public name of _quadrature importable from scipy.integrate."""
    if not stars:
        return
    by_module: dict[str, set[str]] = {}
    for coll in (surface.functions, surface.classes, surface.attributes):
        for dotted in coll:
            mod, _, name = dotted.rpartition(".")
            by_module.setdefault(mod, set()).add(name)

    def public_names(mod: str) -> set[str]:
        if mod in all_of:
            return set(all_of[mod])
        names = by_module.get(mod, set()) | surface.exports.get(mod, set())
        return {n for n in names if not n.startswith("_")}

    def resolve(mod: str, level: int, target: str) -> str | None:
        if level == 0:
            return target if target in surface.modules else None
        # a package's __init__ is stored under the package name, so try the
        # module itself as the package first, then its parent
        for base in (mod, mod.rsplit(".", 1)[0] if "." in mod else ""):
            parts = base.split(".") if base else []
            if level > 1:
                parts = parts[:len(parts) - (level - 1)]
            cand = ".".join(parts + ([target] if target else []))
            if cand in surface.modules:
                return cand
        return None

    for _ in range(5):  # chains: a imports * from b which imports * from c
        changed = False
        for mod, imports in stars.items():
            have = surface.exports.setdefault(mod, set())
            for level, target in imports:
                src = resolve(mod, level, target)
                if not src or src == mod:
                    continue
                new_names = public_names(src) - have
                if new_names:
                    have.update(new_names)
                    changed = True
        if not changed:
            break


SURFACE_FORMAT = "surface12"  # the cache's (and the shared index's) format; a new one re-extracts


def extract_surface(package: str, version: str, _follow: bool = True) -> APISurface | None:
    """Download a version and extract its public API surface (cached). The
    shared index's copy, if it has one, saves the download, as does a copy
    of that version installed in the project's environment (see look_in)."""
    key = f"{SURFACE_FORMAT}:{package}:{version}"
    cached = cache_get(key, IMMUTABLE_TTL)
    if cached is not None:
        return surface_from_doc(cached, version)
    from depshift import shared_index
    doc = shared_index.surface(package, version, SURFACE_FORMAT)
    if doc is not None and valid_surface_doc(doc):
        cache_set(key, doc)
        return surface_from_doc(doc, version)

    dist = _find_sdist_or_wheel_url(package, version)
    if not dist:
        return None
    url, kind = dist
    members = _from_installed(package, version, url) if kind == "wheel" else None
    if members is None:
        data = _download(url)
        if not data:
            return None
        members = _read_wheel(data) if kind == "wheel" else _read_sdist(data)
    sources, extensions = _collect(members)
    if not sources and not extensions:
        # a meta-package (fastmcp -> fastmcp-slim==4.2.5): its API is that of
        # the packages it pins to an exact version
        surface = _surface_of_pinned_deps(package, version) if _follow else None
        if surface is None:
            return None
    else:
        surface = build_surface(version, sources, extensions)

    cache_set(key, surface_doc(surface))
    return surface


def surface_doc(surface: APISurface) -> dict:
    """A surface as the cache and the shared index keep it: JSON, sorted."""
    return {
        "modules": sorted(surface.modules),
        "classes": sorted(surface.classes),
        "names": sorted(surface.names),
        "functions": {
            k: {"name": v.name, "params": v.params, "has_varargs": v.has_varargs,
                "has_kwargs": v.has_kwargs, "is_async": v.is_async,
                "required": v.required, "kwonly": v.kwonly, "posonly": v.posonly,
                "returns": v.returns}
            for k, v in sorted(surface.functions.items())
        },
        "exports": {k: sorted(v) for k, v in sorted(surface.exports.items())},
        "bases": dict(sorted(surface.bases.items())),
        "attributes": sorted(surface.attributes),
        "instance_attributes": sorted(surface.instance_attributes),
        "deprecated": dict(sorted(surface.deprecated.items())),
        "deprecated_params": {k: dict(sorted(v.items())) for k, v in sorted(surface.deprecated_params.items())},
    }


def surface_from_doc(doc: dict, version: str) -> APISurface:
    surf = APISurface(version=version)
    surf.modules = set(doc["modules"])
    surf.classes = set(doc["classes"])
    surf.names = set(doc["names"])
    surf.functions = {k: FuncSig(**v) for k, v in doc["functions"].items()}
    surf.exports = {k: set(v) for k, v in doc.get("exports", {}).items()}
    surf.bases = doc.get("bases", {})
    surf.attributes = set(doc.get("attributes", []))
    surf.instance_attributes = set(doc.get("instance_attributes", []))
    surf.deprecated = dict(doc.get("deprecated", {}))
    surf.deprecated_params = {k: dict(v) for k, v in doc.get("deprecated_params", {}).items()}
    return surf


_SIG_KEYS: dict[str, type | tuple[type, ...]] = {
    "name": str, "params": list, "has_varargs": bool, "has_kwargs": bool, "is_async": bool,
    "required": list, "kwonly": list, "posonly": list, "returns": (str, type(None))}


def valid_surface_doc(doc) -> bool:
    """Is ``doc`` a surface in exactly the shape surface_doc makes? For
    surfaces from the shared index: what doesn't fit is extracted from the
    package instead."""
    def strs(v) -> bool:
        return type(v) is list and all(type(x) is str for x in v)

    def str_map(v, ok) -> bool:
        return type(v) is dict and all(type(k) is str and ok(x) for k, x in v.items())

    def sig(v) -> bool:
        return (type(v) is dict and v.keys() == _SIG_KEYS.keys()
                and all(isinstance(v[k], t) and (t is not list or strs(v[k])) for k, t in _SIG_KEYS.items()))

    return (type(doc) is dict
            and all(strs(doc.get(k)) for k in ("modules", "classes", "names", "attributes", "instance_attributes"))
            and str_map(doc.get("functions"), sig)
            and str_map(doc.get("exports"), strs)
            and str_map(doc.get("bases"), strs)
            and str_map(doc.get("deprecated"), lambda x: type(x) is str)
            and str_map(doc.get("deprecated_params"), lambda x: str_map(x, lambda m: type(m) is str)))


def _pinned_deps(package: str, version: str) -> list[tuple[str, str]]:
    """(name, version) of each unconditional dependency pinned with ==."""
    from packaging.requirements import InvalidRequirement, Requirement
    try:
        reqs = get_pypi_version_info(package, version).get("info", {}).get("requires_dist") or []
    except Exception:
        return []
    out = []
    for raw in reqs:
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            continue
        if req.marker is not None:
            continue  # an extra or a platform condition: not the package itself
        pins = [s.version for s in req.specifier if s.operator in ("==", "===") and "*" not in s.version]
        if len(pins) == 1:
            out.append((req.name, pins[0]))
    return out


def _surface_of_pinned_deps(package: str, version: str) -> APISurface | None:
    """The merged surfaces of a code-less package's exactly-pinned
    dependencies (one level: those are where its code lives)."""
    merged = None
    for name, ver in _pinned_deps(package, version):
        surf = extract_surface(name, ver, _follow=False)
        if surf is None:
            continue
        if merged is None:
            merged = APISurface(version=version)
        merged.modules |= surf.modules
        merged.classes |= surf.classes
        merged.names |= surf.names
        merged.functions.update(surf.functions)
        for k, v in surf.exports.items():
            merged.exports.setdefault(k, set()).update(v)
        merged.bases.update(surf.bases)
        merged.attributes |= surf.attributes
        merged.instance_attributes |= surf.instance_attributes
        merged.deprecated.update(surf.deprecated)
        for fn, params in surf.deprecated_params.items():
            merged.deprecated_params.setdefault(fn, {}).update(params)
    return merged


def _is_public_api(dotted: str) -> bool:
    """True if no segment of the dotted path is private (underscore-prefixed)
    or a bundled test suite (``sklearn.datasets.tests``)."""
    for seg in dotted.split("."):
        if seg.startswith("_") and not (seg.startswith("__") and seg.endswith("__")):
            return False
        if seg in ("tests", "test"):
            return False
    return True


def _instance_attribute(surface: APISurface, dotted: str) -> bool:
    """Is ``dotted`` (Class.attr) set on instances by the class or a base?"""
    if dotted in surface.instance_attributes:
        return True
    cls, _, attr = dotted.rpartition(".")
    if cls not in surface.classes:
        return False
    idx = _classes_by_short(surface)
    seen, todo = {cls}, [cls]
    while todo:
        for base in surface.bases.get(todo.pop(), []):
            for cand in idx.get(base, []):
                if f"{cand}.{attr}" in surface.instance_attributes:
                    return True
                if cand not in seen:
                    seen.add(cand)
                    todo.append(cand)
    return False


def _reachable(surface: APISurface, dotted: str) -> bool:
    """Is ``dotted`` still importable/accessible in ``surface``?

    True if it's defined there, re-exported by its parent module, or (for a
    method) provided by a base class.
    """
    if dotted in surface.functions or dotted in surface.classes or dotted in surface.modules \
            or dotted in surface.attributes:
        return True
    if "." not in dotted:
        return False
    parent, short = dotted.rsplit(".", 1)
    if short in surface.exports.get(parent, ()):
        return True
    if parent in surface.classes:
        return _inherited(surface, parent, short) is not None
    return False


def _memo(surface: APISurface, name: str, build):
    """An index built once per surface (it was rebuilt thousands of times in
    one diff), rebuilt if the surface has grown since."""
    size = (len(surface.classes), len(surface.functions), len(surface.attributes))
    cached = surface.__dict__.get(name)
    if cached is None or cached[0] != size:
        cached = (size, build())
        surface.__dict__[name] = cached
    return cached[1]


def _classes_by_short(surface: APISurface) -> dict[str, list[str]]:
    def build():
        idx: dict[str, list[str]] = {}
        for c in surface.classes:
            idx.setdefault(c.rsplit(".", 1)[-1], []).append(c)
        return idx
    return _memo(surface, "_idx_classes", build)


def _defs_by_short(surface: APISurface) -> dict[str, list[str]]:
    """Every function, class and attribute by its last name segment."""
    def build():
        idx: dict[str, list[str]] = {}
        for k in list(surface.functions) + list(surface.classes) + list(surface.attributes):
            idx.setdefault(k.rsplit(".", 1)[-1], []).append(k)
        return idx
    return _memo(surface, "_idx_defs", build)


def _inherited(surface: APISurface, cls: str, member: str,
               _seen: set[str] | None = None) -> str | None:
    """Dotted path of ``member`` found on a base class of ``cls``, if any."""
    _seen = _seen if _seen is not None else set()
    if cls in _seen:
        return None
    _seen.add(cls)
    idx = _classes_by_short(surface)
    for base in surface.bases.get(cls, []):
        for cand in idx.get(base, []):
            for path in (f"{cand}.{member}",):
                if path in surface.functions or path in surface.attributes:
                    return path
            found = _inherited(surface, cand, member, _seen)
            if found:
                return found
    return None


def _positional_index(sig: FuncSig, param: str) -> int | None:
    """Index of param among positional arguments a caller passes (self/cls
    excluded); None when it can only be passed by keyword."""
    positional = [p for p in sig.params if p not in sig.kwonly]
    if positional and positional[0] in ("self", "cls"):
        positional = positional[1:]
    return positional.index(param) if param in positional else None


def _member_of(surface: APISurface, dotted: str) -> str | None:
    parent = dotted.rsplit(".", 1)[0]
    return parent.rsplit(".", 1)[-1] if parent in surface.classes else None


def _still_at(new: APISurface, short: str) -> list[str]:
    """Import paths through which ``short`` is still reachable in ``new``."""
    paths = [f"{m}.{short}" for m, names in new.exports.items() if short in names]
    paths += _defs_by_short(new).get(short, [])
    return sorted(set(paths))


def _package_of(dotted: str) -> str:
    """Package a definition's module sits in, ignoring privacy underscores:
    numpy._core.fromnumeric.round_ -> numpy.core."""
    module = dotted.rsplit(".", 1)[0]
    parent = module.rsplit(".", 1)[0] if "." in module else module
    return ".".join(seg.lstrip("_") for seg in parent.split("."))


def _new_home(new: APISurface, old: str, kind: str) -> str | None:
    """Where a name that vanished from ``old`` lives now: a unique definition
    of the same name in the same package (pkg.urls.f -> pkg.newurls.f). A
    same-named function elsewhere (numpy.ma.core.round_) is a different API."""
    short = old.rsplit(".", 1)[-1]
    pool = new.functions if kind == "function" else new.classes
    hits = [k for k in _defs_by_short(new).get(short, []) if k in pool and _is_public_api(k)
            and _package_of(k) == _package_of(old)]
    return hits[0] if len(hits) == 1 else None


def _subclasses(surface: APISurface) -> dict[str, list[str]]:
    """Classes by the short name of each base they name."""
    def build():
        idx: dict[str, list[str]] = {}
        for cls, bases in surface.bases.items():
            for b in bases:
                idx.setdefault(b.rsplit(".", 1)[-1], []).append(cls)
        return idx
    return _memo(surface, "_idx_subclasses", build)


def _inherited_by(old: APISurface, new: APISurface, owner: str, member: str, removed: bool) -> frozenset[str]:
    """Short names of the classes that got ``member`` from ``owner`` in
    ``old`` (they don't define it themselves): scikit-learn's
    ``TfidfVectorizer.get_feature_names`` is ``CountVectorizer``'s. One that
    has its own in ``new``, or (for a removal) still inherits one, is left
    out."""
    found: set[str] = set()
    seen = {owner}
    stack = [owner]
    kids = _subclasses(old)
    while stack:
        for sub in kids.get(stack.pop().rsplit(".", 1)[-1], []):
            if sub in seen or f"{sub}.{member}" in old.functions or f"{sub}.{member}" in old.attributes:
                continue  # its own member: a change to the base's isn't one to it
            seen.add(sub)
            stack.append(sub)
            there = sub if sub in new.classes else _moved_class(new, sub)
            if there is not None and (f"{there}.{member}" in new.functions
                                      or (removed and _inherited(new, there, member) is not None)):
                continue
            found.add(sub.rsplit(".", 1)[-1])
    return frozenset(found)


def _moved_class(new: APISurface, old_cls: str) -> str | None:
    """Where a class that left its module is defined now, in a private
    module or not: the one class of that name in the same package."""
    short = old_cls.rsplit(".", 1)[-1]
    hits = [k for k in _classes_by_short(new).get(short, []) if _package_of(k) == _package_of(old_cls)]
    return hits[0] if len(hits) == 1 else None


def diff_surfaces(old: APISurface, new: APISurface) -> list[APIChange]:
    """Compute precise API changes from old to new surface.

    Only public API is reported — private modules and underscore-prefixed
    names are internal and users shouldn't depend on them. Re-exports and
    inherited members count as still available, so a function moved between
    modules (but still importable from the same place) is not a removal.
    """
    changes: list[APIChange] = []

    # removed modules
    for mod in old.modules - new.modules:
        if not _is_public_api(mod):
            continue
        changes.append(APIChange(
            kind="removed_module", api=mod,
            detail=f"Module '{mod}' was removed in {new.version}",
        ))

    removed_modules = old.modules - new.modules

    # removed classes
    for cls in old.classes - new.classes:
        if not _is_public_api(cls) or _reachable(new, cls):
            continue
        mod = cls.rsplit(".", 1)[0]
        if mod in new.modules or mod not in removed_modules:
            home = _new_home(new, cls, "class")
            changes.append(APIChange(
                kind="removed_class", api=cls,
                detail=f"Class '{cls}' was removed in {new.version}"
                       + (f" (now at '{home}')" if home else ""),
                replacement=home, still_at=_still_at(new, cls.rsplit(".", 1)[-1]),
            ))

    # functions removed or changed
    for fname, old_sig in old.functions.items():
        if not _is_public_api(fname):
            continue
        new_sig = new.functions.get(fname)
        parent, short = fname.rsplit(".", 1)
        if new_sig is None and parent in new.classes:
            inherited = _inherited(new, parent, short)
            if inherited:
                new_sig = new.functions.get(inherited)
                if new_sig is None:
                    continue  # became an attribute on a base: still accessible
        if new_sig is None and parent in old.classes and parent not in new.classes:
            # a class that moved (scikit-learn's ``dict_vectorizer`` became
            # ``_dict_vectorizer``) and is still imported from where it was
            # re-exported: its methods are compared where it lives now
            home = _moved_class(new, parent)
            if home is not None:
                there = f"{home}.{short}" if f"{home}.{short}" in new.functions else _inherited(new, home, short)
                if there is not None and there not in new.functions:
                    continue  # an attribute on a base now: still accessible
                if there is None:
                    if not (short.startswith("__") and short.endswith("__")):
                        cls = parent.rsplit(".", 1)[-1]
                        changes.append(APIChange(
                            kind="removed_function", api=fname,
                            detail=f"'{cls}.{short}()' was removed in {new.version}",
                            member_of=cls, still_at=_still_at(new, short),
                        ))
                    continue
                new_sig = new.functions[there]
        if new_sig is None:
            if short.startswith("__") and short.endswith("__"):
                continue  # dunders (module __getattr__, __repr__, ...) are not API calls
            if _reachable(new, fname):
                continue  # re-exported: same import path still works
            # report only if the enclosing module/class still exists; otherwise the
            # removal of the parent is the finding
            if parent in new.modules or parent in new.classes:
                home = _new_home(new, fname, "function")
                changes.append(APIChange(
                    kind="removed_function", api=fname,
                    detail=f"'{fname}()' was removed in {new.version}"
                           + (f" (now at '{home}')" if home else ""),
                    replacement=home, still_at=_still_at(new, short),
                    member_of=_member_of(old, fname),
                ))
            continue

        old_params = set(old_sig.params) - {"self", "cls"}
        new_params = set(new_sig.params) - {"self", "cls"}

        # parameter removals (ignore if new sig accepts **kwargs)
        removed_params = old_params - new_params
        # one a decorator renamed (matplotlib's rename_parameter) is still
        # accepted, with a warning: deprecated, not removed
        removed_params -= set(new.deprecated_params.get(fname, ()))
        if removed_params and not new_sig.has_kwargs:
            for p in sorted(removed_params):
                changes.append(APIChange(
                    kind="removed_param", api=fname, param=p,
                    detail=f"Parameter '{p}' removed from '{fname}()' in {new.version}",
                ))

        # new parameters without a default: every existing call breaks
        for p in new_sig.required:
            if p in old_params or p in ("self", "cls"):
                continue
            changes.append(APIChange(
                kind="added_required_param", api=fname, param=p,
                position=_positional_index(new_sig, p),
                detail=f"'{fname}()' now requires a '{p}' argument ({new.version})",
            ))

        # a parameter that had a default and no longer does (yaml.load's Loader)
        for p in new_sig.required:
            if p in old_params and p not in old_sig.required and p not in ("self", "cls"):
                changes.append(APIChange(
                    kind="added_required_param", api=fname, param=p,
                    position=_positional_index(new_sig, p),
                    detail=f"'{p}' is now a required argument of '{fname}()' ({new.version})",
                ))

        # a parameter that used to be positional is now keyword-only, and no
        # positional parameter takes its place: pandas 3's
        # ``reindex(labels=None, *, index=None, ...)`` still accepts the one
        # positional argument ``reindex(index=None, ...)`` did
        old_positional = [x for x in old_sig.params if x not in old_sig.kwonly]
        if old_positional and old_positional[0] in ("self", "cls"):
            old_positional = old_positional[1:]
        new_positional = [x for x in new_sig.params if x not in new_sig.kwonly and x not in ("self", "cls")]
        for idx, p in enumerate(old_positional):
            if p in new_sig.kwonly and p not in old_sig.kwonly and idx >= len(new_positional):
                changes.append(APIChange(
                    kind="became_keyword_only", api=fname, param=p, position=idx,
                    detail=f"'{p}' of '{fname}()' is keyword-only since {new.version}: "
                           f"pass it as {p}=...",
                ))
            if p in new_sig.posonly and p not in old_sig.posonly:
                changes.append(APIChange(
                    kind="became_positional_only", api=fname, param=p, position=idx,
                    detail=f"'{p}' of '{fname}()' is positional-only since {new.version}",
                ))

    changes += _newly_deprecated(old, new)

    old_modules = frozenset(old.modules)
    for c in changes:
        # constructor changes are reached as pkg.Cls(...), so they aren't "members"
        if c.param is not None and not c.api.endswith(".__init__") and c.kind != "deprecated_param":
            c.member_of = _member_of(old, c.api)  # (a deprecation's is its definition's, set above)
        if c.member_of is None and c.api.removesuffix(".__init__").rpartition(".")[0] in old_modules:
            c.old_modules = old_modules
        elif c.member_of is not None and c.kind != "removed_attribute":
            owner, member = c.api.rsplit(".", 1)
            c.inherited_by = _inherited_by(old, new, owner, member, removed=c.kind == "removed_function")

    # re-exports that disappeared: `from flask import Markup` stops working
    already = {c.api for c in changes}
    for mod, names in old.exports.items():
        if not _is_public_api(mod) or mod not in new.modules:
            continue
        for name in sorted(names):
            dotted = f"{mod}.{name}"
            if not _is_public_api(dotted) or dotted in already or _reachable(new, dotted):
                continue
            if name in new.names and dotted in new.exports.get(mod, ()):
                continue
            changes.append(APIChange(
                kind="removed_export", api=dotted,
                detail=f"'{name}' can no longer be imported from '{mod}' ({new.version})",
            ))

    # removed public constants / attributes
    for attr in old.attributes - new.attributes:
        if not _is_public_api(attr) or _reachable(new, attr) or _instance_attribute(new, attr):
            continue
        parent = attr.rsplit(".", 1)[0]
        if parent in new.modules or parent in new.classes:
            changes.append(APIChange(
                kind="removed_attribute", api=attr,
                detail=f"'{attr}' was removed in {new.version}",
                member_of=_member_of(old, attr),
                still_at=_still_at(new, attr.rsplit(".", 1)[-1]),
            ))

    return changes


_QUOTED = r"[`'\"]+@?([A-Za-z_][\w.]*?)(?:\(\))?[`'\"]+"
_USE_INSTEAD = re.compile(
    # "use `model_dump`", "in favor of 'pattern'", "renamed to `x`": a quoted name
    rf"\b(?:use|using|in\s+favou?r\s+of|replaced\s+(?:by|with)|superseded\s+by|renamed\s+to)\s+(?:the\s+)?{_QUOTED}"
    # "use model_dump instead": a bare name, then "instead"
    r"|\buse\s+@?([A-Za-z_][\w.]*?)(?:\(\))?\s+instead\b", re.IGNORECASE)


def _replacement_in(message: str, old: str) -> str | None:
    """The name a deprecation message says to use instead, if it names one
    (not the deprecated name itself: "You should not use the 'timeout'
    argument")."""
    for m in _USE_INSTEAD.finditer(message):
        name = (m.group(1) or m.group(2)).rstrip(".")
        if name and name != old and name.rsplit(".", 1)[-1] != old.rsplit(".", 1)[-1]:
            return name
    return None


def _newly_deprecated(old: APISurface, new: APISurface) -> list[APIChange]:
    """APIs and parameters the new version's code deprecates that the old
    version's didn't, among those the old version has (code written for it
    can use them)."""
    changes = []
    for api, message in sorted(new.deprecated.items()):
        if api in old.deprecated or not (api in old.functions or api in old.classes or _reachable(old, api)):
            continue
        public = _public_path(new, api)
        if public is None:
            continue
        shown = public.removesuffix(".__init__")
        changes.append(APIChange(
            kind="deprecated", api=public,
            detail=f"'{shown}' is deprecated in {new.version}" + (f": {message}" if message else ""),
            replacement=_replacement_in(message, shown),
            member_of=None if api.endswith(".__init__") else _member_of(new, api),
            on_import=api not in new.functions and api not in new.classes,
        ))
    for api, params in sorted(new.deprecated_params.items()):
        old_sig = old.functions.get(api)
        public = _public_path(new, api)
        if old_sig is None or public is None:
            continue
        for param, message in sorted(params.items()):
            if param in old.deprecated_params.get(api, {}) or not (param in old_sig.params or old_sig.has_kwargs):
                continue
            changes.append(APIChange(
                kind="deprecated_param", api=public, param=param,
                detail=f"Passing '{param}' to '{public.removesuffix('.__init__')}()' is deprecated in {new.version}"
                       + (f": {message}" if message else ""),
                replacement=_replacement_in(message, param),
                member_of=None if api.endswith(".__init__") else _member_of(new, api),
            ))
    return changes


def _public_path(surface: APISurface, api: str) -> str | None:
    """The path code reaches ``api`` by: itself when public, else through a
    public module that re-exports its top-level name (pytest.yield_fixture
    for _pytest.fixtures.yield_fixture, httpx.URL.raw for
    httpx._urls.URL.raw). None for internals."""
    if _is_public_api(api.removesuffix(".__init__")):
        return api
    parts = api.split(".")
    cut = next((i for i in range(len(parts) - 1, 0, -1) if ".".join(parts[:i]) in surface.modules), None)
    if cut is None:
        return None
    rest = parts[cut:]
    if any(seg.startswith("_") and not (seg.startswith("__") and seg.endswith("__")) for seg in rest):
        return None
    homes = [m for m, names in surface.exports.items() if rest[0] in names and _is_public_api(m)]
    if not homes:
        return None
    return ".".join([min(homes, key=lambda m: (m.count("."), m)), *rest])


def get_return_types(package: str, *versions: str) -> dict[str, str]:
    """{function short name: class short name it returns}, from annotations in
    any of the given versions. Lets ``e = create_engine(); e.execute()`` be
    matched against changes to ``Engine.execute``. Ambiguous names are dropped."""
    seen: dict[str, set[str]] = {}
    for v in versions:
        surf = extract_surface(package, v)
        if surf is None:
            continue
        for fname, sig in surf.functions.items():
            if sig.returns and _is_public_api(fname):
                seen.setdefault(fname.rsplit(".", 1)[-1], set()).add(sig.returns)
    return {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}


def get_api_changes(package: str, from_version: str, to_version: str) -> list[APIChange] | None:
    """Extract both surfaces and diff them. Returns None if extraction fails."""
    old = extract_surface(package, from_version)
    new = extract_surface(package, to_version)
    if old is None or new is None:
        return None
    return diff_surfaces(old, new)
