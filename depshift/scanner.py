"""Scan Python files for all usages of a given package."""

import ast
import functools
import hashlib
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass


@dataclass
class Usage:
    """A single usage of a package in a file."""
    file: str
    line: int
    code: str
    attr_chain: str  # e.g. "requests.get" or "requests.packages.urllib3"
    usage_type: str  # "import", "function_call", "attribute_access", "submodule"
    call_args: list[str] | None = None  # positional arg count marker + keyword names
    kwargs: list[str] | None = None  # keyword argument names used in a call
    col: int | None = None  # column (UTF-8 byte offset) of the node, for rewriting
    # notebooks: the cell number and the line within it; line is the .ipynb
    # file's line holding that source line, so file:line points at it
    cell: int | None = None
    cell_line: int | None = None


# statements live only in these lists (a module's or block's body, an except
# clause's, a match case's); expressions never hold statements. Each node
# type's fields are taken in its own order, so a walk over statements alone
# meets them in the order ast.walk does.
_STATEMENT_LISTS = {"body", "orelse", "finalbody", "handlers", "cases"}
_statement_fields: dict[type, tuple[str, ...]] = {}


def _statement_children(node: ast.AST) -> list:
    fields = _statement_fields.get(type(node))
    if fields is None:
        fields = _statement_fields[type(node)] = tuple(
            f for f in type(node)._fields if f in _STATEMENT_LISTS)
    children: list = []
    for name in fields:
        value = getattr(node, name, None)
        if isinstance(value, list):  # a lambda's or IfExp's body is an expression
            children.extend(value)
    return children


class _Outline:
    """What :meth:`PackageVisitor.prepare` looks at, found in one walk over a
    module's statements and shared by every name the module is scanned for:
    its imports, each function's assignments and returns, and each class's
    assignments. Each list is in the order ``ast.walk`` gives (a walk that
    visits a function or class finds its statements in the same order)."""

    def __init__(self, tree: ast.AST):
        self.imports: list[ast.Import | ast.ImportFrom] = []
        self.functions: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, list[ast.Assign], list[ast.Return]]] = []
        self.classes: list[tuple[ast.ClassDef, list[ast.Assign | ast.AnnAssign]]] = []
        todo: deque = deque([(tree, ())])
        while todo:
            node, scopes = todo.popleft()  # scopes: the functions and classes around it
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.imports.append(node)
            elif isinstance(node, ast.Assign):
                for scope in scopes:
                    scope[1].append(node)
            elif isinstance(node, ast.AnnAssign):
                for scope in scopes:
                    if len(scope) == 2:  # a class
                        scope[1].append(node)
            elif isinstance(node, ast.Return):
                if node.value is not None:
                    for scope in scopes:
                        if len(scope) == 3:  # a function
                            scope[2].append(node)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function: tuple = (node, [], [])
                self.functions.append(function)
                scopes = (*scopes, function)
            elif isinstance(node, ast.ClassDef):
                cls: tuple = (node, [])
                self.classes.append(cls)
                scopes = (*scopes, cls)
            todo.extend((child, scopes) for child in _statement_children(node))


# nodes without children the visitor never looks at: Load/Store contexts,
# operators and constants. Skipping them saves a third of the visits.
_LEAVES = frozenset({c for base in (ast.expr_context, ast.boolop, ast.operator, ast.unaryop, ast.cmpop)
                     for c in base.__subclasses__()} | {ast.Constant})


