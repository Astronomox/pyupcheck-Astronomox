"""Deprecations a package declares in its own code.

Release notes don't always say what a version deprecates; the code does:

- a function, method or class decorated ``@deprecated(...)``: PEP 702's
  ``warnings.deprecated``, ``typing_extensions.deprecated``, the Deprecated
  package's, scikit-learn's, SQLAlchemy's ``util.deprecated``, matplotlib's
  ``_api.deprecated``;
- a function whose body always raises a deprecation warning before it can
  do anything else: ``warnings.warn(msg, DeprecationWarning)``, a
  ``FutureWarning`` or ``PendingDeprecationWarning``, a package's own
  subclass of one (Django's ``RemovedInDjango60Warning``, Pydantic's
  ``PydanticDeprecatedSince20``), or a helper such as ``warn_deprecated``;
- a parameter the function warns about when it is passed (``if timeout is
  not None: warnings.warn("timeout is deprecated", ...)``), or one a
  decorator renames or deletes (matplotlib's ``rename_parameter``, pandas'
  ``deprecate_kwarg``, SQLAlchemy's ``deprecated_params``);
- a name a module ``__getattr__`` warns about when it serves it.

Each is kept with the package's own message, which usually names the
replacement. Only what the code says for certain counts: a warning raised on
some paths only (``if x: warn(...)``), after an early return, or of another
category doesn't deprecate the whole function, and a parameter counts only
when the warning names it.
"""

from __future__ import annotations

import ast
import re

DEPRECATION_CATEGORIES = frozenset({"DeprecationWarning", "PendingDeprecationWarning", "FutureWarning"})
# a category defined in another package: judged by its name
_CATEGORY_NAME = re.compile(r"Deprecat|^RemovedIn\w*Warning$")
_DECORATOR = re.compile(r"_*deprecated?(?:_\d+|_function|_method|_class|_cls)?", re.IGNORECASE)
_HELPER = re.compile(r"_*(?:warn_?deprecat\w*|deprecat\w*_warn\w*|emit_deprecation\w*|deprecated?)", re.IGNORECASE)
# what a parameter is compared with to see whether the caller passed it
_SENTINEL = re.compile(r"sentinel|default|unset|not_?set|missing|nothing|marker|deprecated|not_?given|not_?provided",
                       re.IGNORECASE)
_MESSAGE_KEYWORDS = ("message", "msg", "reason", "details", "detail", "addendum", "warning")
_MAX_MESSAGE = 300

# (parameter, or None for the whole API; the warning category to check, or
# None when none is needed; the package's message)
Found = tuple[str | None, str | None, str]


def is_category_name(name: str) -> bool:
    """A warning category from another package that is named as a deprecation."""
    return bool(_CATEGORY_NAME.search(name))


def _name(node) -> str | None:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _keyword(call: ast.Call, *names: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg in names), None)


