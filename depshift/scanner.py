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
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from operator import attrgetter

from depshift import timings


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
    # the object the usage goes through when the code made it: s.get with
    # s = requests.Session() goes through requests.Session. A change to what
    # made the object is the making line's, not this one's
    held: str | None = None
    # what the line does with the object right after naming it, when that is
    # all it does with it there: "." goes on to a member, a usage of its own
    # ("names.str" in "names.str.upper()"); "[]" indexes it ("monte.str[0:3]").
    # None: anything else (passes it on, iterates over it, compares it, ...)
    then: str | None = field(default=None, compare=False)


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
    its imports, each function's own assignments and returns (not those of
    the functions and classes inside it), in source order, and each class's
    assignments, its methods' included (not those of the classes inside it),
    in the order ``ast.walk`` gives."""

    def __init__(self, tree: ast.AST):
        self.imports: list[ast.Import | ast.ImportFrom] = []
        self.functions: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, list[ast.Assign], list[ast.Return]]] = []
        self.classes: list[tuple[ast.ClassDef, list[ast.Assign | ast.AnnAssign]]] = []
        # each statement with the assignment list of the innermost class
        # around it, and the function it is directly in: None in a module or
        # class body
        todo: deque = deque([(tree, None, None)])
        while todo:
            node, cls, function = todo.popleft()
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.imports.append(node)
            elif isinstance(node, ast.Assign):
                if cls is not None:  # a class: its methods' self.engine = ... too
                    cls.append(node)
                if function is not None:  # a function: its own
                    function[1].append(node)
            elif isinstance(node, ast.AnnAssign):
                if cls is not None:
                    cls.append(node)
            elif isinstance(node, ast.Return):
                if node.value is not None and function is not None:
                    function[2].append(node)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = (node, [], [])
                self.functions.append(function)
            elif isinstance(node, ast.ClassDef):
                self.classes.append((node, []))
                cls = self.classes[-1][1]
                function = None
            todo.extend((child, cls, function) for child in _statement_children(node))
        for _, assigns, returns in self.functions:  # the walk met them level by level
            assigns.sort(key=_POSITION)
            returns.sort(key=_POSITION)


_POSITION = attrgetter("lineno", "col_offset")


# nodes without children the visitor never looks at: Load/Store contexts,
# operators and constants. Skipping them saves a third of the visits.
_LEAVES = frozenset({c for base in (ast.expr_context, ast.boolop, ast.operator, ast.unaryop, ast.cmpop)
                     for c in base.__subclasses__()} | {ast.Constant})


# an annotation of one of these says the name holds what it wraps:
# Optional[X], Final[X] and Union[X, None] hold an X, type[X] the class X
# (``model._meta`` is ``X._meta`` either way); list[X] holds a list
_HOLDS_WHAT_IT_WRAPS = {"Optional", "Union", "Annotated", "Final", "ClassVar", "Required", "NotRequired",
                        "ReadOnly", "type", "Type"}


def _held_types(ann):
    """The types an annotation says a name holds: ``X``, ``"X"``,
    ``Optional[X]``, ``Final[X]``, ``X | None`` all say X."""
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return
    if isinstance(ann, ast.Subscript):
        wrapper = (_dotted(ann.value) or "").rpartition(".")[2]
        if wrapper in _HOLDS_WHAT_IT_WRAPS:
            inner = ann.slice.elts if isinstance(ann.slice, ast.Tuple) else [ann.slice]
            for t in inner[:1] if wrapper == "Annotated" else inner:
                yield from _held_types(t)
    elif isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        yield from _held_types(ann.left)
        yield from _held_types(ann.right)
    elif ann is not None:
        yield ann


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
                 project_objects: dict[str, str] | None = None,
                 project_functions: dict[str, str] | None = None,
                 project_imports: dict[tuple[int, int, str], tuple[bool, str]] | None = None):
        self._methods: dict[type, Callable[[ast.AST], object]] = {}
        self.package = package_name
        # module-level names this module gets from elsewhere in the project
        # (``from .extensions import db``) and the third-party object each holds
        self.project_objects = project_objects or {}
        # project functions it calls by name (``create_app``, ``ext.make_db``)
        # -> what made the object each returns
        self.project_functions = project_functions or {}
        # its from-imports of project objects and functions, at any depth, by
        # (line, column, name): whether it is a function, and what made it
        self.project_imports = project_imports or {}
        self._makers: dict[str, Proxy] = {}  # SQLAlchemy -> what SQLAlchemy() hands out
        # the project functions returning an instance of a package class, and
        # those returning an object handing out its names
        self._function_classes: dict[str, str] = {}
        self._function_proxies: dict[str, Proxy] = {}
        self._kinds: list[str] = []  # the scopes the walk is in: "class", "function"
        self._class_outer: list[tuple[dict, dict]] = []  # what names held around each class
        self.lines = source_lines
        self.filepath = filepath
        self.usages: list[Usage] = []
        self.aliases: dict[str, str] = {}  # alias -> real dotted name
        self.from_imports: dict[str, str] = {}  # local name -> full dotted name
        # variable -> package class it holds an instance of, e.g. s -> requests.Session
        self.instances: dict[str, str] = {}
        # variable -> object handing out another package's names (db.Column)
        self.proxies: dict[str, Proxy] = {}
        self._dotted = False  # some objects are reached through a module (ext.db)
        self._heads: set[str] = set()  # the names of those modules (ext)
        self._call_funcs: set[int] = set()  # Name nodes already recorded as calls
        self._then: dict[int, str] = {}  # node -> what its parent does with it ("." or "[]")
        # light inference, filled by prepare() before the walk
        self.func_returns: dict[str, str] = {}             # user function -> package class it returns
        self.method_returns: dict[str, str] = {}           # the same for methods, called as self.x()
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

        makers = _proxies_reaching(self.package)
        if makers:  # the calls that make an object handing out the package's names
            for node in outline.imports:
                if isinstance(node, ast.Import):
                    for a in node.names:
                        module, local = (a.name, a.asname) if a.asname else (a.name.split(".")[0],) * 2
                        for key, made in makers:
                            if key.startswith(f"{module}."):
                                self._makers[local + key[len(module):]] = made
                elif not node.level and node.module:
                    for a in node.names:
                        full = f"{node.module}.{a.name}"
                        for key, made in makers:
                            if key == full or key.startswith(f"{full}."):
                                self._makers[(a.asname or a.name) + key[len(full):]] = made

        for name, made_by in self.project_functions.items():
            cls, proxy = self._made_into(made_by)
            if cls:
                self._function_classes[name] = cls  # app = create_app()
            elif proxy is not None:
                self._function_proxies[name] = proxy  # db = make_db()

        for local, made_by in self.project_objects.items():
            if local in self.aliases or local in self.from_imports:
                continue
            cls, proxy = self._made_into(made_by)
            if cls:
                self.instances.setdefault(local, cls)  # db -> flask_sqlalchemy.SQLAlchemy
            elif proxy is not None:
                self.proxies.setdefault(local, proxy)  # db.Column -> sqlalchemy.Column
            else:
                continue
            if "." in local:  # ext.db: an object of a module bound to a name
                self._dotted = True
                self._heads.add(local.split(".")[0])

        # a method is reached as self.x(), never by its bare name: x() is a
        # function of the module (or around the call), or an import
        methods = {id(item) for c, _ in outline.classes for item in c.body
                   if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for _ in range(3):  # helpers that call helpers
            learned = len(self.func_returns), len(self.method_returns), len(self.attr_types)
            for fn, assigns, returns in outline.functions:
                known = self.method_returns if id(fn) in methods else self.func_returns
                if fn.name in known:
                    continue
                cls = self._annotation_class(fn.returns) or self._returned_class(assigns, returns)
                if cls:
                    known[fn.name] = cls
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
            if (len(self.func_returns), len(self.method_returns), len(self.attr_types)) == learned:
                break  # a pass that learns nothing: the next ones wouldn't either

    def _returned_class(self, assigns, returns) -> str | None:
        """The class of the first return that tells, its names read as the
        function's assignments, in source order, last leave them."""
        returned = {node.value.id for node in returns if isinstance(node.value, ast.Name)}
        local: dict[str, str | None] = {}
        for node in assigns if returned else ():
            bound = [(name, isinstance(t, ast.Name)) for t in node.targets
                     for name in _names_bound(t) if name in returned]
            if bound:  # only what a return reads is worked out
                cls = self._class_of(node.value)
                for name, plain in bound:
                    local[name] = cls if plain else None
        for node in returns:
            value = node.value
            cls = local.get(value.id) if isinstance(value, ast.Name) else self._class_of(value)
            if cls:
                return cls
        return None

    # ── light type tracking ──────────────────────────────────────────────────

    def _class_of(self, value) -> str | None:
        """Package class an expression evaluates to an instance of, if obvious."""
        if isinstance(value, ast.Call):
            if isinstance(value.func, ast.Name) and value.func.id in self.func_returns:
                return self.func_returns[value.func.id]  # engine = get_engine()
            if isinstance(value.func, ast.Attribute) and isinstance(value.func.value, ast.Name) \
                    and value.func.value.id == "self" and value.func.attr in self.method_returns:
                return self.method_returns[value.func.attr]  # self.make_engine()
            if self._function_classes:  # app = create_app(), a function of another module
                func = value.func
                made = self._function_classes.get(func.id if isinstance(func, ast.Name) else _dotted(func) or "")
                if made:
                    return made
            chain = self._resolve_attr_chain(value.func)
            if chain and self._is_package_ref(chain):
                return chain
        if isinstance(value, ast.Await):
            return self._class_of(value.value)
        return None

    def _proxy_of(self, value) -> "Proxy | None":
        """The object handing out the package's names an expression makes:
        ``SQLAlchemy()``, or a project function's that returns one."""
        if not (self._makers or self._function_proxies):
            return None
        if isinstance(value, ast.Await):
            value = value.value
        if not isinstance(value, ast.Call):
            return None
        chain = _dotted(value.func)
        if chain is None:
            return None
        return self._makers.get(chain) or self._function_proxies.get(chain)

    def _made_into(self, made_by: str) -> tuple[str | None, "Proxy | None"]:
        """What an object a call made is to the package: an instance of one
        of its classes, an object handing out its names, or neither."""
        if self._is_package_ref(made_by):
            return made_by, None
        proxy = PROXIES.get(made_by)
        return None, proxy if proxy is not None and proxy.reaches(self.package) else None

    def _annotation_class(self, ann) -> str | None:
        for t in _held_types(ann):
            chain = self._resolve_attr_chain(t)
            if chain and self._is_package_ref(chain) and chain.split(".")[0] not in _SAYS_NOTHING:
                return chain
        return None

    def _annotation_proxy(self, ann) -> "Proxy | None":
        if self._makers:
            for t in _held_types(ann):
                proxy = self._makers.get(_dotted(t) or "")
                if proxy is not None:
                    return proxy
        return None

    # ── what each name holds, scope by scope ─────────────────────────────────
    #
    # A name holds an instance of one of the package's classes (instances) or
    # an object handing out its names (proxies) from where it is bound to one
    # until it is bound to something else. Functions, lambdas, classes and
    # comprehensions have names of their own, so what they bind is forgotten
    # where they end, and a method sees the names around its class, not the
    # class body's. At module level, a name the project index followed holds
    # what the index found the module leaves in it (``db = make_db()``).

    def _state(self) -> tuple[dict[str, str], dict[str, "Proxy"]]:
        return dict(self.instances), dict(self.proxies)

    def _hold(self, name: str, cls: str | None = None, proxy: "Proxy | None" = None):
        if not cls and proxy is None and name not in self.instances and name not in self.proxies \
                and name not in self._heads:
            return  # held nothing, holds nothing
        if not self._kinds and (name in self.project_objects or name in self._heads):
            return
        if cls:
            self.instances[name] = cls
        else:
            self.instances.pop(name, None)
        if proxy is not None:
            self.proxies[name] = proxy
        else:
            self.proxies.pop(name, None)
        if self._dotted:  # ext bound anew: ext.db is not the object any more
            prefix = f"{name}."
            for key in [k for k in self.instances if k.startswith(prefix)]:
                del self.instances[key]
            for key in [k for k in self.proxies if k.startswith(prefix)]:
                del self.proxies[key]

    def _bind(self, target, cls: str | None = None, proxy: "Proxy | None" = None):
        if isinstance(target, ast.Name):
            self._hold(target.id, cls, proxy)
        elif isinstance(target, (ast.Tuple, ast.List)):  # a, b = ...: neither holds the object
            for t in target.elts:
                self._bind(t)
        elif isinstance(target, ast.Starred):
            self._bind(target.value)

    def visit_Assign(self, node: ast.Assign):
        self.generic_visit(node)
        cls = self._class_of(node.value)
        proxy = None if cls else self._proxy_of(node.value)
        for t in node.targets:
            self._bind(t, cls, proxy)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        self.generic_visit(node)
        cls = self._annotation_class(node.annotation) or (self._class_of(node.value) if node.value else None)
        proxy = None if cls else self._annotation_proxy(node.annotation) or (
            self._proxy_of(node.value) if node.value else None)
        self._bind(node.target, cls, proxy)

    def visit_NamedExpr(self, node: ast.NamedExpr):
        self.generic_visit(node)
        cls = self._class_of(node.value)
        self._bind(node.target, cls, None if cls else self._proxy_of(node.value))

    def visit_AugAssign(self, node: ast.AugAssign):
        self.generic_visit(node)
        self._bind(node.target)

    def visit_Delete(self, node: ast.Delete):
        self.generic_visit(node)
        for t in node.targets:
            self._bind(t)

    def visit_With(self, node):
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                cls = self._class_of(item.context_expr)
                self._bind(item.optional_vars, cls, None if cls else self._proxy_of(item.context_expr))
        for stmt in node.body:
            self.visit(stmt)

    visit_AsyncWith = visit_With

    def visit_For(self, node):
        self.visit(node.target)
        self.visit(node.iter)
        self._bind(node.target)
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    visit_AsyncFor = visit_For

    def visit_ExceptHandler(self, node: ast.ExceptHandler):
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self._hold(node.name)  # the exception, then unbound when the handler ends
        for stmt in node.body:
            self.visit(stmt)

    def _comprehension(self, node, *results):
        saved = self._state()
        self._kinds.append("comprehension")
        for gen in node.generators:
            self.visit(gen.iter)
            self._bind(gen.target)
            for condition in gen.ifs:
                self.visit(condition)
        for result in results:
            self.visit(result)
        self._kinds.pop()
        self.instances, self.proxies = saved

    def visit_ListComp(self, node):
        self._comprehension(node, node.elt)

    visit_SetComp = visit_GeneratorExp = visit_ListComp

    def visit_DictComp(self, node: ast.DictComp):
        self._comprehension(node, node.key, node.value)

    def _function_body(self, args: ast.arguments, body: list):
        saved = self._state()
        if self._kinds and self._kinds[-1] == "class":  # a method: the names around its class
            outer_instances, outer_proxies = self._class_outer[-1]
            self.instances, self.proxies = dict(outer_instances), dict(outer_proxies)
        self._kinds.append("function")
        for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            cls = self._annotation_class(a.annotation)
            self._hold(a.arg, cls, None if cls else self._annotation_proxy(a.annotation))
        for rest in (args.vararg, args.kwarg):
            if rest is not None:
                self._hold(rest.arg)
        for stmt in body:
            self.visit(stmt)
        self._kinds.pop()
        self.instances, self.proxies = saved

    def visit_FunctionDef(self, node):
        self.visit(node.args)  # defaults and annotations: evaluated where the function is defined
        self._function_body(node.args, node.body)
        for d in node.decorator_list:
            self.visit(d)
        if node.returns is not None:
            self.visit(node.returns)
        for t in getattr(node, "type_params", ()):
            self.visit(t)
        self._hold(node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda):
        self.visit(node.args)
        self._function_body(node.args, [node.body])

    def visit_ClassDef(self, node: ast.ClassDef):
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword)
        saved = self._state()
        self._class_outer.append(saved)
        self._kinds.append("class")
        self._class_stack.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._class_stack.pop()
        self._kinds.pop()
        self._class_outer.pop()
        self.instances, self.proxies = saved
        for d in node.decorator_list:
            self.visit(d)
        for t in getattr(node, "type_params", ()):
            self.visit(t)
        self._hold(node.name)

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
            else:
                self._hold(alias.asname or alias.name.split(".")[0])
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                if not node.level and self._is_package_ref(module):
                    self.usages.append(Usage(
                        file=self.filepath, line=node.lineno, col=node.col_offset,
                        code=self.lines[node.lineno - 1].strip(),
                        attr_chain=module, usage_type="import",
                    ))
                continue
            local = alias.asname or alias.name
            full = f"{module}.{alias.name}"
            # `from google import protobuf` for package "google.protobuf";
            # relative imports never refer to a third-party package
            if not node.level and (self._is_package_ref(module) or self._is_package_ref(full)):
                self.from_imports[local] = full
                self.usages.append(Usage(
                    file=self.filepath,
                    line=node.lineno, col=node.col_offset,
                    code=self.lines[node.lineno - 1].strip(),
                    attr_chain=full,
                    usage_type="import",
                ))
            else:
                self._imported(node, local)
        self.generic_visit(node)

    def _imported(self, node: ast.ImportFrom, local: str):
        """``from .extensions import db``, here or inside a function: what the
        project says ``db`` is."""
        found = self.project_imports.get((node.lineno, node.col_offset, local))
        if found is None:
            self._hold(local)
            return
        is_function, made_by = found
        if is_function:
            self._hold(local)
            cls, proxy = self._made_into(made_by)
            if cls:
                self._function_classes[local] = cls
            elif proxy is not None:
                self._function_proxies[local] = proxy
        else:
            self._hold(local, *self._made_into(made_by))

    def visit_Attribute(self, node: ast.Attribute):
        root: ast.expr = node
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name):
            self._call_funcs.add(id(root))  # part of a longer chain, recorded there
        then = self._then.pop(id(node), None)
        chain, held = self._resolve(node)
        if chain and self._is_package_ref(chain):
            self.usages.append(Usage(
                file=self.filepath,
                line=node.lineno, col=node.col_offset,
                code=self.lines[node.lineno - 1].strip(),
                attr_chain=chain,
                usage_type="attribute_access",
                held=held,
                then=then,
            ))
        if isinstance(node.value, (ast.Attribute, ast.Call)):
            # "df.groupby('key').sum()": what groupby returned goes on to sum,
            # recorded through the call (DataFrame.groupby.sum)
            self._then[id(node.value)] = "."
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript):
        if isinstance(node.value, (ast.Attribute, ast.Name)):
            self._then[id(node.value)] = "[]"
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name):
        """A from-imported name used on its own: a base class, an argument,
        a decorator, a value (``class S(BaseSettings)``, ``f(Markup)``)."""
        then = self._then.pop(id(node), None)
        if not isinstance(node.ctx, ast.Load) or id(node) in self._call_funcs:
            return
        full = self.from_imports.get(node.id)
        if full and self._is_package_ref(full):
            self.usages.append(Usage(
                file=self.filepath, line=node.lineno, col=node.col_offset,
                code=self.lines[node.lineno - 1].strip(),
                attr_chain=full, usage_type="attribute_access",
                then=then,
            ))

    def visit_Call(self, node: ast.Call):
        self._call_funcs.add(id(node.func))
        then = self._then.pop(id(node), None)
        if then is not None:
            self._then[id(node.func)] = then  # the callee, recorded again as an attribute
        chain, held = self._resolve(node.func)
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
                held=held,
                then=then,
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
                base, held = self._resolve(obj) if isinstance(obj, (ast.Name, ast.Attribute)) else (None, None)
                if base and self._is_package_ref(base):
                    self.usages.append(Usage(
                        file=self.filepath,
                        line=node.lineno, col=node.col_offset,
                        code=self.lines[node.lineno - 1].strip(),
                        attr_chain=f"{base}.{name.value}",
                        usage_type="dynamic_attribute",
                        held=held,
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
        return self._resolve(node)[0]

    def _resolve(self, node) -> tuple[str | None, str | None]:
        """The dotted name a node reaches, and the object it reaches it
        through when the code made that object: ``s.get`` with ``s =
        requests.Session()`` is (requests.Session.get, requests.Session)."""
        parts = []
        current = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Call) and parts:
            # method on a call result: get_engine().execute, pd.DataFrame(...).append,
            # get_db().session.add with get_db returning Flask-SQLAlchemy's db
            parts.reverse()
            base = self._class_of(current)
            if base:
                return f"{base}.{'.'.join(parts)}", base
            proxy = self._proxy_of(current)
            return (proxy.resolve(parts) if proxy is not None else None), None
        if isinstance(current, ast.Name) and current.id == "self" and len(parts) >= 2 \
                and self._class_stack:
            # self.engine.execute -> sqlalchemy.create_engine.execute
            parts.reverse()
            cls = self.attr_types.get((self._class_stack[-1], parts[0]))
            if cls:
                return f"{cls}.{'.'.join(parts[1:])}", cls
            return None, None
        if isinstance(current, ast.Name):
            parts.append(current.id)
            parts.reverse()
            name = parts[0]
            rest = ".".join(parts[1:])
            # resolve aliases
            if name in self.aliases:
                return (f"{self.aliases[name]}.{rest}" if rest else self.aliases[name]), None
            if name in self.from_imports:
                return (f"{self.from_imports[name]}.{rest}" if rest else self.from_imports[name]), None
            if name in self.instances and rest:
                # method/attribute on an instance: s.get -> requests.Session.get
                return f"{self.instances[name]}.{rest}", self.instances[name]
            if name in self.proxies and rest:
                return self.proxies[name].resolve(parts[1:]), None
            if self._dotted and name in self._heads:
                # an object reached through a project module: ext.db.Column;
                # the longest key wins (``import app.ext`` makes app.ext the
                # submodule), and ext.db alone is the object, not a use of it
                for i in range(len(parts), 1, -1):
                    key = ".".join(parts[:i])
                    if key in self.instances:
                        return (".".join([self.instances[key], *parts[i:]]) if i < len(parts) else None,
                                self.instances[key])
                    if key in self.proxies:
                        return (self.proxies[key].resolve(parts[i:]) if i < len(parts) else None), None
            if name == self.package:
                return ".".join(parts), None
        return None, None

    def _is_package_ref(self, chain: str) -> bool:
        return chain == self.package or chain.startswith(f"{self.package}.")


PackageNames = str | Iterable[str]


def _as_names(package_name: PackageNames) -> list[str]:
    if isinstance(package_name, str):
        return [package_name]
    return [n for n in package_name if n]


@dataclass(frozen=True)
class Proxy:
    """An object that hands out other modules' names as its own attributes:
    ``db.Column`` of Flask-SQLAlchemy is ``sqlalchemy.Column``. ``default`` is
    where its attributes come from; ``names`` lists those that come from
    elsewhere, or are the object's own (None)."""
    default: str
    names: Mapping[str, str | None] = field(default_factory=dict)

    def resolve(self, attrs: list[str]) -> str | None:
        """``db.Column.type`` as ``sqlalchemy.Column.type``; None for the
        object's own attributes (``db.Model``)."""
        target = self.names[attrs[0]] if attrs[0] in self.names else f"{self.default}.{attrs[0]}"
        return ".".join([target, *attrs[1:]]) if target else None

    def reaches(self, package: str) -> bool:
        return any(t == package or t.startswith(f"{package}.")
                   for t in (self.default, *self.names.values()) if t)


# names Flask-SQLAlchemy's ``db`` hands out from sqlalchemy.orm rather than
# sqlalchemy (its __getattr__ looks in sqlalchemy first, then sqlalchemy.orm):
# the public names of sqlalchemy.orm 1.4 and 2.0 that sqlalchemy lacks
_SQLALCHEMY_ORM_NAMES = (
    "AliasOption AppenderQuery AttributeEvent AttributeEventToken AttributeEvents AttributeState Bundle "
    "CascadeOptions ClassManager ColumnProperty Composite CompositeProperty DeclarativeBase "
    "DeclarativeBaseNoMeta DeclarativeMeta DynamicMapped EXT_CONTINUE EXT_SKIP EXT_STOP FromStatement IdentityMap "
    "InspectionAttr InspectionAttrExtensionType InspectionAttrInfo InstanceEvents InstanceState "
    "InstrumentationEvents InstrumentedAttribute KeyFuncDict Load LoaderCallableStatus LoaderCriteriaOption "
    "MANYTOMANY MANYTOONE Mapped MappedAsDataclass MappedClassProtocol MappedCollection MappedColumn "
    "MappedSQLExpression Mapper MapperEvents MapperProperty NOT_EXTENSION NO_KEY NO_VALUE NotExtension ONETOMANY "
    "ORMDescriptor ORMExecuteState PassiveFlag PropComparator QueryContext QueryEvents "
    "QueryPropertyDescriptor QueryableAttribute Relationship RelationshipDirection RelationshipProperty "
    "SQLORMExpression Session SessionEvents SessionTransaction SessionTransactionOrigin Synonym SynonymProperty "
    "UOWTransaction UserDefinedOption WriteOnlyCollection WriteOnlyMapped add_mapped_attribute aliased "
    "as_declarative attribute_keyed_dict attribute_mapped_collection backref class_mapper clear_mappers "
    "close_all_sessions column_keyed_dict column_mapped_collection column_property composite configure_mappers "
    "contains_alias contains_eager declarative_base declarative_mixin declared_attr defaultload "
    "defer deferred dynamic_loader foreign has_inherited_table immediateload joinedload keyfunc_mapping lazyload "
    "load_only make_transient make_transient_to_detached mapped_collection mapped_column mapper "
    "merge_frozen_result merge_result noload object_mapper object_session orm_insert_sentinel polymorphic_union "
    "query_expression raiseload reconstructor registry relationship remote scoped_session selectin_polymorphic "
    "selectinload sessionmaker subqueryload synonym synonym_for undefer undefer_group validates was_deleted "
    "with_expression with_loader_criteria with_parent with_polymorphic")
_SQLALCHEMY_ORM = _SQLALCHEMY_ORM_NAMES.split()

# Flask-SQLAlchemy 2.x and 3.x: ``db.session`` is a scoped_session, which
# hands out the Session's methods (``db.session.execute`` is Session.execute)
_FLASK_SQLALCHEMY = Proxy("sqlalchemy", {
    **{name: f"sqlalchemy.orm.{name}" for name in _SQLALCHEMY_ORM},
    "session": "sqlalchemy.orm.Session",
    **dict.fromkeys((
        "Model", "Query", "relation", "init_app", "metadata", "metadatas", "engine", "engines", "get_engine",
        "get_or_404", "first_or_404", "one_or_404", "paginate", "create_all", "drop_all", "reflect", "app",
        "get_app", "get_tables_for_bind", "get_binds", "create_scoped_session", "create_session",
        "make_declarative_base", "make_connector", "apply_driver_hacks", "apply_pool_defaults",
    ), None),
})

# Flask-Marshmallow 0.x and 1.x: ``ma.String`` is marshmallow.fields.String;
# ``ma.Schema`` subclasses marshmallow.Schema, ``ma.SQLAlchemySchema``
# marshmallow_sqlalchemy's, and the URL and file fields are its own
_FLASK_MARSHMALLOW = Proxy("marshmallow.fields", {
    "Schema": "marshmallow.Schema",
    "SQLAlchemySchema": "marshmallow_sqlalchemy.SQLAlchemySchema",
    "SQLAlchemyAutoSchema": "marshmallow_sqlalchemy.SQLAlchemyAutoSchema",
    "ModelSchema": "marshmallow_sqlalchemy.ModelSchema",
    "TableSchema": "marshmallow_sqlalchemy.TableSchema",
    "auto_field": "marshmallow_sqlalchemy.auto_field",
    **dict.fromkeys(("init_app", "HyperlinkRelated", "URLFor", "UrlFor", "AbsoluteURLFor", "AbsoluteUrlFor",
                     "Hyperlinks", "File", "Config"), None),
})

# objects that hand out another package's names as their own attributes,
# by the call that makes them
PROXIES: dict[str, Proxy] = {
    "flask_sqlalchemy.SQLAlchemy": _FLASK_SQLALCHEMY,
    "flask_sqlalchemy.extension.SQLAlchemy": _FLASK_SQLALCHEMY,
    "flask_marshmallow.Marshmallow": _FLASK_MARSHMALLOW,
}


@functools.lru_cache(maxsize=256)
def _proxies_reaching(package: str) -> tuple[tuple[str, Proxy], ...]:
    """The calls that make an object handing out ``package``'s names
    (``flask_sqlalchemy.SQLAlchemy`` for sqlalchemy), with what it hands out."""
    return tuple((made_by, proxy) for made_by, proxy in PROXIES.items() if proxy.reaches(package))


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
    proxy = PROXIES.get(made_by)
    return any(made_by == n or made_by.startswith(f"{n}.") or (proxy is not None and proxy.reaches(n))
               for n in names)


@dataclass
class _Facts:
    """What a module's top level holds, as far as the project's objects go."""
    # name -> what made the object it holds: db = SQLAlchemy() gives
    # "flask_sqlalchemy.SQLAlchemy"
    objects: dict[str, str] = field(default_factory=dict)
    # name -> (project module, name there): from .extensions import db
    imported: dict[str, tuple[str, str]] = field(default_factory=dict)
    # name -> project module bound to it: import app.extensions as ext
    bound: dict[str, str] = field(default_factory=dict)
    # name -> the project function it was assigned from: db = make_db()
    calls: dict[str, str] = field(default_factory=dict)
    # function -> what its returns give, in order: ("made",
    # "flask_sqlalchemy.SQLAlchemy"), ("call", "other_factory") or ("name",
    # "db"), a module-level name; the first the project resolves is it
    returns: dict[str, list[tuple[str, str]]] = field(default_factory=dict)


def _own_statements(fn) -> list[ast.stmt]:
    """A function's statements in source order, nested blocks included,
    nested functions and classes not."""
    found, todo = [], _statement_children(fn)[::-1]
    while todo:
        node = todo.pop()
        found.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            todo.extend(_statement_children(node)[::-1])
    return found


def _made(chain: str | None, names: dict[str, str]) -> str | None:
    """``SQLAlchemy`` or ``fsa.SQLAlchemy``, called: the third-party name it is."""
    if not chain:
        return None
    head, _, rest = chain.partition(".")
    if head not in names:
        return None
    return f"{names[head]}.{rest}" if rest else names[head]


# annotations that say nothing about what made an object: x: Any = make()
_SAYS_NOTHING = {"typing", "typing_extensions", "types", "abc", "collections", "builtins"}


def _annotated(ann, names: dict[str, str]) -> str | None:
    """The third-party class an annotation says a name holds, if it says one."""
    for t in _held_types(ann):
        made = _made(_dotted(t), names)
        if made and made.split(".")[0] not in _SAYS_NOTHING:
            return made
    return None


def _function_returns(fn, names: dict[str, str], tops: set[str]) -> list[tuple[str, str]]:
    """What a module-level function may return, return by return: a
    third-party object (``return SQLAlchemy()``, ``-> SQLAlchemy``), another
    function's result, or a module-level name. The first of these that the
    project resolves is what it returns; ``return None`` and returns of
    anything else say nothing, as for a function of the scanned module."""
    made = _annotated(fn.returns, names)
    if made:
        return [("made", made)]
    imports: list[ast.Import | ast.ImportFrom] = []
    assigns: list[ast.Assign] = []
    returns: list[ast.Return] = []
    todo = _statement_children(fn)[::-1]  # its own statements, in source order
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Return):
            if node.value is not None:
                returns.append(node)
        elif isinstance(node, ast.Assign):
            assigns.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            todo.extend(_statement_children(node)[::-1])
    if not returns:  # most functions: tests, views, handlers
        return []
    own = names  # with the function's own imports: def create_app(): from flask import Flask
    for node in imports:
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top not in tops:
                    own = dict(own) if own is names else own
                    own[a.asname or top] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module \
                and node.module.split(".")[0] not in tops:
            own = dict(own) if own is names else own
            for a in node.names:
                if a.name != "*":
                    own[a.asname or a.name] = f"{node.module}.{a.name}"
    values = [node.value.value if isinstance(node.value, ast.Await) else node.value for node in returns]
    named = {value.id for value in values if isinstance(value, ast.Name)}
    local: dict[str, tuple[str, str] | None] = {}  # what its assignments, in order, last leave in a name
    for node in assigns if named else ():
        targets = [(name, isinstance(t, ast.Name)) for t in node.targets
                   for name in _names_bound(t) if name in named]
        if not targets:  # only what a return reads is worked out
            continue
        value = None
        if isinstance(node.value, ast.Call):
            chain = _dotted(node.value.func)
            made = _made(chain, own)
            value = ("made", made) if made else ("call", chain) if chain else None
        for name, plain in targets:
            local[name] = value if plain else None
    found: list[tuple[str, str]] = []
    bound: set[str] | None = None
    for returned in values:
        if isinstance(returned, ast.Name):
            if returned.id in local:
                held = local[returned.id]
                if held:
                    found.append(held)
                continue
            if bound is None:
                bound = _locals(fn, _own_statements(fn))
            if returned.id not in bound:  # def get_db(): return db, the module's db
                found.append(("name", returned.id))
        elif isinstance(returned, ast.Call):
            chain = _dotted(returned.func)
            made = _made(chain, own)
            if made:
                found.append(("made", made))
            elif chain:
                found.append(("call", chain))
    return found