class PackageVisitor(ast.NodeVisitor):
    """Walk an AST and collect every reference to the target package."""

    # ast.NodeVisitor's visit and generic_visit, faster: the method for each
    # node type is looked up once per visitor, and leaves are not visited
    def visit(self, node):
        method = self._methods.get(type(node))
        if method is None:
            method = self._methods[type(node)] = getattr(self, f"visit_{type(node).__name__}", self.generic_visit)
        return method(node)

    def generic_visit(self, node):
        for name in node._fields:
            value = getattr(node, name, None)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST) and type(item) not in _LEAVES:
                        self.visit(item)
            elif isinstance(value, ast.AST) and type(value) not in _LEAVES:
                self.visit(value)

    def __init__(self, package_name: str, source_lines: list[str], filepath: str,
                 project_objects: dict[str, str] | None = None):
        self._methods: dict[type, Callable[[ast.AST], object]] = {}
        self.package = package_name
        # module-level names this module gets from elsewhere in the project
        # (``from .extensions import db``) and the third-party object each holds
        self.project_objects = project_objects or {}
        self.lines = source_lines
        self.filepath = filepath
        self.usages: list[Usage] = []
        self.aliases: dict[str, str] = {}  # alias -> real dotted name
        self.from_imports: dict[str, str] = {}  # local name -> full dotted name
        # variable -> package class it holds an instance of, e.g. s -> requests.Session
        self.instances: dict[str, str] = {}
        self._call_funcs: set[int] = set()  # Name nodes already recorded as calls
        # light inference, filled by prepare() before the walk
        self.func_returns: dict[str, str] = {}             # user function -> package class it returns
        self.attr_types: dict[tuple, str] = {}             # (user class, attr) -> package class
        self._class_stack: list[str] = []

    # ── pre-pass: what user functions return, what classes keep on self ──────

    def prepare(self, tree, outline: "_Outline | None" = None):
        """Learn imports, user function return types and ``self.x`` attribute
        types before the main walk, so ``engine = get_engine()`` and
        ``self.engine.execute()`` resolve to the package API."""
        outline = outline or _Outline(tree)
        for node in outline.imports:
            if isinstance(node, ast.Import):
                for a in node.names:
                    if self._is_package_ref(a.name) or self.package.startswith(f"{a.name}."):
                        if a.asname:
                            self.aliases[a.asname] = a.name
                        else:
                            first = a.name.split(".")[0]
                            self.aliases[first] = first
            elif not node.level:
                module = node.module or ""
                for a in node.names:
                    full = f"{module}.{a.name}"
                    if a.name != "*" and (self._is_package_ref(module) or self._is_package_ref(full)):
                        self.from_imports[a.asname or a.name] = full

        for local, made_by in self.project_objects.items():
            if local in self.aliases or local in self.from_imports:
                continue
            if self._is_package_ref(made_by):
                self.instances.setdefault(local, made_by)  # db -> flask_sqlalchemy.SQLAlchemy
            elif _proxied(made_by) == self.package:
                self.aliases.setdefault(local, self.package)  # db.Column -> sqlalchemy.Column

        for _ in range(3):  # helpers that call helpers
            learned = len(self.func_returns), len(self.attr_types)
            for fn, assigns, returns in outline.functions:
                if fn.name in self.func_returns:
                    continue
                cls = self._annotation_class(fn.returns) or self._returned_class(assigns, returns)
                if cls:
                    self.func_returns[fn.name] = cls
            for c, items in outline.classes:
                for item in items:
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        cls = self._annotation_class(item.annotation)
                        if cls:
                            self.attr_types.setdefault((c.name, item.target.id), cls)
                    targets: list[ast.expr] = item.targets if isinstance(item, ast.Assign) else [item.target]
                    value: ast.expr | None = item.value
                    for t in targets:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) \
                                and t.value.id == "self":
                            cls = (self._annotation_class(item.annotation) if isinstance(item, ast.AnnAssign)
                                   else None) or (self._class_of(value) if value is not None else None)
                            if cls:
                                self.attr_types.setdefault((c.name, t.attr), cls)
            if (len(self.func_returns), len(self.attr_types)) == learned:
                break  # a pass that learns nothing: the next ones wouldn't either

    def _returned_class(self, assigns, returns) -> str | None:
        local: dict[str, str] = {}
        for node in assigns:
            cls = self._class_of(node.value)
            for t in node.targets:
                if isinstance(t, ast.Name) and cls:
                    local[t.id] = cls
        for node in returns:
            if isinstance(node.value, ast.Name) and node.value.id in local:
                return local[node.value.id]
            cls = self._class_of(node.value)
            if cls:
                return cls
        return None

    def visit_ClassDef(self, node: ast.ClassDef):
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()

    # ── light type tracking ──────────────────────────────────────────────────

    def _class_of(self, value) -> str | None:
        """Package class an expression evaluates to an instance of, if obvious."""
        if isinstance(value, ast.Call):
            if isinstance(value.func, ast.Name) and value.func.id in self.func_returns:
                return self.func_returns[value.func.id]  # engine = get_engine()
            if isinstance(value.func, ast.Attribute) and isinstance(value.func.value, ast.Name) \
                    and value.func.value.id == "self" and value.func.attr in self.func_returns:
                return self.func_returns[value.func.attr]  # self.make_engine()
            chain = self._resolve_attr_chain(value.func)
            if chain and self._is_package_ref(chain):
                return chain
        if isinstance(value, ast.Await):
            return self._class_of(value.value)
        return None

    def _annotation_class(self, ann) -> str | None:
        if ann is None:
            return None
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(ann, ast.Subscript):  # Optional[pkg.X]
            return self._annotation_class(ann.slice)
        if isinstance(ann, ast.BinOp):  # pkg.X | None
            return self._annotation_class(ann.left) or self._annotation_class(ann.right)
        chain = self._resolve_attr_chain(ann)
        if chain and self._is_package_ref(chain):
            return chain
        return None

    def _bind(self, target, cls: str | None):
        if isinstance(target, ast.Name):
            if cls:
                self.instances[target.id] = cls
            else:
                self.instances.pop(target.id, None)

    def visit_Assign(self, node: ast.Assign):
        self.generic_visit(node)
        cls = self._class_of(node.value)
        for t in node.targets:
            self._bind(t, cls)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        self.generic_visit(node)
        self._bind(node.target, self._annotation_class(node.annotation) or
                   (self._class_of(node.value) if node.value else None))

    def visit_With(self, node):
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._bind(item.optional_vars, self._class_of(item.context_expr))
        for stmt in node.body:
            self.visit(stmt)

    visit_AsyncWith = visit_With

    def visit_FunctionDef(self, node):
        saved = dict(self.instances)
        args = node.args
        for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            self._bind(ast.Name(id=a.arg), self._annotation_class(a.annotation))
        self.generic_visit(node)
        self.instances = saved  # parameters are local to the function

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            if self._is_package_ref(alias.name) or self.package.startswith(f"{alias.name}."):
                if alias.asname:
                    self.aliases[alias.asname] = alias.name
                else:
                    # `import a.b.c` binds the name `a`
                    first = alias.name.split(".")[0]
                    self.aliases[first] = first
                if not self._is_package_ref(alias.name):
                    continue  # parent of a namespace package, e.g. `import google`
                self.usages.append(Usage(
                    file=self.filepath,
                    line=node.lineno, col=node.col_offset,
                    code=self.lines[node.lineno - 1].strip(),
                    attr_chain=alias.name,
                    usage_type="import",
                ))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        if node.level:
            return  # relative imports never refer to a third-party package
        for alias in node.names:
            if alias.name == "*":
                if self._is_package_ref(module):
                    self.usages.append(Usage(
                        file=self.filepath, line=node.lineno, col=node.col_offset,
                        code=self.lines[node.lineno - 1].strip(),
                        attr_chain=module, usage_type="import",
                    ))
                continue
            full = f"{module}.{alias.name}"
            # `from google import protobuf` for package "google.protobuf"
            if self._is_package_ref(module) or self._is_package_ref(full):
                local = alias.asname or alias.name
                self.from_imports[local] = full
                self.usages.append(Usage(
                    file=self.filepath,
                    line=node.lineno, col=node.col_offset,
                    code=self.lines[node.lineno - 1].strip(),
                    attr_chain=full,
                    usage_type="import",
                ))
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        root: ast.expr = node
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name):
            self._call_funcs.add(id(root))  # part of a longer chain, recorded there
        chain = self._resolve_attr_chain(node)
        if chain and self._is_package_ref(chain):
            self.usages.append(Usage(
                file=self.filepath,
                line=node.lineno, col=node.col_offset,
                code=self.lines[node.lineno - 1].strip(),
                attr_chain=chain,
                usage_type="attribute_access",
            ))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name):
        """A from-imported name used on its own: a base class, an argument,
        a decorator, a value (``class S(BaseSettings)``, ``f(Markup)``)."""
        if not isinstance(node.ctx, ast.Load) or id(node) in self._call_funcs:
            return
        full = self.from_imports.get(node.id)
        if full and self._is_package_ref(full):
            self.usages.append(Usage(
                file=self.filepath, line=node.lineno, col=node.col_offset,
                code=self.lines[node.lineno - 1].strip(),
                attr_chain=full, usage_type="attribute_access",
            ))

    def visit_Call(self, node: ast.Call):
        self._call_funcs.add(id(node.func))
        chain = self._resolve_attr_chain(node.func)
        if chain and self._is_package_ref(chain):
            kwargs = [kw.arg for kw in node.keywords if kw.arg]
            self.usages.append(Usage(
                file=self.filepath,
                line=node.lineno, col=node.col_offset,
                code=self.lines[node.lineno - 1].strip(),
                attr_chain=chain,
                usage_type="function_call",
                call_args=[f"pos:{len(node.args)}"],
                kwargs=kwargs,
            ))

        # getattr(np, "float_") reads np.float_. With a default
        # (getattr(np, "float_", np.float64)) it is a compatibility shim that
        # survives the name going away, so it isn't a use; nor is a name only
        # known at run time
        func = node.func
        if isinstance(func, ast.Name) and func.id == "getattr" and len(node.args) == 2 \
                and not node.keywords:
            obj, name = node.args
            if isinstance(name, ast.Constant) and isinstance(name.value, str) \
                    and name.value.isidentifier():
                base = self._resolve_attr_chain(obj) if isinstance(obj, (ast.Name, ast.Attribute)) else None
                if base and self._is_package_ref(base):
                    self.usages.append(Usage(
                        file=self.filepath,
                        line=node.lineno, col=node.col_offset,
                        code=self.lines[node.lineno - 1].strip(),
                        attr_chain=f"{base}.{name.value}",
                        usage_type="dynamic_attribute",
                    ))

        # detect dynamic imports: importlib.import_module("pkg"), __import__("pkg")
        is_import_module = (
            isinstance(func, ast.Attribute) and func.attr == "import_module"
        ) or (
            isinstance(func, ast.Name) and func.id == "__import__"
        )
        if is_import_module and node.args:
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                mod = first_arg.value
                if mod == self.package or mod.startswith(f"{self.package}."):
                    self.usages.append(Usage(
                        file=self.filepath,
                        line=node.lineno, col=node.col_offset,
                        code=self.lines[node.lineno - 1].strip(),
                        attr_chain=mod,
                        usage_type="dynamic_import",
                    ))

        self.generic_visit(node)

    def _resolve_attr_chain(self, node) -> str | None:
        """Turn a nested Attribute node into a dotted string."""
        parts = []
        current = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Call) and parts:
            # method on a call result: get_engine().execute, pd.DataFrame(...).append
            base = self._class_of(current)
            if base:
                parts.reverse()
                return f"{base}.{'.'.join(parts)}"
            return None
        if isinstance(current, ast.Name) and current.id == "self" and len(parts) >= 2 \
                and self._class_stack:
            # self.engine.execute -> sqlalchemy.create_engine.execute
            parts.reverse()
            cls = self.attr_types.get((self._class_stack[-1], parts[0]))
            if cls:
                return f"{cls}.{'.'.join(parts[1:])}"
            return None
        if isinstance(current, ast.Name):
            parts.append(current.id)
            parts.reverse()
            name = parts[0]
            rest = ".".join(parts[1:])
            # resolve aliases
            if name in self.aliases:
                return f"{self.aliases[name]}.{rest}" if rest else self.aliases[name]
            if name in self.from_imports:
                return f"{self.from_imports[name]}.{rest}" if rest else self.from_imports[name]
            if name in self.instances and rest:
                # method/attribute on an instance: s.get -> requests.Session.get
                return f"{self.instances[name]}.{rest}"
            if name == self.package:
                return ".".join(parts)
        return None

    def _is_package_ref(self, chain: str) -> bool:
        return chain == self.package or chain.startswith(f"{self.package}.")


