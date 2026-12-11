"""Cross-reference code usages against changelog changes."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from depshift.release_notes import ChangeEntry
from depshift.scanner import Usage


@dataclass
class Risk:
    """A usage that may be affected by a change."""
    usage: Usage
    change: ChangeEntry
    severity: str  # "breaking", "deprecated", "warning"


# conventional import aliases used in changelogs: "np.NaN" means numpy.NaN
COMMON_ALIASES = {
    "np": "numpy", "pd": "pandas", "sa": "sqlalchemy", "tf": "tensorflow",
    "plt": "matplotlib.pyplot", "mpl": "matplotlib", "nx": "networkx",
    "xr": "xarray", "pl": "polars", "jnp": "jax.numpy", "sns": "seaborn",
    "dd": "dask.dataframe", "da": "dask.array", "sp": "scipy",
}


def normalize_api(api: str, package: str) -> str:
    """Normalize an API string for comparison."""
    api = api.strip().rstrip("()")
    head, _, rest = api.partition(".")
    full = COMMON_ALIASES.get(head)
    if full and (full == package or full.startswith(package + ".")):
        api = f"{full}.{rest}" if rest else full
    # ensure it starts with package name
    if not api.startswith(f"{package}.") and api != package:
        api = f"{package}.{api}"
    return api  # case-sensitive, like Python: numpy.NaN is not numpy.nan


def _root_for(usage: Usage, package: str | Iterable[str]) -> str:
    """Pick the import name this usage belongs to (longest match wins)."""
    if isinstance(package, str):
        return package
    names = _longest_first(tuple(package))
    for n in names:
        if usage.attr_chain == n or usage.attr_chain.startswith(f"{n}."):
            return n
    return names[0] if names else ""


@lru_cache(maxsize=256)
def _longest_first(names: tuple[str, ...]) -> list[str]:
    return sorted(names, key=len, reverse=True)


@dataclass(frozen=True)
class _Facts:
    """What a change's note says about how calls are affected: worked out
    once per note, not once per line of code it is compared with."""
    keyword_only: bool        # "became keyword-only": passing by keyword is right
    positional: bool          # only calls passing (too many) positional arguments
    allowed: int              # how many leading arguments may stay positional
    value: str | None         # "Passing the string ``"self"`` to": that value only
    param_change: bool        # about one parameter of a callable


@lru_cache(maxsize=65536)
def _facts(api: str, description: str) -> _Facts:
    positional_only = bool(_POSITIONAL_ONLY.search(description))
    keyword_only = bool(_KEYWORD_ONLY.search(description)) and not positional_only
    value = _PASSING_VALUE.search(description)
    return _Facts(
        keyword_only=keyword_only,
        positional=(bool(_POSITIONAL.search(description)) or keyword_only) and not positional_only,
        allowed=_positional_allowed(description),
        value=value.group(1) if value else None,
        param_change=_param_change(api, description),
    )


_STAR_IMPORT = re.compile(r"\bimport\s*\*")
# what indexing an object (``obj[...]``, ``obj[...] = v``, ``del obj[...]``) uses
_ITEM_ACCESS = frozenset({"__getitem__", "__setitem__", "__delitem__", "__class_getitem__"})


def match_usage_to_change(usage: Usage, change: ChangeEntry,
                          package: str | Iterable[str]) -> Risk | None:
    """Check if a usage is affected by a change.

    package is the import name (or names) the usage was scanned for.
    """
    package = _root_for(usage, package)
    usage_api = normalize_api(usage.attr_chain, package)
    change_api = normalize_api(change.api, package)
    if change_api == package or change.api == "unknown":
        # "Import X from flask instead" names the package itself, which is
        # not a change to every usage of it
        return None
    if usage.held and _names(normalize_api(usage.held, package), change_api, package):
        # "mnist = fetch_mldata(...)" then "mnist.data": the line that made the
        # object calls fetch_mldata and is reported; using what it returned
        # doesn't call it again. A change to a member (Session.get) still
        # matches s.get
        return None

    def sev() -> str:
        if getattr(change, "confidence", "medium") == "low":
            return "warning"  # mentioned, not shown to be removed
        return "breaking" if change.kind in ("removed", "changed") else "deprecated"

    # removed/renamed keyword argument the usage actually passes:
    # change "Retry.method_whitelist" vs call Retry(method_whitelist=...).
    # Passing the parameter makes the note relevant, not more certain: a
    # low-confidence note stays a mention here too
    facts = _facts(change.api, change.description)
    if usage.kwargs and change.kind in ("removed", "changed", "deprecated", "renamed") and not facts.keyword_only:
        # (a parameter that became keyword-only is passed right by keyword)
        parts = change.api.rstrip("()").split(".")
        param = parts[-1]
        owner = parts[-2] if len(parts) > 1 else None
        chain = usage.attr_chain.split(".")
        callee = chain[-1]
        # "``json`` functions no longer take an ``encoding`` parameter": a
        # function of that module, flask.json.dumps(encoding=...)
        in_module = owner is not None and owner.islower() and len(chain) > 2 and chain[-2] == owner
        if param in usage.kwargs and owner is not None and (owner == callee or in_module):
            if sev() == "warning" and not facts.param_change:
                # a note about something else that names :paramref:`mapped_column.default`
                # on the way (low confidence): passing default= is no lead to
                # it, and every mapped_column(default=...) would be listed.
                # One about the parameter ("Deprecated allowing non-integer
                # ``periods``") still lists the calls that pass it
                return None
            if _passes_other_value(usage.code, param, change.description) \
                    or _passes_allowed_type(usage.code, param, change.description):
                return None  # "Deprecated ``axis=1``", the call passes axis=0
            return Risk(usage=usage, change=change, severity=sev())

    if facts.value and usage.usage_type == "function_call" and not _passes(usage.code, facts.value):
        # "Passing the string ``"self"`` to ``fields.Nested`` is deprecated":
        # only calls that pass that value
        return None

    if facts.positional:
        # "Passing arguments to pytest.fixture() as positional arguments is
        # deprecated", "All parameters to ``MultiCursor`` starting from
        # *useblit* are becoming keyword-only": only calls that pass a
        # positional argument
        if usage.attr_chain.rsplit(".", 1)[-1] != change.api.rstrip("()").rsplit(".", 1)[-1]:
            # "pd.read_csv(f).query(...).pivot_table('a', 'b')": the positional
            # arguments are pivot_table's, not read_csv's
            return None
        positional = next((int(a[4:]) for a in usage.call_args or [] if a.startswith("pos:")), 0)
        if positional <= facts.allowed:
            return None

    if facts.param_change:
        # "The ``root_path`` parameter in ``FastAPI()`` is deprecated" concerns
        # calls that pass root_path (handled above), not every use of FastAPI
        return None

    excepted = getattr(change, "exceptions", None) or []
    if excepted:
        # a module deprecated/removed except for some members: the module
        # itself stays, and so do those members
        if usage_api == change_api:
            return None
        if usage_api.startswith(change_api + "."):
            member = usage_api[len(change_api) + 1:].split(".")[0]
            if member in excepted:
                return None

    if usage_api == package:
        # a bare `import numpy` touches every change in the package; listing
        # them all on the import line is noise
        return None

    if _names(usage_api, change_api, package, named_for=sev() != "warning"):
        return Risk(usage=usage, change=change, severity=sev())

    # change is a child of something the usage touches. Not through a class:
    # using ``FastAPI`` doesn't use ``FastAPI.openapi_prefix``, and
    # ``pd.Series(...)`` doesn't use ``Series.str.__iter__``; if your code
    # used the member (or passed it), it is matched directly above. Nor for
    # a line that names the module or object only to use a member: each
    # member the code uses is a usage of its own, matched directly ("import
    # matplotlib.pyplot as plt" doesn't use pyplot.register_cmap; the
    # "names.str" in "names.str.capitalize()" doesn't iterate, nor does
    # "monte.str[0:3]", which indexes). A star import's names aren't usages
    # of their own, and "for ch in names.str" may well iterate, so those stay
    owner, member = change_api.rsplit(".", 1)
    through = owner.split(".")[usage_api.count("."):]  # the usage's name, down to the owner
    if change_api.startswith(f"{usage_api}.") and not any(p[:1].isupper() for p in through) \
            and _may_use_any_member(usage, member):
        return Risk(usage=usage, change=change, severity="warning")

    # release notes often name things bare ("``BaseResponse`` is removed"):
    # match the name your code uses, wherever it lives in the package, when
    # the name is distinctive enough not to be a coincidence
    bare = change.api.strip().rstrip("()")
    if "." not in bare and _distinctive(bare) and usage.attr_chain.rsplit(".", 1)[-1] == bare:
        return Risk(usage=usage, change=change, severity=sev())

    return None


# "Passing the string ``"self"`` to", "passing ``None`` as": one value, quoted or a constant
_PASSING_VALUE = re.compile(
    r"\bpass(?:ing|ed)?\s+(?:the\s+)?(?:(?:string|value|literal)\s+)?`{1,2}"
    r"((?:\"[^\"`]{1,40}\"|'[^'`]{1,40}'|None|True|False))`{1,2}\s+(?:to|as|for|into)\b", re.IGNORECASE)


def _passes(code: str, value: str) -> bool:
    """Does this line of code pass ``value`` (either quote style)?"""
    if value[:1] in "\"'":
        inner = value[1:-1]
        return f'"{inner}"' in code or f"'{inner}'" in code
    return re.search(rf"\b{value}\b", code) is not None


def _may_use_any_member(usage: Usage, member: str) -> bool:
    """Might this line use ``member`` of what it names without naming the
    member itself?"""
    if usage.usage_type == "import":
        return bool(_STAR_IMPORT.search(usage.code))
    if usage.then == ".":
        return False
    return usage.then != "[]" or member in _ITEM_ACCESS


_FACTORY = re.compile(r"(?:create|make|new|build|open)_?([A-Za-z]\w*)")


def _makes(name: str, cls: str) -> bool:
    """Is ``name`` a factory named for class ``cls`` (create_engine makes an
    Engine, make_pipeline a Pipeline, create_async_engine an AsyncEngine)?"""
    m = _FACTORY.fullmatch(name)
    return m is not None and cls[:1].isupper() and m.group(1).replace("_", "").lower() == cls.lower()


_POSITIONAL = re.compile(r"\b(?:positional(?:ly)?|non-keyword)\s+(?:arguments?|args?|parameters?)\b|\bpositionally\b|"
                         r"\bby\s+position\b", re.IGNORECASE)
# "Disallow passing non-keyword arguments to :func:`read_excel` except ``io``
# and ``sheet_name``", "other than *num*, *figsize*, and *dpi*": these may
# still be passed by position
_STILL_POSITIONAL = re.compile(
    r"\b(?:except(?:\s+for)?|other\s+than)\s+((?:(?::\w+:)?`{1,2}\w+`{1,2}|\*\w+\*)"
    r"(?:\s*(?:,|\band\b|\bor\b)\s*(?:and\s+|or\s+)?(?:(?::\w+:)?`{1,2}\w+`{1,2}|\*\w+\*))*)", re.IGNORECASE)


def _positional_allowed(desc: str) -> int:
    """How many leading arguments a note still lets callers pass by position."""
    m = _STILL_POSITIONAL.search(desc)
    return len(re.findall(r"`{1,2}\w+`{1,2}|\*\w+\*", m.group(1))) if m else 0
_POSITIONAL_ONLY = re.compile(r"\bpositional[- ]only\b", re.IGNORECASE)
_KEYWORD_ONLY = re.compile(r"\bkeyword[- ]only\b", re.IGNORECASE)
_PARAM_WORDS = re.compile(r"\b(?:param(?:eter)?s?|arguments?|args?|kwargs?|keywords?|options?)\b", re.IGNORECASE)


def _is_param_change(change: ChangeEntry) -> bool:
    """Is this change about one parameter of a callable (``Owner.param``)?"""
    return _facts(change.api, change.description).param_change


def _param_change(api: str, desc: str) -> bool:
    parts = api.rstrip("()").split(".")
    if len(parts) < 2:
        return False
    param = parts[-1]
    if not param.isidentifier() or param[:1].isupper():
        return False  # "Session.Request" is a member, not a parameter
    if re.search(rf"`{{1,2}}{re.escape(param)}=[^`]*`{{1,2}}", desc):
        return True  # "Deprecated ``axis=1`` in :meth:`DataFrame.ewm`": a keyword by its form
    if re.search(rf"`{{1,2}}{re.escape(param)}`{{1,2}}\s+(?:in|of|from|for|to)\s+(?:the\s+)?:(?:func|meth):", desc):
        return True  # "Deprecates `cov_init` in :func:`covariance.graphical_lasso`": a callable's
    # matplotlib writes a parameter as *name*: "*canvas* parameter to ``MultiCursor``"
    return bool(_PARAM_WORDS.search(desc)) and re.search(
        rf"(?:`{{1,2}}|(?<!\*)\*){re.escape(param)}(?:`{{1,2}}|\*(?!\*))", desc) is not None


_NON_TYPE = re.compile(r"\bnon[- ](integer|int|boolean|bool|string|str)\b", re.IGNORECASE)
_TYPE_LITERALS = {"integer": r"-?\d+", "int": r"-?\d+", "boolean": r"True|False", "bool": r"True|False",
                  "string": r"\"[^\"]*\"|'[^']*'", "str": r"\"[^\"]*\"|'[^']*'"}


def _passes_allowed_type(code: str, param: str, desc: str) -> bool:
    """"Deprecated allowing non-integer ``periods`` argument": does the call
    pass ``param`` a literal of the type that stays allowed (periods=8)?"""
    kind = re.search(_NON_TYPE.pattern + rf"\s+`{{1,2}}{re.escape(param)}`{{1,2}}", desc, re.IGNORECASE)
    passed = re.search(rf"\b{re.escape(param)}\s*=\s*([^,)\s]+)", code)
    return bool(kind and passed and re.fullmatch(_TYPE_LITERALS[kind.group(1).lower()], passed.group(1)))


_LITERAL = re.compile(r"""-?\d[\w.]*|"[^"]*"|'[^']*'|True|False|None""")