def _text(node, subst: dict[str, str] | None = None) -> str | None:
    """The text of a message: a string, an f-string (an expression shows as
    "…", or as the name it stands for), "a" + "b", "%s" % x, "{}".format(x)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                var = v.value.id if isinstance(v.value, ast.Name) else None
                if subst and var in subst:
                    parts.append(repr(subst[var]) if v.conversion == ord("r") else subst[var])
                else:
                    parts.append("…")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _text(node.left, subst), _text(node.right, subst)
        return a + b if a is not None and b is not None else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        a = _text(node.left, subst)
        return re.sub(r"%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdrfi]", "…", a) if a is not None else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        a = _text(node.func.value, subst)
        return re.sub(r"\{[^{}]*\}", "…", a) if a is not None else None
    return None


def clean(text: str | None) -> str:
    """One line, Sphinx roles reduced to the name (:meth:`.Query.get` ->
    `Query.get`), at most _MAX_MESSAGE characters."""
    if not text:
        return ""
    text = re.sub(r":[a-z]+(?::[a-z]+)?:`[~.]*([^`<]+?)(?:\s*<[^>]*>)?`", r"`\1`", text)
    text = " ".join(text.split())
    return text if len(text) <= _MAX_MESSAGE else text[:_MAX_MESSAGE - 1].rstrip() + "…"


def _call_message(call) -> str:
    """The message a decorator or helper call gives: its longest sentence
    argument, else "use <alternative> instead"."""
    if not isinstance(call, ast.Call):
        return ""
    texts = [_text(a) for a in call.args]
    texts += [_text(k.value) for k in call.keywords if k.arg in _MESSAGE_KEYWORDS]
    sentences = [t for t in texts if t and " " in t.strip()]
    if sentences:
        return clean(max(sentences, key=len))
    alternative = _text(_keyword(call, "alternative"))
    return clean(f"use {alternative} instead") if alternative else ""


def _warning(call: ast.Call, subst: dict[str, str] | None = None) -> tuple[str | None, str] | None:
    """(category to check, message) if the call raises a deprecation warning."""
    f = call.func
    name = _name(f)
    if name is None:
        return None
    if name == "warn":
        if isinstance(f, ast.Attribute) and not (isinstance(f.value, ast.Name)
                                                 and f.value.id in ("warnings", "_warnings")):
            return None  # logger.warn, self.warn: not the warnings module
        message = clean(_text(call.args[0] if call.args else _keyword(call, "message"), subst))
        says = "deprecat" in message.lower()
        category = call.args[1] if len(call.args) > 1 else _keyword(call, "category")
        if category is None:
            # UserWarning; a bare warn() may be another module's (logging's)
            return (None, message) if says and isinstance(f, ast.Attribute) else None
        cat = _name(category)
        if cat is None or says or cat in DEPRECATION_CATEGORIES:
            return (None, message) if says or cat in DEPRECATION_CATEGORIES else None
        return cat, message
    if _HELPER.fullmatch(name):
        return None, _call_message(call)
    return None


def _may_leave(stmt: ast.stmt) -> bool:
    """Can the statement return or raise (outside functions it defines)?"""
    stack: list[ast.AST] = [stmt]
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Return, ast.Raise)):
            return True
        if n is not stmt and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(n))
    return False


def always_warns(body: list[ast.stmt], subst: dict[str, str] | None = None) -> tuple[str | None, str] | None:
    """The deprecation warning statements raise whenever they run: one at
    their top level that nothing before it can skip."""
    for stmt in body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            found = _warning(stmt.value, subst)
            if found is not None:
                return found
        if _may_leave(stmt):
            return None
    return None


def _strings(call: ast.Call) -> list[str | None]:
    return [a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None for a in call.args]


def _renamed(dec: ast.Call) -> list[Found]:
    """matplotlib's ``_api.rename_parameter(since, old, new)``."""
    s = _strings(dec)
    if len(s) >= 3 and s[1] and s[2] and s[1].isidentifier() and s[2].isidentifier():
        return [(s[1], None, f"'{s[1]}' was renamed to '{s[2]}'")]
    return []


def _deleted(dec: ast.Call) -> list[Found]:
    """matplotlib's ``_api.delete_parameter(since, name, ...)``."""
    s = _strings(dec)
    if len(s) >= 2 and s[1] and s[1].isidentifier():
        return [(s[1], None, clean(f"'{s[1]}' is deprecated and will be removed. "
                                   + (_text(_keyword(dec, "addendum")) or "")))]
    return []


def _kwarg(dec: ast.Call) -> list[Found]:
    """pandas' ``deprecate_kwarg(old_arg_name, new_arg_name, ...)``."""
    old = _text(dec.args[0] if dec.args else _keyword(dec, "old_arg_name"))
    new = _text(dec.args[1] if len(dec.args) > 1 else _keyword(dec, "new_arg_name"))
    if old and old.isidentifier():
        return [(old, None, f"'{old}' was renamed to '{new}'" if new and new.isidentifier()
                 else f"'{old}' is deprecated")]
    return []


def _params(dec: ast.Call) -> list[Found]:
    """SQLAlchemy's ``util.deprecated_params(name=(version, message), ...)``."""
    return [(k.arg, None, clean(_text(k.value.elts[1])))
            for k in dec.keywords
            if k.arg and isinstance(k.value, ast.Tuple) and len(k.value.elts) >= 2]


_PARAM_DECORATORS = {"rename_parameter": _renamed, "delete_parameter": _deleted,
                     "deprecate_kwarg": _kwarg, "deprecated_params": _params}


def _kwargs_key(value, kwargs: str | None) -> str | None:
    """"name" of ``kwargs.pop("name", ...)`` or ``kwargs.get("name")``."""
    if (kwargs and isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
            and value.func.attr in ("pop", "get") and isinstance(value.func.value, ast.Name)
            and value.func.value.id == kwargs and value.args
            and isinstance(value.args[0], ast.Constant) and isinstance(value.args[0].value, str)
            and value.args[0].value.isidentifier()):
        return value.args[0].value
    return None