PackageNames = str | Iterable[str]


def _as_names(package_name: PackageNames) -> list[str]:
    if isinstance(package_name, str):
        return [package_name]
    return [n for n in package_name if n]


# objects that hand out another package's names as their own attributes:
# Flask-SQLAlchemy's ``db`` gives ``db.Column``, ``db.String``, ``db.Binary``...
# straight from SQLAlchemy, so those uses are SQLAlchemy's
PROXIES = {
    "flask_sqlalchemy.SQLAlchemy": "sqlalchemy",
    "flask_sqlalchemy.extension.SQLAlchemy": "sqlalchemy",
}


def _proxied(made_by: str) -> str | None:
    return PROXIES.get(made_by)


def _module_name(directory: str, path: str) -> str:
    rel = os.path.relpath(path, directory)[:-3].replace(os.sep, ".")
    return rel[: -len(".__init__")] if rel.endswith(".__init__") else rel


def _absolute(module: str, is_package: bool, level: int, target: str | None) -> str:
    """``from ..x import y`` inside ``module``, as an absolute module name."""
    parts = module.split(".") if is_package else module.split(".")[:-1]
    if level > 1:
        parts = parts[: len(parts) - (level - 1)] if level - 1 <= len(parts) else []
    return ".".join([*parts, target] if target else parts)


