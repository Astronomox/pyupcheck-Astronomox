"""Match precise API surface changes against actual code usages.

This complements the changelog-based analyzer with facts derived from the
real API diff. It knows not just that you call a function, but which keyword
arguments you pass, so it can flag a removed parameter you actually use.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from depshift.apisurface import APIChange
from depshift.scanner import Usage


@dataclass
class PreciseRisk:
    usage: Usage
    change: APIChange
    severity: str  # "breaking", or "deprecated" for what the package's code deprecates
    reason: str


def _short_name(api: str) -> str:
    """Strip the module prefix to get the callable/attribute name."""
    return api.split(".")[-1]


def _usage_callable(usage: Usage) -> str:
    """Last segment of the usage's attribute chain."""
    return usage.attr_chain.split(".")[-1]


def _roots(package: str | Iterable[str]) -> list[str]:
    names = [package] if isinstance(package, str) else list(package)
    return sorted((n for n in names if n), key=len, reverse=True)


def _root_of(dotted: str, roots: list[str]) -> str | None:
    """The import root (longest match) a dotted path belongs to.

    Uses the real import names rather than the first segment, so for namespace
    packages ``google.protobuf.X`` and ``google.cloud.X`` are different packages.
    """
    for r in roots:
        if dotted == r or dotted.startswith(r + "."):
            return r
    return None


def _prefixes(dotted: str) -> list[str]:
    parts = dotted.split(".")
    return [".".join(parts[:i]) for i in range(len(parts), 1, -1)]