def _passes_other_value(code: str, param: str, desc: str) -> bool:
    """Does the call pass ``param`` a literal other than the one the note
    names ("Deprecated ``axis=1``" and ``df.ewm(axis=0)``)?"""
    named = re.search(rf"`{{1,2}}{re.escape(param)}=([^`]+)`{{1,2}}", desc)
    passed = re.search(rf"\b{re.escape(param)}\s*=\s*([^,)\s]+)", code)
    if not named or not passed or not _LITERAL.fullmatch(named.group(1).strip()) \
            or not _LITERAL.fullmatch(passed.group(1)):
        return False  # a variable may hold that value
    def norm(v: str) -> str:
        return v.strip().replace("'", '"')
    return norm(named.group(1)) != norm(passed.group(1))


_COMMON_NAMES = {
    "get", "set", "load", "loads", "dump", "dumps", "open", "close", "read", "write", "run", "call",
    "copy", "update", "items", "keys", "values", "append", "extend", "format", "parse", "send",
    "request", "response", "session", "config", "settings", "connect", "execute", "query", "filter",
    "Request", "Response", "Session", "Config", "Settings", "Client", "Error", "Exception", "Base",
}


def _names(chain: str, change_api: str, package: str, named_for: bool = False) -> bool:
    """Does code that uses ``chain`` use the API a note names, or something
    in it? ``named_for``: also take a call named for a class as making it
    (select() makes a Select), as a note that states a change may; one that
    only mentions a member (Select.subquery, recommended in passing) would
    otherwise reach every query."""
    # the API itself, or something in it (the change affects requests.Session,
    # the code uses requests.Session.get)
    if chain == change_api or chain.startswith(f"{change_api}."):
        return True
    # notes name a member by its class ("the ``font_family`` attribute of
    # ``TexManager``"), code reaches it through a module or an object:
    # matplotlib.texmanager.TexManager.font_family, app.config.from_json
    short = change_api[len(package) + 1:]
    if "." not in short:
        return False
    tails = [short]
    head, _, rest = short.partition(".")
    if head.startswith("_") and "." in rest:
        # SQLAlchemy's docs write :class:`_engine.Engine` for
        # sqlalchemy.engine.Engine: a private first part is a docs alias
        tails.append(rest)
    for tail in tails:
        if chain.endswith(f".{tail}") or f".{tail}." in chain:
            return True
        # an object made by a factory named for its class:
        # create_engine("...").execute is Engine.execute
        cls = tail.split(".")[-2]
        parts = chain.split(".")
        # (a call named for the class, select(...).c, makes it too; not the
        # last name: in stmt.select() that's the member the code uses)
        made = ".".join(cls if _makes(p, cls) or (named_for and i < len(parts) - 1 and p == cls.lower()
                                                  and cls[:1].isupper()) else p
                        for i, p in enumerate(parts))
        if made != chain and (made.endswith(f".{tail}") or f".{tail}." in made):
            return True
    return False