def _made_by(made_by: str, names: Iterable[str]) -> bool:
    """Whether an object a third-party call made belongs to one of ``names``,
    itself or through a proxy (Flask-SQLAlchemy's ``db`` for SQLAlchemy)."""
    return any(made_by == n or made_by.startswith(f"{n}.") or _proxied(made_by) == n for n in names)


def _module_facts(tree: ast.Module, mod: str, is_pkg: bool, tops: set[str]):
    """A module's top-level names that hold an object a third-party call
    made (``db = SQLAlchemy()``), and the names it imports from the project."""
    names: dict[str, str] = {}  # local -> third-party dotted name
    objects: dict[str, str] = {}
    imported: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] not in tops:
                    names[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            src = _absolute(mod, is_pkg, node.level, node.module) if node.level else (node.module or "")
            for a in node.names:
                if a.name == "*":
                    continue
                local = a.asname or a.name
                if node.level or src.split(".")[0] in tops:
                    imported[local] = (src, a.name)
                else:
                    names[local] = f"{src}.{a.name}"
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
            chain = _dotted(node.value.func)
            if chain:
                head, _, rest = chain.partition(".")
                if head in names:
                    made_by = f"{names[head]}.{rest}" if rest else names[head]
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for t in targets:
                        if isinstance(t, ast.Name):
                            objects[t.id] = made_by
    return objects, imported


def _import_nodes(tree: ast.AST):
    """Every import statement in a module, at any depth (imports are
    statements, so only statements are walked)."""
    todo: deque = deque([tree])
    while todo:
        node = todo.popleft()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        todo.extend(_statement_children(node))


@dataclass
class _Index:
    """What the project's modules hold, from one parse of each: the objects
    of :func:`project_objects` and the imports of :func:`imported_top_modules`."""
    objects: dict[str, dict[str, str]]
    imported: set[str]


def _build_index(directory: str, files: "_Files") -> _Index:
    modules = {_module_name(directory, f): f for f in files.paths if f.endswith(".py")}
    module_of = {f: m for m, f in modules.items()}
    tops = {m.split(".")[0] for m in modules}
    facts: dict[str, tuple[dict[str, str], dict[str, tuple[str, str]]]] = {}
    imported: set[str] = set()
    for path in files.paths:
        try:
            tree = ast.parse(files.read(path, "replace"))
        except (SyntaxError, ValueError, OSError, RecursionError, MemoryError):
            continue
        for node in _import_nodes(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif not node.level and node.module:
                mods = [node.module]
            else:
                continue
            for m in mods:
                parts = m.split(".")
                imported.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
        mod = module_of.get(path)
        if mod is not None:
            facts[mod] = _module_facts(tree, mod, path.endswith("__init__.py"), tops)
    made: dict[str, dict[str, str]] = {}
    internal: dict[str, dict[str, tuple[str, str]]] = {}
    for mod in modules:
        if mod in facts:
            made[mod], internal[mod] = facts[mod]
    for _ in range(6):  # objects re-exported through several modules
        changed = False
        for mod, imports in internal.items():
            for local, (src, name) in imports.items():
                obj = made.get(src, {}).get(name)
                if obj and made[mod].get(local) != obj:
                    made[mod][local] = obj
                    changed = True
        if not changed:
            break
    return _Index({m: o for m, o in made.items() if o}, imported)


def project_objects(directory: str, exclude_dirs: set[str] | None = None) -> dict[str, dict[str, str]]:
    """For each module of the project: its module-level names that hold an
    object a third-party call made (``db = SQLAlchemy()``), including the
    ones it imports from other project modules (``from .extensions import
    db``), as {module: {name: "flask_sqlalchemy.SQLAlchemy"}}."""
    excludes = DEFAULT_EXCLUDES | set(exclude_dirs or ())
    return {m: dict(o) for m, o in _project_index(directory, excludes).objects.items()}


def imported_top_modules(directory: str, exclude_dirs: set[str] | None = None) -> set[str]:
    """Top-level names of every absolute import in the project (``import a.b``
    and ``from a.b import c`` both give ``a``), plus dotted prefixes so
    namespace packages (``google.protobuf``) can be matched too."""
    excludes = DEFAULT_EXCLUDES | set(exclude_dirs or ())
    return set(_project_index(directory, excludes).imported)


def _dotted(node) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


# ── skipping what can't use the package ──────────────────────────────────────
#
# Every usage the visitor reports starts at an import naming the package, the
# package's bare name, a dynamic import (importlib.import_module, __import__)
# or an object a project module made with it (``from .extensions import db``).
# A module whose text has none of these can't use the package, so it is
# skipped without being parsed: most files of a large project, for most
# packages. Python reads identifiers NFKC-normalised (``ｄｊａｎｇｏ`` is
# ``django``), so text that isn't ASCII is searched normalised too.

_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


@functools.lru_cache(maxsize=256)
def _mention(tops: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, tops)) + r")(?!\w)")


