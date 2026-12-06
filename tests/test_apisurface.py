"""Tests for the API surface extractor and differ."""

import ast

from depshift.apisurface import (
    APISurface,
    FuncSig,
    _collect,
    _is_public_api,
    _module_path,
    _sdist_rel_path,
    _SurfaceVisitor,
    _wheel_rel_path,
    diff_surfaces,
)

# ── _is_public_api ────────────────────────────────────────────────────────────

def test_public_module_is_public():
    assert _is_public_api("requests.auth") is True


def test_private_module_is_not_public():
    assert _is_public_api("requests._compat") is False


def test_dunder_is_public():
    assert _is_public_api("requests.__version__") is True


def test_nested_private_not_public():
    assert _is_public_api("pkg.sub._internal.func") is False


# ── _SurfaceVisitor ───────────────────────────────────────────────────────────

def parse_visitor(source: str, module="pkg") -> _SurfaceVisitor:
    tree = ast.parse(source)
    v = _SurfaceVisitor(module)
    v.visit(tree)
    return v


def test_visitor_extracts_function():
    v = parse_visitor("def get(url, verify=True): pass")
    assert "get" in v.functions
    assert "url" in v.functions["get"].params
    assert "verify" in v.functions["get"].params


def test_visitor_extracts_class():
    v = parse_visitor("class Session: pass")
    assert "Session" in v.classes


def test_visitor_extracts_method():
    v = parse_visitor("class Session:\n    def get(self, url): pass")
    assert "Session" in v.classes
    assert "Session.get" in v.functions


def test_visitor_skips_private():
    v = parse_visitor("def _internal(): pass\ndef public(): pass")
    assert "_internal" not in v.functions
    assert "public" in v.functions


def test_visitor_detects_async():
    v = parse_visitor("async def fetch(url): pass")
    assert v.functions["fetch"].is_async is True


def test_visitor_detects_varargs():
    v = parse_visitor("def func(*args): pass")
    assert v.functions["func"].has_varargs is True


def test_visitor_detects_kwargs():
    v = parse_visitor("def func(**kw): pass")
    assert v.functions["func"].has_kwargs is True


# ── diff_surfaces ─────────────────────────────────────────────────────────────

def make_surface(version: str, funcs: dict, modules=None, classes=None) -> APISurface:
    s = APISurface(version=version)
    s.modules = set(modules or ["pkg"])
    s.classes = set(classes or [])
    for name, params in funcs.items():
        s.functions[name] = FuncSig(name=name, params=params)
    return s


def test_diff_removed_function():
    old = make_surface("1.0", {"pkg.get": ["url", "verify"]})
    new = make_surface("2.0", {})
    changes = diff_surfaces(old, new)
    kinds = [c.kind for c in changes]
    assert "removed_function" in kinds


def test_diff_removed_param():
    old = make_surface("1.0", {"pkg.get": ["url", "verify"]})
    new = make_surface("2.0", {"pkg.get": ["url"]})
    changes = diff_surfaces(old, new)
    param_changes = [c for c in changes if c.kind == "removed_param"]
    assert len(param_changes) == 1
    assert param_changes[0].param == "verify"


def test_diff_no_change():
    old = make_surface("1.0", {"pkg.get": ["url"]})
    new = make_surface("2.0", {"pkg.get": ["url"]})
    changes = diff_surfaces(old, new)
    assert len(changes) == 0


def test_diff_kwargs_accept_forgives_param_removal():
    old = make_surface("1.0", {"pkg.get": ["url", "verify"]})
    s = make_surface("2.0", {"pkg.get": ["url"]})
    s.functions["pkg.get"].has_kwargs = True
    changes = diff_surfaces(old, s)
    param_changes = [c for c in changes if c.kind == "removed_param"]
    assert len(param_changes) == 0


def test_diff_removed_class():
    old = make_surface("1.0", {}, classes=["pkg.OldClass"])
    new = make_surface("2.0", {})
    changes = diff_surfaces(old, new)
    class_changes = [c for c in changes if c.kind == "removed_class"]
    assert len(class_changes) == 1


def test_diff_skips_private():
    old = make_surface("1.0", {"pkg._internal": ["x"]})
    new = make_surface("2.0", {})
    changes = diff_surfaces(old, new)
    assert len(changes) == 0


# ── archive layout -> module paths ───────────────────────────────────────────



def test_wheel_paths_use_real_import_name():
    # PyYAML ships `yaml/`, not `pyyaml/`
    assert _module_path(_wheel_rel_path("yaml/__init__.py")) == "yaml"
    assert _module_path(_wheel_rel_path("yaml/loader.py")) == "yaml.loader"
    assert _wheel_rel_path("PyYAML-6.0.dist-info/RECORD") is None