def _distinctive(name: str) -> bool:
    """Is a bare name specific enough to identify one API ("BaseResponse",
    "before_first_request", "contextfunction"), unlike "get" or "Request"?"""
    if not name.isidentifier() or name in _COMMON_NAMES or name.startswith("__"):
        return False
    return (any(c.isupper() for c in name[1:]) or "_" in name.strip("_") or len(name) >= 10)


def analyze(usages: list[Usage], changes: list[ChangeEntry],
            package: str | Iterable[str]) -> tuple:
    """
    Cross-reference usages against changes.
    Returns (risks, safe_usages).
    """
    if not isinstance(package, str):
        package = list(package)
    risks: list[Risk] = []
    matched_usage_keys = set()

    # Every way a note matches a line shares a name between them (the
    # member, its owner, or the module the line uses), so each line is
    # compared only with the notes that name one of its parts
    by_part: dict[str, list[int]] = {}
    for i, change in enumerate(changes):
        if change.api == "unknown":
            continue
        for part in {p.rstrip("()") for p in change.api.rstrip("()").split(".")}:
            by_part.setdefault(part, []).append(i)

    for usage in usages:
        candidates = sorted({i for part in set(usage.attr_chain.split(".")) for i in by_part.get(part, ())})
        for i in candidates:
            change = changes[i]
            risk = match_usage_to_change(usage, change, package)
            if risk:
                risks.append(risk)
                matched_usage_keys.add((usage.file, usage.line, usage.attr_chain))

    safe_usages = [
        u for u in usages
        if (u.file, u.line, u.attr_chain) not in matched_usage_keys
    ]

    # sort risks: breaking first, then deprecated, then warning
    severity_order = {"breaking": 0, "deprecated": 1, "warning": 2}
    risks.sort(key=lambda r: severity_order.get(r.severity, 99))

    return risks, safe_usages