def _tops(names: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({n.split(".")[0] for n in names}))


def _texts(text: str) -> list[str]:
    return [text] if text.isascii() else [text, unicodedata.normalize("NFKC", text)]


def _may_use(source: str, names: list[str], objects: dict[str, str] | None) -> bool:
    """Whether a module could use one of ``names`` (see above)."""
    if not names:
        return False
    if objects and any(_made_by(made_by, names) for made_by in objects.values()):
        return True
    tops = _tops(names)
    for text in _texts(source):
        if "import_module" in text or "__import__" in text:
            return True
        # a plain substring search is many times faster than the regex, which
        # then only runs on the files that hold the name somewhere
        if any(top in text for top in tops) and _mention(tops).search(text):
            return True
    return False


def _notebook_may_use(text: str, names: list[str]) -> bool:
    """The same for a notebook's JSON text, before it is loaded. In JSON a
    name can follow an escape (``"\\tdjango"``), so names are found as plain
    substrings; and JSON can spell any character as ``\\uXXXX``, so a
    notebook with such an escape for a letter is loaded to be sure."""
    if not names:
        return False
    tops = _tops(names)
    for t in _texts(text):
        if any(top in t for top in tops) or "import_module" in t or "__import__" in t:
            return True
    for m in _JSON_ESCAPE.finditer(text):
        ch = chr(int(m.group(1), 16))
        if ch.isalnum() or ch == "_" or "\ud800" <= ch <= "\udfff":
            return True
    return False