def test_wheel_data_purelib():
    assert _wheel_rel_path("pkg-1.0.data/purelib/pkg/a.py") == "pkg/a.py"
    assert _wheel_rel_path("pkg-1.0.data/scripts/tool") is None


def test_single_module_distribution():
    assert _module_path("six.py") == "six"


def test_extension_modules_and_stubs():
    assert _module_path("_yaml.cpython-311-x86_64-linux-gnu.so") == "_yaml"
    assert _module_path("pkg/core.pyi") == "pkg.core"
    sources, exts = _collect([("pkg/fast.cp311-win_amd64.pyd", b""), ("pkg/__init__.pyi", b"def f(): ...")])
    assert "pkg.fast" in exts and "pkg" in sources


def test_sdist_src_layout_and_skips():
    assert _sdist_rel_path("foo-1.0/src/foo/api.py") == "foo/api.py"
    assert _sdist_rel_path("foo-1.0/foo/api.py") == "foo/api.py"
    assert _sdist_rel_path("foo-1.0/setup.py") is None
    assert _sdist_rel_path("foo-1.0/tests/test_api.py") is None


def test_diff_removed_method_on_surviving_class():
    old = make_surface("1.0", {"pkg.Draw.textsize": ["self", "text"]}, classes=["pkg.Draw"])
    new = make_surface("2.0", {}, classes=["pkg.Draw"])
    changes = diff_surfaces(old, new)
    assert [c.api for c in changes if c.kind == "removed_function"] == ["pkg.Draw.textsize"]


def test_diff_ignores_removed_dunder():
    old = make_surface("1.0", {"pkg.__getattr__": ["name"]})
    new = make_surface("2.0", {})
    assert diff_surfaces(old, new) == []


# ── stub-only and meta-packages ───────────────────────────────────────────────

def test_stub_package_folders_are_the_module_they_describe():
    from depshift.apisurface import _module_path
    assert _module_path("requests-stubs/__init__.pyi") == "requests"
    assert _module_path("requests-stubs/adapters.pyi") == "requests.adapters"
    assert _module_path("my-pkg/x.py") is None  # not an identifier, not -stubs


def test_stub_distributions_name_the_modules_they_type():
    from depshift.names import import_names_for
    assert import_names_for("types-requests") == ["requests"]
    assert import_names_for("pandas-stubs") == ["pandas"]


def test_meta_package_uses_its_exactly_pinned_dependency(monkeypatch):
    from depshift import apisurface as ap
    info = {"meta": {"info": {"requires_dist": ["meta-core==2.0", "other>=1", "dev==1; extra == 'dev'"]}}}
    monkeypatch.setattr(ap, "get_pypi_version_info", lambda p, v: info.get(p, {"info": {}}))
    core = ap.build_surface("2.0", {"meta": ["def run(a): pass\n"]})
    seen = []

    def fake_extract(name, ver, _follow=True):
        seen.append((name, ver, _follow))
        return core if name == "meta-core" else None

    monkeypatch.setattr(ap, "extract_surface", fake_extract)
    surf = ap._surface_of_pinned_deps("meta", "2.0")
    assert seen == [("meta-core", "2.0", False)]  # one level, == pins only, no extras
    assert "meta.run" in surf.functions and surf.version == "2.0"


def test_diff_keyword_only_only_when_no_positional_takes_its_place():
    """pandas 3's ``reindex(labels=None, *, index=None, ...)`` still takes the
    one positional argument ``reindex(index=None, columns=None)`` did;
    matplotlib's ``Ellipse(xy, width, height, *, angle=0)`` doesn't take a
    fourth."""
    old = make_surface("0.18", {"pkg.DataFrame.reindex": ["self", "index", "columns"],
                                "pkg.Ellipse.__init__": ["self", "xy", "width", "height", "angle"]},
                       classes=["pkg.DataFrame", "pkg.Ellipse"])
    new = make_surface("3.1", {"pkg.DataFrame.reindex": ["self", "labels", "index", "columns"],
                               "pkg.Ellipse.__init__": ["self", "xy", "width", "height", "angle"]},
                       classes=["pkg.DataFrame", "pkg.Ellipse"])
    new.functions["pkg.DataFrame.reindex"].kwonly = ["index", "columns"]
    new.functions["pkg.Ellipse.__init__"].kwonly = ["angle"]
    found = {(c.api, c.param, c.position) for c in diff_surfaces(old, new) if c.kind == "became_keyword_only"}
    assert found == {("pkg.DataFrame.reindex", "columns", 1), ("pkg.Ellipse.__init__", "angle", 3)}