def _locals(fn, statements: list[ast.stmt]) -> set[str]:
    """The names a function binds, its parameters too: those are its own
    wherever it reads them, unless it declares them global. A comprehension's
    variables are the comprehension's; what a walrus in it binds is the
    function's."""
    a = fn.args
    found = {p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if p is not None}
    declared: set[str] = set()
    for stmt in statements:
        if isinstance(stmt, (ast.Global, ast.Nonlocal)):
            declared.update(stmt.names)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            found.update(n.asname or n.name.split(".")[0] for n in stmt.names if n.name != "*")
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(stmt.name)
        else:
            if isinstance(stmt, ast.ExceptHandler) and stmt.name:
                found.add(stmt.name)
            todo: list[ast.AST] = []
            for f in stmt._fields:
                if f not in _STATEMENT_LISTS:  # its blocks' statements are statements of the list
                    value = getattr(stmt, f, None)
                    todo.extend(v for v in (value if isinstance(value, list) else [value]) if isinstance(v, ast.AST))
            while todo:
                node = todo.pop()
                if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                    found.add(node.id)  # x = ..., for x in, with ... as x, del x, (x := ...)
                elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                    found.add(node.name)
                elif isinstance(node, ast.MatchMapping) and node.rest:
                    found.add(node.rest)
                if isinstance(node, ast.comprehension):  # [db for db in ...]: its own db
                    todo.append(node.iter)
                    todo.extend(node.ifs)
                elif not isinstance(node, ast.Lambda):  # a lambda's names are its own
                    todo.extend(ast.iter_child_nodes(node))
    return found - declared


