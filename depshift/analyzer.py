"""Cross-reference code usages against changelog changes."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from depshift.changelog import ChangeEntry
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
    names = sorted(package, key=len, reverse=True)
    for n in names:
        if usage.attr_chain == n or usage.attr_chain.startswith(f"{n}."):
            return n
    return names[0] if names else ""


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

    def sev() -> str:
        if getattr(change, "confidence", "medium") == "low":
            return "warning"  # mentioned, not shown to be removed
        return "breaking" if change.kind in ("removed", "changed") else "deprecated"

    # removed/renamed keyword argument the usage actually passes:
    # change "Retry.method_whitelist" vs call Retry(method_whitelist=...).
    # Passing the parameter makes the note relevant, not more certain: a
    # low-confidence note stays a mention here too
    keyword_only = bool(_KEYWORD_ONLY.search(change.description)) \
        and not _POSITIONAL_ONLY.search(change.description)
    if usage.kwargs and change.kind in ("removed", "changed", "deprecated", "renamed") and not keyword_only:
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
            return Risk(usage=usage, change=change, severity=sev())

    value = _PASSING_VALUE.search(change.description)
    if value and usage.usage_type == "function_call" and not _passes(usage.code, value.group(1)):
        # "Passing the string ``"self"`` to ``fields.Nested`` is deprecated":
        # only calls that pass that value
        return None

    if (_POSITIONAL.search(change.description) or keyword_only) and not _POSITIONAL_ONLY.search(change.description):
        # "Passing arguments to pytest.fixture() as positional arguments is
        # deprecated", "All parameters to ``MultiCursor`` starting from
        # *useblit* are becoming keyword-only": only calls that pass a
        # positional argument
        positional = next((int(a[4:]) for a in usage.call_args or [] if a.startswith("pos:")), 0)
        if positional == 0:
            return None

    if _is_param_change(change):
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

    # direct match
    if usage_api == change_api:
        return Risk(usage=usage, change=change, severity=sev())

    # usage is a child of the changed API (e.g. change affects requests.Session,
    # usage is requests.Session.get)
    if usage_api.startswith(f"{change_api}."):
        return Risk(usage=usage, change=change, severity=sev())

    if usage_api == package:
        # a bare `import numpy` touches every change in the package; listing
        # them all on the import line is noise
        return None

    # notes name a member by its class ("the ``font_family`` attribute of
    # ``TexManager``"), code reaches it through a module or an object:
    # matplotlib.texmanager.TexManager.font_family, app.config.from_json
    short = change_api[len(package) + 1:]
    if "." in short:
        tails = [short]
        head, _, rest = short.partition(".")
        if head.startswith("_") and "." in rest:
            # SQLAlchemy's docs write :class:`_engine.Engine` for
            # sqlalchemy.engine.Engine: a private first part is a docs alias
            tails.append(rest)
        for tail in tails:
            if usage_api.endswith(f".{tail}") or f".{tail}." in usage_api:
                return Risk(usage=usage, change=change, severity=sev())
            # an object made by a factory named for its class:
            # create_engine("...").execute is Engine.execute
            cls = tail.split(".")[-2]
            made = ".".join(cls if _makes(p, cls) else p for p in usage_api.split("."))
            if made != usage_api and (made.endswith(f".{tail}") or f".{tail}." in made):
                return Risk(usage=usage, change=change, severity=sev())

    # change is a child of something the usage touches. Not for a class:
    # using ``FastAPI`` doesn't use ``FastAPI.openapi_prefix``; if your code
    # used the member (or passed it), it is matched directly above
    owner = change_api.rsplit(".", 1)[0]
    if change_api.startswith(f"{usage_api}.") and not owner.rsplit(".", 1)[-1][:1].isupper():
        severity = "warning"
        return Risk(usage=usage, change=change, severity=severity)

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


_FACTORY = re.compile(r"(?:create|make|new|build|open)_?([A-Za-z]\w*)")


def _makes(name: str, cls: str) -> bool:
    """Is ``name`` a factory named for class ``cls`` (create_engine makes an
    Engine, make_pipeline a Pipeline, create_async_engine an AsyncEngine)?"""
    m = _FACTORY.fullmatch(name)
    return m is not None and cls[:1].isupper() and m.group(1).replace("_", "").lower() == cls.lower()


_POSITIONAL = re.compile(r"\bpositional(?:ly)?\s+(?:arguments?|args?|parameters?)\b|\bpositionally\b", re.IGNORECASE)
_POSITIONAL_ONLY = re.compile(r"\bpositional[- ]only\b", re.IGNORECASE)
_KEYWORD_ONLY = re.compile(r"\bkeyword[- ]only\b", re.IGNORECASE)
_PARAM_WORDS = re.compile(r"\b(?:param(?:eter)?s?|arguments?|args?|kwargs?|keywords?|options?)\b", re.IGNORECASE)


def _is_param_change(change: ChangeEntry) -> bool:
    """Is this change about one parameter of a callable (``Owner.param``)?"""
    parts = change.api.rstrip("()").split(".")
    if len(parts) < 2:
        return False
    param = parts[-1]
    if not param.isidentifier() or param[:1].isupper():
        return False  # "Session.Request" is a member, not a parameter
    desc = change.description
    return bool(_PARAM_WORDS.search(desc)) and re.search(rf"`{{1,2}}{re.escape(param)}`{{1,2}}", desc) is not None


_COMMON_NAMES = {
    "get", "set", "load", "loads", "dump", "dumps", "open", "close", "read", "write", "run", "call",
    "copy", "update", "items", "keys", "values", "append", "extend", "format", "parse", "send",
    "request", "response", "session", "config", "settings", "connect", "execute", "query", "filter",
    "Request", "Response", "Session", "Config", "Settings", "Client", "Error", "Exception", "Base",
}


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

    for usage in usages:
        for change in changes:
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