def match_precise(usages: list[Usage], changes: list[APIChange],
                  package: str | Iterable[str],
                  returns: dict[str, str] | None = None) -> list[PreciseRisk]:
    """Cross-reference real API changes against usages, including kwargs.

    A usage matches a change when the full dotted path agrees, or, because
    packages re-export names (``requests.get`` is defined in
    ``requests.api``), when the final name agrees within the same top-level
    package. Removed modules only match by path prefix.
    """
    risks: list[PreciseRisk] = []
    roots = _roots(package)

    def same_package(usage: Usage, change: APIChange) -> bool:
        root = _root_of(usage.attr_chain, roots)
        return root is not None and _root_of(change.api, [root]) is not None

    removed_modules = [ch for ch in changes if ch.kind == "removed_module"]
    removed_callables: dict[str, list[APIChange]] = {}
    removed_params: dict[str, list[tuple[str, APIChange]]] = {}
    required_params: dict[str, list[APIChange]] = {}
    kwonly_params: dict[str, list[APIChange]] = {}
    removed_attrs: dict[str, list[APIChange]] = {}
    removed_exports: dict[str, APIChange] = {}  # exact dotted path (re-exports only break that path)
    deprecated_apis: dict[str, list[APIChange]] = {}
    deprecated_params: dict[str, list[tuple[str, APIChange]]] = {}

    for ch in changes:
        short = _short_name(ch.api)
        if short == "__init__" and ch.api.count(".") >= 1:
            # constructor changes surface as calls to the class: pkg.Cls(...)
            short = ch.api.split(".")[-2]
        if ch.kind in ("removed_function", "removed_class"):
            removed_callables.setdefault(short, []).append(ch)
        elif ch.kind == "removed_param" and ch.param:
            removed_params.setdefault(short, []).append((ch.param, ch))
        elif ch.kind == "added_required_param":
            required_params.setdefault(short, []).append(ch)
        elif ch.kind in ("became_keyword_only",):
            kwonly_params.setdefault(short, []).append(ch)
        elif ch.kind == "removed_export":
            removed_exports.setdefault(ch.api, ch)
        elif ch.kind == "removed_attribute":
            removed_attrs.setdefault(short, []).append(ch)
        elif ch.kind == "deprecated":
            deprecated_apis.setdefault(short, []).append(ch)
        elif ch.kind == "deprecated_param" and ch.param:
            deprecated_params.setdefault(short, []).append((ch.param, ch))

    def pick(candidates, usage, loose=True):
        """Prefer an exact path match, else any same-package match.

        A candidate is skipped when the path the user wrote still resolves in
        the new version (re-exported or moved behind a compatible import).
        """
        chain = usage.attr_chain
        exact = [c for c in candidates if c.api == chain]
        if exact:
            return exact[0]
        if not loose:
            return None
        for c in candidates:
            if chain in getattr(c, "still_at", ()):
                continue
            if not same_class(usage, c):
                continue
            if same_package(usage, c):
                return c
        return None

    def same_class(usage, c) -> bool:
        """A method change only matches a usage reached through that class
        (``pkg.Session.get`` or an instance of it), never a module-level
        function of the same name (``click.command`` vs ``Context.command``)."""
        owner = getattr(c, "member_of", None)
        parts = usage.attr_chain.split(".")
        if owner is None:
            # module-level API: reached as ``<module>.<name>`` (where it is
            # defined, or a module that re-exports it), never through a class
            # or an object. ``pandas.Series.isnull`` and ``df.index`` share a
            # name with removed internals (``pandas.core.common.isnull``,
            # ``...sas_constants.index``) and are something else
            modules = getattr(c, "old_modules", None)
            return not modules or usage.attr_chain.rpartition(".")[0] in modules
        if len(parts) < 2:
            return False
        # pkg.Engine.execute, or e.execute() where e = create_engine() -> Engine;
        # or a subclass that inherited it (TfidfVectorizer from CountVectorizer)
        heirs = getattr(c, "inherited_by", None) or frozenset()
        cls = (returns or {}).get(parts[-2], parts[-2])
        return parts[-2] == owner or cls == owner or parts[-2] in heirs or cls in heirs

    def strict_pick(candidates, usage):
        """Exact path, or the package-root re-export (``pkg.NAME``)."""
        chain = usage.attr_chain
        for c in candidates:
            if c.api == chain:
                return c
            if chain in getattr(c, "still_at", ()):
                continue  # the name the user wrote still exists
            root = _root_of(chain, roots)
            if root and chain == f"{root}.{chain.rsplit('.', 1)[-1]}" and same_package(usage, c):
                return c
        return None

    def positional_count(usage) -> int:
        for a in usage.call_args or []:
            if a.startswith("pos:"):
                try:
                    return int(a[4:])
                except ValueError:
                    return 0
        return 0

    # what made the object a usage goes through, when that is gone (``gmm =
    # GMM()``, ``scores = cross_val_score(...)`` from a removed module): the
    # line that made it is reported, and using the object (``gmm.converged_``,
    # ``scores.mean()``, ``GMM(...).fit(X)``'s fit) doesn't reach it again
    gone = {ch.api for ch in changes
            if ch.kind in ("removed_module", "removed_class", "removed_function", "removed_export")}

    def made_by_gone(usage) -> bool:
        return bool(usage.held) and any(p in gone for p in _prefixes(usage.held))

    seen = set()

    def add(usage, ch, reason, severity="breaking"):
        key = (usage.file, usage.line, usage.attr_chain, ch.kind, ch.param)
        if key in seen:
            return
        seen.add(key)
        risks.append(PreciseRisk(usage=usage, change=ch, severity=severity, reason=reason))

    for usage in usages:
        if made_by_gone(usage):
            continue
        chain = usage.attr_chain
        callable_name = _usage_callable(usage)

        # removed module the user imports or reaches into
        mod = next((m for m in removed_modules
                    if chain == m.api or chain.startswith(m.api + ".")), None)
        if mod:
            add(usage, mod, mod.detail)
            continue

        # removed function/class the user references
        ch = pick(removed_callables.get(callable_name, []), usage)
        if ch:
            add(usage, ch, ch.detail)
            continue

        # an import path that no longer works (dropped re-export); also covers
        # pkg.Name.attr reached through the dropped name
        dropped = next((removed_exports[p] for p in _prefixes(chain) if p in removed_exports), None)
        if dropped:
            add(usage, dropped, dropped.detail)
            continue

        # removed constant/attribute
        ch = strict_pick(removed_attrs.get(callable_name, []), usage)
        if ch:
            add(usage, ch, ch.detail)
            continue

        # deprecated by the package's own code: it still works, and warns
        # when used (when imported, for a name a module __getattr__ serves).
        # A call can break in other ways too, so the checks go on
        warns = [c for c in deprecated_apis.get(callable_name, [])
                 if (c.on_import or usage.usage_type != "import")
                 and (usage.usage_type == "function_call" or not c.api.endswith(".__init__"))]
        ch = pick(warns, usage)
        if ch:
            add(usage, ch, ch.detail, "deprecated")

        if usage.usage_type != "function_call":
            continue

        # a parameter the package deprecates, passed by keyword
        for param, ch in deprecated_params.get(callable_name, []):
            if usage.kwargs and param in usage.kwargs and (ch.api == usage.attr_chain or
                                          (same_package(usage, ch) and same_class(usage, ch))):
                add(usage, ch, f"You pass '{param}=': {ch.detail}", "deprecated")

        # removed parameter that the user actually passes as a kwarg
        if usage.kwargs and callable_name in removed_params:
            for param, ch in removed_params[callable_name]:
                if param in usage.kwargs and (ch.api == usage.attr_chain or
                                              (same_package(usage, ch) and same_class(usage, ch))):
                    add(usage, ch, f"You pass '{param}=' but it was removed: {ch.detail}")

        # a new required argument: the call as written no longer works
        npos = positional_count(usage)
        for ch in required_params.get(callable_name, []):
            if ch.param in (usage.kwargs or []):
                continue
            if ch.position is not None and npos > ch.position:
                continue  # passed positionally
            if pick([ch], usage) is ch:
                add(usage, ch, ch.detail)

        # positional argument that must now be passed by keyword
        npos = positional_count(usage)
        for ch in kwonly_params.get(callable_name, []):
            if ch.position is not None and npos > ch.position and pick([ch], usage) is ch:
                add(usage, ch, f"You pass '{ch.param}' positionally: {ch.detail}")

    return risks