def _names_bound(target) -> list[str]:
    """The names an assignment target binds: ``a``, ``a, *b``; not ``a.b``
    or ``a[0]``."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for t in target.elts for name in _names_bound(t)]
    if isinstance(target, ast.Starred):
        return _names_bound(target.value)
    return []


def _module_facts(tree: ast.Module, mod: str, is_pkg: bool, tops: set[str], modules: Mapping[str, str]) -> _Facts:
    """A module's top-level names that hold an object a third-party call
    made (``db = SQLAlchemy()``, or ``db = make_db()`` with a function that
    returns one), the names it imports from the project, and the project
    modules it binds to a name (``import app.extensions as ext``). A name
    holds what its last top-level binding gave it: ``from .ext import db``
    and then ``db = None`` leaves no object in ``db``."""
    names: dict[str, str] = {}  # local -> third-party dotted name
    facts = _Facts()
    # the last definition of a function is the one called
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def rebind(name: str) -> None:
        names.pop(name, None)
        facts.objects.pop(name, None)
        facts.imported.pop(name, None)
        facts.bound.pop(name, None)
        facts.calls.pop(name, None)

    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                local = a.asname or top
                rebind(local)
                if top not in tops:
                    names[local] = a.name if a.asname else top
                else:  # import app.extensions as ext; import app.extensions binds app
                    facts.bound[local] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom):
            src = _absolute(mod, is_pkg, node.level, node.module) if node.level else (node.module or "")
            for a in node.names:
                if a.name == "*":
                    continue
                local = a.asname or a.name
                rebind(local)
                if node.level or src.split(".")[0] in tops:
                    facts.imported[local] = (src, a.name)
                    if f"{src}.{a.name}" in modules:  # from app import extensions: a module
                        facts.bound[local] = f"{src}.{a.name}"
                else:
                    names[local] = f"{src}.{a.name}"
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            if node.value is None:
                continue  # x: T binds nothing
            chain = _dotted(node.value.func) if isinstance(node.value, ast.Call) \
                and not isinstance(node, ast.AugAssign) else None
            made_by = _made(chain, names)
            # what the annotation says, unless another package made it: the
            # walk reads ``task_logger: logging.Logger = get_task_logger()``
            # as celery's object when it looks for celery
            annotated = _annotated(node.annotation, names) if isinstance(node, ast.AnnAssign) else None
            if annotated and (not made_by or made_by.split(".")[0] == annotated.split(".")[0]):
                made_by = annotated
            # db = make_db(): what it makes is known once the project is linked
            calls = chain if chain and not made_by and (
                chain.split(".")[0] in facts.imported or chain.split(".")[0] in facts.bound
                or chain in functions) else None
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                for name in _names_bound(t):
                    rebind(name)
                if isinstance(t, ast.Name):
                    if made_by:
                        facts.objects[t.id] = made_by
                    elif calls:
                        facts.calls[t.id] = calls
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rebind(node.name)
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                for name in _names_bound(t):
                    rebind(name)
    for fn in functions.values():
        returned = _function_returns(fn, names, tops)
        if returned:
            facts.returns[fn.name] = returned
    return facts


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


# a from-import of the project, by (line, column, name it binds)
ImportKey = tuple[int, int, str]


# what made an object, each way it may have been: ("flask_sqlalchemy.SQLAlchemy",)
# for db = SQLAlchemy(). A factory with several telling returns gives each,
# first first, and a scan takes the first that is about its package, as it
# does for an annotation X | Y.
Made = tuple[str, ...]


def _first_made_by(made: Made, names: Iterable[str]) -> str | None:
    return next((m for m in made if _made_by(m, names)), None)


@dataclass
class _Index:
    """What the project's modules hold, from one parse of each: the objects
    of :func:`project_objects`, what the functions each can call return, the
    project modules each binds to a name, what each of its from-imports of
    the project brings in (at any depth: inside functions too), and the
    imports of :func:`imported_top_modules`."""
    objects: dict[str, dict[str, Made]]
    functions: dict[str, dict[str, Made]]
    bound: dict[str, dict[str, str]]
    imports: dict[str, dict[ImportKey, tuple[bool, Made]]]
    imported: set[str]

    def reached(self, module: str, relevant: "Relevant") -> dict[str, str] | None:
        """The ``relevant`` objects or functions ``module`` reaches by name: its
        own, and through each project module it binds to a name those in or
        under it (``ext.db`` for ``import app.extensions as ext``)."""
        found = dict(relevant.own.get(module, {}))
        for local, target in self.bound.get(module, {}).items():
            for owner, name, made_by in relevant.under.get(target, ()):
                found[f"{local}{owner[len(target):]}.{name}"] = made_by  # own names have no dot
        return found or None


@dataclass
class Relevant:
    """The objects or functions that matter to a scan, each with the way it
    was made that does: by module, and by each module or package they are in
    or under (app.extensions.db is under "app.extensions" and "app")."""
    own: dict[str, dict[str, str]]
    under: dict[str, list[tuple[str, str, str]]]


def _relevant(found: dict[str, dict[str, Made]], names: list[str]) -> Relevant:
    relevant = Relevant({}, {})
    for owner, held in found.items():
        for name, made in held.items():
            made_by = _first_made_by(made, names)
            if made_by:
                relevant.own.setdefault(owner, {})[name] = made_by
                parts = owner.split(".")
                for i in range(1, len(parts) + 1):
                    relevant.under.setdefault(".".join(parts[:i]), []).append((owner, name, made_by))
    return relevant


def _link(modules: dict[str, str], facts: dict[str, _Facts]) -> tuple[dict[str, dict[str, Made]],
                                                                       dict[str, dict[str, Made]]]:
    """Each module's objects, followed through the project: imported from
    another module (``from .extensions import db``, also re-exported through
    several), or made by a project function (``db = make_db()``); and what
    each function a module can call by name returns: what each of its
    telling returns gives, in order."""
    made: dict[str, dict[str, Made]] = {mod: {name: (made_by,) for name, made_by in f.objects.items()}
                                        for mod, f in facts.items()}
    returns: dict[str, dict[str, Made]] = {mod: {} for mod in facts}  # function -> what it returns

    def function(mod: str, chain: str) -> Made:
        """What the project function ``chain`` called in ``mod`` returns."""
        f = facts[mod]
        head, _, rest = chain.partition(".")
        if not rest:
            return returns[mod].get(head, ())
        if head in f.bound:  # ext.make_db(), app.factory.make_db()
            owner, _, name = f"{f.bound[head]}.{rest}".rpartition(".")
            return returns.get(owner, {}).get(name, ())
        return ()

    def gives(mod: str, kind: str, value: str) -> Made:
        """What one return gives: ("made", made_by), ("call", function) or
        ("name", module-level name)."""
        if kind == "made":
            return (value,)
        return function(mod, value) if kind == "call" else made[mod].get(value, ())

    for _ in range(12):  # objects re-exported through several modules, factories calling factories
        changed = False
        for mod in modules:
            if mod not in facts:
                continue
            f = facts[mod]
            for local, (src, name) in f.imported.items():
                obj = made.get(src, {}).get(name)
                if obj and made[mod].get(local) != obj:
                    made[mod][local] = obj
                    changed = True
                ret = returns.get(src, {}).get(name)
                if ret and returns[mod].get(local) != ret:
                    returns[mod][local] = ret
                    changed = True
            for fn, found in f.returns.items():
                ret = tuple(dict.fromkeys(m for kind, value in found for m in gives(mod, kind, value)))
                if ret and returns[mod].get(fn) != ret:
                    returns[mod][fn] = ret
                    changed = True
            for local, chain in f.calls.items():
                obj = function(mod, chain)
                if obj and made[mod].get(local) != obj:
                    made[mod][local] = obj
                    changed = True
        if not changed:
            break
    return made, returns


def _build_index(directory: str, files: "_Files") -> _Index:
    modules = {_module_name(directory, f): f for f in files.paths if f.endswith(".py")}
    module_of = {f: m for m, f in modules.items()}
    tops = {m.split(".")[0] for m in modules}
    facts: dict[str, _Facts] = {}
    froms: dict[str, list[tuple[ImportKey, str, str]]] = {}  # module -> its from-imports of the project
    imported: set[str] = set()
    for path in files.paths:
        try:
            tree = ast.parse(files.read(path, "replace"))
        except (SyntaxError, ValueError, OSError, RecursionError, MemoryError):
            continue
        mod = module_of.get(path)
        is_pkg = path.endswith("__init__.py")
        for node in _import_nodes(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif not node.level and node.module:
                mods = [node.module]
            else:
                mods = []
            for m in mods:
                parts = m.split(".")
                imported.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
            if mod is not None and isinstance(node, ast.ImportFrom):
                src = _absolute(mod, is_pkg, node.level, node.module) if node.level else (node.module or "")
                if node.level or src.split(".")[0] in tops:
                    froms.setdefault(mod, []).extend(
                        ((node.lineno, node.col_offset, a.asname or a.name), src, a.name)
                        for a in node.names if a.name != "*")
        if mod is not None:
            facts[mod] = _module_facts(tree, mod, is_pkg, tops, modules)
    made, returns = _link(modules, facts)
    imports: dict[str, dict[ImportKey, tuple[bool, Made]]] = {}
    for mod, found in froms.items():
        for key, src, name in found:
            if name in made.get(src, {}):
                imports.setdefault(mod, {})[key] = (False, made[src][name])
            elif name in returns.get(src, {}):
                imports.setdefault(mod, {})[key] = (True, returns[src][name])
    return _Index({m: o for m, o in made.items() if o}, {m: r for m, r in returns.items() if r},
                  {m: f.bound for m, f in facts.items() if f.bound}, imports, imported)


def project_objects(directory: str, exclude_dirs: set[str] | None = None) -> dict[str, dict[str, str]]:
    """For each module of the project: its module-level names that hold an
    object a third-party call made (``db = SQLAlchemy()``), including the
    ones it imports from other project modules (``from .extensions import
    db``), as {module: {name: "flask_sqlalchemy.SQLAlchemy"}}: the first way
    each was made, when a factory makes it more than one way."""
    excludes = DEFAULT_EXCLUDES | set(exclude_dirs or ())
    return {m: {name: made[0] for name, made in o.items()}
            for m, o in _project_index(directory, excludes).objects.items()}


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
# package's bare name, a dynamic import (importlib.import_module, __import__),
# an import of a package whose objects hand out its names (flask_sqlalchemy
# for sqlalchemy), or an object or function of the project that reaches it
# (``from .extensions import db``, ``app = create_app()``), named in the text.
# A module whose text has none of these can't use the package, so it is
# skipped without being parsed: most files of a large project, for most
# packages. Python reads identifiers NFKC-normalised (``ｄｊａｎｇｏ`` is
# ``django``), so text that isn't ASCII is searched normalised too.

_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


@functools.lru_cache(maxsize=256)
def _mention(tops: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, tops)) + r")(?!\w)")


@functools.lru_cache(maxsize=256)
def _tops(names: tuple[str, ...]) -> tuple[str, ...]:
    """The top-level names a module using ``names`` mentions: theirs, and
    those of the packages whose objects hand out their names (flask_sqlalchemy
    for sqlalchemy: ``db = SQLAlchemy()`` and then ``db.Column``)."""
    tops = {n.split(".")[0] for n in names}
    tops.update(made_by.split(".")[0] for n in names for made_by, _ in _proxies_reaching(n))
    return tuple(sorted(tops))


@functools.lru_cache(maxsize=1024)
def _call_of(names: frozenset[str]) -> re.Pattern[str]:
    """A call of one of ``names``: ``make_db(``, ``ext.make_db (``, the name
    and its bracket apart by a line break or a comment; a ``def`` of one is
    caught too, marked, so it can be told apart."""
    return re.compile(r"(?<!\w)(def[ \t]+)?(?:" + "|".join(map(re.escape, sorted(names)))
                      + r")(?:\s|\\\r?\n|#[^\r\n]*)*\(")


def _calls(source: str, names: set[str]) -> bool:
    pattern = _call_of(frozenset(names))
    return any(not m.group(1) for text in _texts(source) for m in pattern.finditer(text))


def _texts(text: str) -> list[str]:
    return [text] if text.isascii() else [text, unicodedata.normalize("NFKC", text)]


def _may_use(source: str, names: list[str], objects: dict[str, str] | None,
             functions: dict[str, str] | None = None,
             imports: dict[tuple[int, int, str], tuple[bool, str]] | None = None) -> bool:
    """Whether a module could use one of ``names`` (see above). A project
    function only matters to a module that calls it."""
    if not names:
        return False
    # an object is used by its name: ``import saleor.core`` reaches every
    # object under saleor, but only a module saying ``schema`` uses
    # saleor.graphql.api.schema
    held = {local.rpartition(".")[2] for local, made_by in (objects or {}).items() if _made_by(made_by, names)}
    if held and any(_mention(tuple(sorted(held))).search(text) for text in _texts(source)):
        return True
    called = {key.rpartition(".")[2] for key, made_by in (functions or {}).items() if _made_by(made_by, names)}
    for (_, _, local), (is_function, made_by) in (imports or {}).items():
        if _made_by(made_by, names):
            if not is_function:
                return True
            called.add(local)
    if called and _calls(source, called):
        return True
    tops = _tops(tuple(names))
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
    tops = _tops(tuple(names))
    for t in _texts(text):
        if any(top in t for top in tops) or "import_module" in t or "__import__" in t:
            return True
    for m in _JSON_ESCAPE.finditer(text):
        ch = chr(int(m.group(1), 16))
        if ch.isalnum() or ch == "_" or "\ud800" <= ch <= "\udfff":
            return True
    return False


def scan_file(filepath: str, package_name: PackageNames, project_objects: dict[str, str] | None = None,
              source: str | None = None, project_functions: dict[str, str] | None = None,
              project_imports: dict[ImportKey, tuple[bool, str]] | None = None) -> list[Usage]:
    """Scan a single Python file for usages of package_name.

    package_name may be one import name or several (e.g. ``["attr", "attrs"]``).
    ``source`` is the file's text, when it has been read already. The
    ``project_*`` arguments are what the rest of the project tells about the
    file's names: the objects it reaches, the functions it calls and what
    each returns, and what its from-imports of the project bring in.
    """
    names = _as_names(package_name)
    try:
        if source is None:
            with open(filepath, encoding="utf-8", errors="ignore") as f:
                source = f.read()
        if not _may_use(source, names, project_objects, project_functions, project_imports):
            return []
        lines = source.splitlines()
        tree = ast.parse(source, filename=filepath)
    except (SyntaxError, UnicodeDecodeError, ValueError, OSError):
        return []

    outline = _Outline(tree)
    found: list[Usage] = []
    for name in names:
        visitor = PackageVisitor(name, lines, filepath, project_objects, project_functions, project_imports)
        visitor.prepare(tree, outline)
        visitor.visit(tree)
        found.extend(visitor.usages)

    # dedupe by (file, line, attr_chain)
    kept: dict[tuple, Usage] = {}
    deduped: list[Usage] = []
    for u in found:
        key = (u.file, u.line, u.attr_chain)
        if _kept(kept, key, u):
            deduped.append(u)
    return deduped


def _kept(kept: dict[tuple, Usage], key: tuple, u: Usage) -> bool:
    """Keep the first usage of a name on a line. When the line does other
    things with it too ("names.str.upper(); zip(names.str)"), it isn't only
    going on to a member or indexing it."""
    first = kept.get(key)
    if first is None:
        kept[key] = u
        return True
    if first.then != u.then:
        first.then = None
    return False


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
    kept: dict[tuple, Usage] = {}
    for name in names:
        visitor = PackageVisitor(name, lines, filepath)
        visitor.prepare(tree, outline)
        visitor.visit(tree)
        for u in visitor.usages:
            if not _kept(kept, (u.line, u.attr_chain), u):
                continue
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
_KEEP_TEXT = 256 << 20  # characters of source kept in memory while a command reads a project once


def _stat(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino


def _decoded(raw: bytes, errors: str) -> str:
    """``raw`` as open(path, encoding="utf-8", errors=errors).read() gives
    it: newlines, however written, read as \\n."""
    return raw.decode("utf-8", errors).replace("\r\n", "\n").replace("\r", "\n")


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

    def __init__(self, paths: list[str], stats: tuple | None = None, taken: int | None = None,
                 texts: "dict[tuple[str, str], str] | None" = None, kept: list[int] | None = None):
        self.paths = paths
        self.taken = time.time_ns() if taken is None else taken
        self.stats = tuple(_stat(p) for p in paths) if stats is None else stats
        cutoff = self.taken - _RECENT_NS
        self.recent = {p for p, st in zip(paths, self.stats, strict=True) if st is None or max(st[0], st[1]) >= cutoff}
        self.digests: dict[tuple[str, str], bytes] = {}
        self._fingerprint: bytes | None = None
        # what was read, while a command reads the project once (None: read each time)
        self.texts = texts
        self.raw: dict[str, bytes] = {}
        self._kept = kept if kept is not None else [0]
        self._only: dict[tuple[str, ...], _Files] = {}
        self._made: list[_Snapshot] = []  # snapshots of these very files, as read through this object

    def only(self, suffixes: tuple[str, ...]) -> "_Files":
        if suffixes not in self._only:
            keep = [i for i, p in enumerate(self.paths) if p.endswith(suffixes)]
            child = _Files([self.paths[i] for i in keep], tuple(self.stats[i] for i in keep),
                           self.taken, self.texts, self._kept)
            child.raw = self.raw
            self._only[suffixes] = child
        return self._only[suffixes]

    @property
    def fingerprint(self) -> bytes:
        if self._fingerprint is None:
            self._fingerprint = _digest(repr((self.paths, self.stats)))
        return self._fingerprint

    def read(self, path: str, errors: str) -> str:
        if self.texts is None:
            with open(path, encoding="utf-8", errors=errors) as f:
                text = f.read()
        else:  # the file is read once; each way of decoding it, once
            kept = self.texts.get((path, errors))
            if kept is None:
                raw = self.raw.get(path)
                if raw is None:
                    with open(path, "rb") as f:
                        raw = f.read()
                    self._keep(self.raw, path, raw)
                kept = _decoded(raw, errors)
                self._keep(self.texts, (path, errors), kept)
            text = kept
        if path in self.recent:
            self.digests[(path, errors)] = _digest(text)
        return text

    def _keep(self, store: dict, key, value) -> None:
        if self._kept[0] + len(value) <= _KEEP_TEXT:
            store[key] = value
            self._kept[0] += len(value)

    def snapshot(self) -> _Snapshot | None:
        """What to keep with a result computed from these files; None if the
        result can't be reused (a recently changed file wasn't read)."""
        if not self.recent <= {path for path, _ in self.digests}:
            return None
        made = _Snapshot(self.fingerprint, tuple((p, e, d) for (p, e), d in self.digests.items()))
        self._made.append(made)
        return made

    def unchanged_since(self, snapshot: _Snapshot) -> bool:
        if any(made is snapshot for made in self._made):
            return True  # computed from these files as this command read them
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


# While a command runs, every scan of a project uses one listing of its files
# and reads each file once, so every dependency is checked against the same
# code. Listing, stat-ing and opening every file once per dependency made a
# check-all of 69 dependencies on 98 files make 8,451 stat calls and 6,860
# opens: 0.3 s on Linux, about 10 s on a Windows laptop, where those calls
# are slow (an antivirus looks at each open).
_reading: dict[tuple, _Files] = {}
_reading_lock = threading.Lock()
_readers = [0]


@contextmanager
def one_reading():
    """Within this, each project is listed and its files read once, however
    many dependencies are checked (nested uses share the outermost)."""
    with _reading_lock:
        _readers[0] += 1
    try:
        yield
    finally:
        with _reading_lock:
            _readers[0] -= 1
            if not _readers[0]:
                _reading.clear()


def _files(directory: str, excludes: set[str], include_notebooks: bool) -> _Files:
    """The project's source files: the command's one reading of them, if
    one is open (see one_reading), else listed now."""
    key = (os.path.abspath(directory), frozenset(excludes), include_notebooks)
    with _reading_lock:
        reading = _readers[0] > 0
        files = _reading.get(key) if reading else None
    if files is None:
        files = _Files(list(_source_files(directory, excludes, include_notebooks)), texts={} if reading else None)
        if reading:
            with _reading_lock:
                files = _reading.setdefault(key, files)
    return files


def clear_memo() -> None:
    """Forget every remembered result (they are only ever reused for
    unchanged files; this is for tests)."""
    with _index_lock:
        _index_memo.clear()
    with _scan_lock:
        _scan_memo.clear()


def _project_index(directory: str, excludes: set[str], files: _Files | None = None) -> _Index:
    if files is None:
        files = _files(directory, excludes, include_notebooks=False)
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
    with _one_scan_at_a_time, timings.stage("scan"):  # timed once its turn comes
        return _scan_directory(directory, package_name, exclude_dirs, include_notebooks)


def _scan_directory(directory: str, package_name: PackageNames, exclude_dirs: set[str] | None,
                    include_notebooks: bool) -> list[Usage]:
    excludes = DEFAULT_EXCLUDES | set(exclude_dirs or ())
    names = _as_names(package_name)
    files = _files(directory, excludes, include_notebooks)
    key = (os.path.abspath(directory), tuple(names), frozenset(excludes), include_notebooks)
    with _scan_lock:
        kept = _scan_memo.get(key)
    if kept is not None and files.unchanged_since(kept[0]):
        return [_copy(u) for u in kept[1]]

    usages: list[Usage] = []
    index = _project_index(directory, excludes, files.only((".py", ".pyi")))
    # the objects that belong to these names, for the modules that reach them
    # through a module bound to a name (ext.db)
    relevant = _relevant(index.objects, names)
    relevant_functions = _relevant(index.functions, names)
    for fpath in files.paths:
        try:
            if fpath.endswith(".ipynb"):
                usages.extend(scan_notebook(fpath, names, files.read(fpath, "strict")))
            else:
                source = files.read(fpath, "ignore")
                module = _module_name(directory, fpath) if fpath.endswith(".py") else ""
                imports: dict[ImportKey, tuple[bool, str]] = {}
                for at, (is_function, made) in index.imports.get(module, {}).items():
                    made_by = _first_made_by(made, names)
                    if made_by:
                        imports[at] = (is_function, made_by)
                usages.extend(scan_file(fpath, names, index.reached(module, relevant), source,
                                        index.reached(module, relevant_functions), imports or None))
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