def scan_file(filepath: str, package_name: PackageNames, project_objects: dict[str, str] | None = None,
              source: str | None = None) -> list[Usage]:
    """Scan a single Python file for usages of package_name.

    package_name may be one import name or several (e.g. ``["attr", "attrs"]``).
    ``source`` is the file's text, when it has been read already.
    """
    names = _as_names(package_name)
    try:
        if source is None:
            with open(filepath, encoding="utf-8", errors="ignore") as f:
                source = f.read()
        if not _may_use(source, names, project_objects):
            return []
        lines = source.splitlines()
        tree = ast.parse(source, filename=filepath)
    except (SyntaxError, UnicodeDecodeError, ValueError, OSError):
        return []

    outline = _Outline(tree)
    found: list[Usage] = []
    for name in names:
        visitor = PackageVisitor(name, lines, filepath, project_objects)
        visitor.prepare(tree, outline)
        visitor.visit(tree)
        found.extend(visitor.usages)

    # dedupe by (file, line, attr_chain)
    seen: set[tuple] = set()
    deduped: list[Usage] = []
    for u in found:
        key = (u.file, u.line, u.attr_chain)
        if key not in seen:
            seen.add(key)
            deduped.append(u)
    return deduped


def scan_notebook(filepath: str, package_name: PackageNames, text: str | None = None) -> list[Usage]:
    """Scan a Jupyter notebook's code cells for usages of package_name.

    The cells are scanned as one module, as they run, so a name imported in
    one cell is followed into the others. Each usage has its ``cell`` and
    ``cell_line``; its ``line`` is the line of the .ipynb file. ``text`` is
    the notebook's JSON, when it has been read already."""
    from depshift import notebook
    names = _as_names(package_name)
    if text is None:
        try:
            with open(filepath, encoding="utf-8") as f:
                text = f.read()
        except (OSError, ValueError):
            return []
    if not _notebook_may_use(text, names):
        return []
    nb = notebook.load(filepath, text)
    if nb is None:
        return []
    try:
        tree = ast.parse(nb.source)
    except (SyntaxError, ValueError):
        return []
    lines = nb.source.splitlines()
    outline = _Outline(tree)
    usages: list[Usage] = []
    seen: set[tuple] = set()
    for name in names:
        visitor = PackageVisitor(name, lines, filepath)
        visitor.prepare(tree, outline)
        visitor.visit(tree)
        for u in visitor.usages:
            key = (u.line, u.attr_chain)
            if key in seen:
                continue
            seen.add(key)
            u.cell, u.cell_line = nb.locate(u.line)
            u.line = nb.file_line(u.cell, u.cell_line)
            u.code = f"[cell {u.cell}] {u.code}"
            usages.append(u)
    return usages