def test_diff_methods_of_a_class_that_moved():
    """scikit-learn: ``DictVectorizer`` moved from ``dict_vectorizer`` to
    ``_dict_vectorizer`` and is still imported from ``feature_extraction``;
    its ``get_feature_names`` went in 1.2. Methods are compared where the
    class lives now."""
    from depshift.precise import match_precise
    from depshift.scanner import Usage
    old = make_surface("0.17", {"pkg.fe.dict_vectorizer.DictVectorizer.get_feature_names": ["self"],
                                "pkg.fe.dict_vectorizer.DictVectorizer.fit": ["self", "X"]},
                       modules=["pkg", "pkg.fe", "pkg.fe.dict_vectorizer"],
                       classes=["pkg.fe.dict_vectorizer.DictVectorizer"])
    old.exports = {"pkg.fe": {"DictVectorizer"}}
    new = make_surface("1.9", {"pkg.fe._dict_vectorizer.DictVectorizer.get_feature_names_out": ["self"],
                               "pkg.fe._dict_vectorizer.DictVectorizer.fit": ["self", "X", "y"]},
                       modules=["pkg", "pkg.fe", "pkg.fe._dict_vectorizer"],
                       classes=["pkg.fe._dict_vectorizer.DictVectorizer"])
    new.exports = {"pkg.fe": {"DictVectorizer"}}
    changes = diff_surfaces(old, new)
    gone = [c for c in changes if c.kind == "removed_function"]
    assert [(c.api.rsplit(".", 1)[-1], c.member_of) for c in gone] == [("get_feature_names", "DictVectorizer")]
    assert gone[0].detail == "'DictVectorizer.get_feature_names()' was removed in 1.9"
    uses = [Usage("app.py", n, chain, chain, "function_call")
            for n, chain in enumerate(("pkg.fe.DictVectorizer.get_feature_names", "pkg.fe.DictVectorizer.fit"), 1)]
    assert [r.usage.attr_chain for r in match_precise(uses, changes, "pkg")] == [
        "pkg.fe.DictVectorizer.get_feature_names"]


def test_diff_a_method_moved_to_a_private_base_is_still_there():
    """scikit-learn 1.x: ``PCA.transform`` and ``KMeans.predict`` live on
    ``_BasePCA`` and ``_BaseKMeans``. A private base's methods are inherited."""
    from depshift.apisurface import build_surface
    old = build_surface("0.17", {"pkg": ["class PCA:\n    def transform(self, X): ...\n    def fit(self, X): ...\n"]})
    new = build_surface("1.9", {"pkg": ["class _BasePCA:\n    def transform(self, X): ...\n\n"
                                        "class PCA(_BasePCA):\n    def fit(self, X): ...\n"]})
    assert diff_surfaces(old, new) == []


def test_diff_a_removed_method_reaches_the_subclasses_that_inherited_it():
    """scikit-learn 1.2: ``get_feature_names`` went from ``CountVectorizer``,
    and ``TfidfVectorizer(CountVectorizer)`` had only ever inherited it. A
    subclass with its own (then or now) keeps it."""
    from depshift.apisurface import build_surface
    from depshift.precise import match_precise
    from depshift.scanner import Usage
    old = build_surface("0.17", {"pkg.text": [
        "class CountVectorizer:\n    def get_feature_names(self): ...\n\n"
        "class TfidfVectorizer(CountVectorizer):\n    pass\n\n"
        "class Hashing(CountVectorizer):\n    def get_feature_names(self): ...\n\n"
        "class Later(CountVectorizer):\n    pass\n"]})
    new = build_surface("1.9", {"pkg.text": [
        "class CountVectorizer:\n    def get_feature_names_out(self): ...\n\n"
        "class TfidfVectorizer(CountVectorizer):\n    pass\n\n"
        "class Hashing(CountVectorizer):\n    def get_feature_names(self): ...\n\n"
        "class Later(CountVectorizer):\n    def get_feature_names(self): ...\n"]})
    gone = [c for c in diff_surfaces(old, new) if c.kind == "removed_function"]
    assert [(c.api, sorted(c.inherited_by)) for c in gone] == [("pkg.text.CountVectorizer.get_feature_names",
                                                                ["TfidfVectorizer"])]
    uses = [Usage("app.py", n, f"pkg.text.{cls}.get_feature_names", f"pkg.text.{cls}.get_feature_names",
                  "function_call") for n, cls in enumerate(("CountVectorizer", "TfidfVectorizer", "Hashing", "Later"))]
    assert [r.usage.attr_chain.split(".")[2] for r in match_precise(uses, gone, "pkg")] == [
        "CountVectorizer", "TfidfVectorizer"]