def _passed(test, params: list[str], kwargs: str | None, aliases: dict[str, str]) -> str | None:
    """The parameter a test checks the caller passed: ``p is not None``, ``p
    is not _SENTINEL``, ``p != "deprecated"``, ``"p" in kwargs``,
    ``kwargs.get("p") is not None``. A test of its value (``if p:``) is not one."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return None
    op, left, right = test.ops[0], test.left, test.comparators[0]
    if isinstance(op, ast.In):
        if isinstance(left, ast.Constant) and isinstance(left.value, str) and left.value.isidentifier() \
                and isinstance(right, ast.Name) and kwargs and right.id == kwargs:
            return left.value
        return None
    if not isinstance(op, (ast.IsNot, ast.NotEq)):
        return None
    if isinstance(left, ast.Name):
        name = aliases.get(left.id) or (left.id if left.id in params else None)
    else:
        name = _kwargs_key(left, kwargs)
    if name is None:
        return None
    if isinstance(right, ast.Constant):
        if (right.value is None and isinstance(op, ast.IsNot)) or right.value == "deprecated":
            return name
        return None
    sentinel = _name(right)
    return name if isinstance(op, ast.IsNot) and sentinel and _SENTINEL.search(sentinel) else None


def _param_warnings(node, params: list[str]) -> list[Found]:
    kwargs = node.args.kwarg.arg if node.args.kwarg else None
    aliases: dict[str, str] = {}
    found: list[Found] = []
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            key = _kwargs_key(stmt.value, kwargs)
            if key:
                aliases[stmt.targets[0].id] = key
        elif isinstance(stmt, ast.If):
            param = _passed(stmt.test, params, kwargs, aliases)
            if param is None:
                continue
            warned = always_warns(stmt.body)
            # the warning names the parameter: it is the one deprecated
            if warned is not None and re.search(rf"(?<![\w]){re.escape(param)}(?!\w)", warned[1]):
                found.append((param, warned[0], warned[1]))
    return found


def of_function(node, params: list[str]) -> list[Found]:
    """What a function's own code deprecates: itself, or its parameters."""
    names = [_name(d) for d in node.decorator_list]
    if "overload" in names or any(isinstance(d, ast.Attribute) and d.attr in ("setter", "deleter")
                                  for d in node.decorator_list):
        return []  # one variant of the function, or of a property: not all of it
    found: list[Found] = []
    for dec, name in zip(node.decorator_list, names, strict=True):
        if name and _DECORATOR.fullmatch(name):
            found.append((None, None, _call_message(dec)))
        elif name in _PARAM_DECORATORS and isinstance(dec, ast.Call):
            found.extend(_PARAM_DECORATORS[name](dec))
    # a package's own warning helper (warn_deprecated) always warns: it is
    # how the package deprecates things, not a deprecated thing itself
    helper = _HELPER.fullmatch(node.name) or "warn" in node.name.lower()
    warned = None if helper else always_warns(node.body)
    if warned is not None and not any(p is None for p, _, _ in found):
        found.append((None, warned[0], warned[1]))
    dunder = node.name.startswith("__") and node.name.endswith("__")
    if not dunder or node.name in ("__init__", "__new__", "__call__"):
        # a descriptor's __get__(self, instance, owner) isn't called with arguments
        found.extend(_param_warnings(node, params))
    return found


def of_class(node: ast.ClassDef) -> str | None:
    """The message of a class's own ``@deprecated`` decorator, if it has one."""
    for dec in node.decorator_list:
        name = _name(dec)
        if name and _DECORATOR.fullmatch(name):
            return _call_message(dec)
    return None


def _names_in(node) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return []


def of_getattr(node) -> tuple[dict[str, tuple[str | None, str]], dict[str, tuple[list[ast.stmt], str]]]:
    """Names a module ``__getattr__(name)`` always warns about when serving
    them: {name: (category, message)}; and, for module-level collections it
    tests ``name in`` (whose names are known once the whole module is read),
    {collection: (the branch, the parameter)} for ``of_branch``."""
    if not node.args.args:
        return {}, {}
    param = node.args.args[0].arg
    names: dict[str, tuple[str | None, str]] = {}
    refs: dict[str, tuple[list[ast.stmt], str]] = {}
    for sub in ast.walk(node):
        if not (isinstance(sub, ast.If) and isinstance(sub.test, ast.Compare) and len(sub.test.ops) == 1
                and isinstance(sub.test.left, ast.Name) and sub.test.left.id == param
                and isinstance(sub.test.ops[0], (ast.Eq, ast.In))):
            continue
        comp = sub.test.comparators[0]
        literal = _names_in(comp)
        for n in literal:
            warned = always_warns(sub.body, {param: n})
            if warned is not None:
                names[n] = warned
        if not literal and isinstance(comp, ast.Name) and always_warns(sub.body) is not None:
            refs[comp.id] = (sub.body, param)
    return names, refs


def of_branch(branch: tuple[list[ast.stmt], str], name: str) -> tuple[str | None, str] | None:
    """The warning a ``__getattr__`` branch raises for ``name``, its message
    naming it."""
    body, param = branch
    return always_warns(body, {param: name})