# ── remembering results while the files are unchanged ────────────────────────
#
# check-all scans the project once per dependency, fix scans it again for each
# version it tries, and the ui scans it for "where used" and migrate. What all
# of these need from the whole project (its objects and imports) is computed
# once, and a scan's result is reused while the project's files are unchanged.

_RECENT_NS = 3_000_000_000  # a file changed this recently may change again unseen
_KEEP_PROJECTS = 4
_KEEP_USAGES = 100_000  # in all remembered scans (django in saleor: 25,000)


def _stat(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino


def _digest(text: str) -> bytes:
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest()


@dataclass(frozen=True)
class _Snapshot:
    """How a project's files were when a result was computed from them."""
    fingerprint: bytes  # of every path and its stat
    digests: tuple[tuple[str, str, bytes], ...]  # (path, errors, hash) of recently changed files


class _Files:
    """A project's source files as found now.

    A result computed from them can be reused while no file is added or
    removed and no file's stat (mtime, ctime, size, inode) changes. A file
    changed in the last few seconds could change again without its stat
    changing (within the clock's granularity, at the same size), so each of
    those is hashed as it is read, and the hash is checked before reuse."""

    def __init__(self, paths: list[str], stats: tuple | None = None, taken: int | None = None):
        self.paths = paths
        self.taken = time.time_ns() if taken is None else taken
        self.stats = tuple(_stat(p) for p in paths) if stats is None else stats
        cutoff = self.taken - _RECENT_NS
        self.recent = {p for p, st in zip(paths, self.stats, strict=True) if st is None or max(st[0], st[1]) >= cutoff}
        self.digests: dict[tuple[str, str], bytes] = {}
        self._fingerprint: bytes | None = None

    def only(self, suffixes: tuple[str, ...]) -> "_Files":
        keep = [i for i, p in enumerate(self.paths) if p.endswith(suffixes)]
        return _Files([self.paths[i] for i in keep], tuple(self.stats[i] for i in keep), self.taken)

    @property
    def fingerprint(self) -> bytes:
        if self._fingerprint is None:
            self._fingerprint = _digest(repr((self.paths, self.stats)))
        return self._fingerprint

    def read(self, path: str, errors: str) -> str:
        with open(path, encoding="utf-8", errors=errors) as f:
            text = f.read()
        if path in self.recent:
            self.digests[(path, errors)] = _digest(text)
        return text

    def snapshot(self) -> _Snapshot | None:
        """What to keep with a result computed from these files; None if the
        result can't be reused (a recently changed file wasn't read)."""
        if not self.recent <= {path for path, _ in self.digests}:
            return None
        return _Snapshot(self.fingerprint, tuple((p, e, d) for (p, e), d in self.digests.items()))

    def unchanged_since(self, snapshot: _Snapshot) -> bool:
        if self.fingerprint != snapshot.fingerprint:
            return False
        for path, errors, digest in snapshot.digests:
            try:
                with open(path, encoding="utf-8", errors=errors) as f:
                    if _digest(f.read()) != digest:
                        return False
            except (OSError, ValueError):
                return False
        return True


_index_memo: "OrderedDict[tuple, tuple[_Snapshot, _Index]]" = OrderedDict()
_index_lock = threading.Lock()
# scans take turns. Scanning is Python work that holds the GIL, between
# thousands of stat and read calls that release it: scans running together
# in check-all's threads wait for each other at every call (up to the GIL's
# 5 ms switch interval each), which made 8 threads 3x slower in all than one
# scan after another. Threads fetching changelogs carry on meanwhile.
_one_scan_at_a_time = threading.Lock()
_scan_memo: "OrderedDict[tuple, tuple[_Snapshot, list[Usage]]]" = OrderedDict()
_scan_lock = threading.Lock()


def clear_memo() -> None:
    """Forget every remembered result (they are only ever reused for
    unchanged files; this is for tests)."""
    with _index_lock:
        _index_memo.clear()
    with _scan_lock:
        _scan_memo.clear()


def _project_index(directory: str, excludes: set[str], files: _Files | None = None) -> _Index:
    if files is None:
        files = _Files(list(_source_files(directory, excludes, include_notebooks=False)))
    key = (os.path.abspath(directory), frozenset(excludes))
    with _index_lock:  # one build at a time: other threads wait for it rather than repeat it
        kept = _index_memo.get(key)
        if kept is not None and files.unchanged_since(kept[0]):
            _index_memo.move_to_end(key)
            return kept[1]
        index = _build_index(directory, files)
        snapshot = files.snapshot()
        if snapshot is not None:
            _index_memo[key] = (snapshot, index)
            _index_memo.move_to_end(key)
            while len(_index_memo) > _KEEP_PROJECTS:
                _index_memo.popitem(last=False)
        return index


def _copy(u: Usage) -> Usage:
    c = object.__new__(Usage)
    c.__dict__.update(u.__dict__)
    if c.call_args is not None:
        c.call_args = list(c.call_args)
    if c.kwargs is not None:
        c.kwargs = list(c.kwargs)
    return c


def scan_directory(directory: str, package_name: PackageNames, exclude_dirs: set[str] | None = None,
                   include_notebooks: bool = True) -> list[Usage]:
    """Recursively scan a directory for usages of package_name."""
    with _one_scan_at_a_time:
        return _scan_directory(directory, package_name, exclude_dirs, include_notebooks)


def _scan_directory(directory: str, package_name: PackageNames, exclude_dirs: set[str] | None,
                    include_notebooks: bool) -> list[Usage]:
    excludes = DEFAULT_EXCLUDES | set(exclude_dirs or ())
    names = _as_names(package_name)
    files = _Files(list(_source_files(directory, excludes, include_notebooks)))
    key = (os.path.abspath(directory), tuple(names), frozenset(excludes), include_notebooks)
    with _scan_lock:
        kept = _scan_memo.get(key)
    if kept is not None and files.unchanged_since(kept[0]):
        return [_copy(u) for u in kept[1]]

    usages: list[Usage] = []
    objects = _project_index(directory, excludes, files.only((".py", ".pyi"))).objects
    for fpath in files.paths:
        try:
            if fpath.endswith(".ipynb"):
                usages.extend(scan_notebook(fpath, names, files.read(fpath, "strict")))
            else:
                source = files.read(fpath, "ignore")
                module = _module_name(directory, fpath) if fpath.endswith(".py") else ""
                usages.extend(scan_file(fpath, names, objects.get(module), source))
        except (RecursionError, MemoryError, SyntaxError, ValueError, OSError):
            # a pathological file (thousands of nested brackets) is skipped:
            # one file must not stop the whole project from being checked.
            # MemoryError here is the parser's own "too complex to parse".
            continue

    snapshot = files.snapshot()
    if snapshot is not None and len(usages) <= _KEEP_USAGES:
        with _scan_lock:
            _scan_memo[key] = (snapshot, usages)
            _scan_memo.move_to_end(key)
            while sum(len(kept_usages) for _, kept_usages in _scan_memo.values()) > _KEEP_USAGES:
                _scan_memo.popitem(last=False)
    return [_copy(u) for u in usages]


DEFAULT_EXCLUDES = {".venv", "venv", "env", ".env", "node_modules", "__pycache__",
                    ".git", ".tox", ".mypy_cache", ".pytest_cache", "dist", "build",
                    ".eggs", ".ipynb_checkpoints", ".nox", ".hg", ".svn",
                    "site-packages", "__pypackages__", ".ruff_cache"}


def _source_files(directory: str, exclude_dirs: set[str], include_notebooks: bool = True):
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in exclude_dirs and not d.endswith(".egg-info")]
        for fname in files:
            if fname.endswith((".py", ".pyi")) or (include_notebooks and fname.endswith(".ipynb")):
                yield os.path.join(root, fname)


