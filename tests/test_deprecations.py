"""Deprecations read from a package's own code (depshift.deprecations): what
counts, what doesn't, how the API diff reports what an upgrade newly
deprecates, and how deep mode matches it against code."""

import textwrap

import pytest

from depshift import project
from depshift.apisurface import APIChange, build_surface, diff_surfaces
from depshift.changelog import ChangeEntry, ChangeReport
from depshift.config import Config
from depshift.precise import match_precise
from depshift.rewrite import plan_migration
from depshift.scanner import scan_file


def surface(src: str, version: str = "2.0", **modules: str):
    sources = {"pkg": [textwrap.dedent(src)]}
    sources.update({f"pkg.{k}": [textwrap.dedent(v)] for k, v in modules.items()})
    return build_surface(version, sources)


# ── what counts as deprecated ─────────────────────────────────────────────────

def test_deprecated_decorators_on_functions_methods_and_classes():
    s = surface('''
        import typing_extensions, warnings
        from sklearn.utils import deprecated

        @typing_extensions.deprecated("`old` is deprecated; use `new` instead.")
        def old(): ...

        @warnings.deprecated("Use :meth:`.Thing.go` instead.")
        def older(): ...

        @deprecated
        class Gone: ...

        class Thing:
            @util.deprecated("1.4", "The ``Thing.stop`` method is deprecated.")
            def stop(self): ...
            @util.deprecated_20(":meth:`.Thing.go`", alternative="go")
            def halt(self): ...
            def go(self): ...
    ''')
    assert s.deprecated == {
        "pkg.old": "`old` is deprecated; use `new` instead.",
        "pkg.older": "Use `Thing.go` instead.",
        "pkg.Gone": "",
        "pkg.Thing.stop": "The ``Thing.stop`` method is deprecated.",
        "pkg.Thing.halt": "use go instead",
    }


def test_a_warning_every_call_raises_deprecates_the_function():
    s = surface('''
        import warnings
        from warnings import warn
        from .errors import PkgDeprecationWarning, PkgDeprecatedSince2

        def a():
            """Docstring first."""
            warnings.warn("a() is deprecated", DeprecationWarning, stacklevel=2)
            return 1

        def b():
            x = compute()
            warn(f"b() is going away, use {x}", FutureWarning)

        def c():
            warnings.warn("c() will go", category=PkgDeprecatedSince2)

        def d():
            warnings.warn("d() will go", RemovedInDjango60Warning)

        def e():
            warnings.warn("e() is deprecated")  # a UserWarning that says so

        def f():
            util.warn_deprecated("f() is deprecated since 2.0", "2.0")
    ''', errors='''
        class PkgDeprecationWarning(DeprecationWarning): ...
        class PkgDeprecatedSince2(PkgDeprecationWarning): ...
    ''')
    assert s.deprecated == {"pkg.a": "a() is deprecated", "pkg.b": "b() is going away, use …",
                            "pkg.c": "c() will go", "pkg.d": "d() will go", "pkg.e": "e() is deprecated",
                            "pkg.f": "f() is deprecated since 2.0"}


def test_warnings_that_are_not_a_deprecation_of_the_function():
    s = surface('''
        import logging, warnings
        logger = logging.getLogger(__name__)

        def sometimes(x):
            if x:
                warnings.warn("x is deprecated", DeprecationWarning)

        def after_return(x):
            if x is None:
                return 0
            warnings.warn("passing x is deprecated", DeprecationWarning)

        def other_category():
            warnings.warn("slow on Windows", RuntimeWarning)

        def user_warning():
            warnings.warn("this may be slow")

        def logged():
            logger.warn("deprecated config")

        def warn_deprecated(msg):
            warnings.warn(msg, DeprecationWarning)  # the package's helper, not a deprecated API

        @overload
        @deprecated("Passing an int is deprecated")
        def f(x: int) -> int: ...
        def f(x): ...

        class P:
            @property
            def size(self): ...
            @size.setter
            @deprecated("setting size is deprecated")
            def size(self, v): ...
    ''')
    assert s.deprecated == {}


def test_a_parameter_the_function_warns_about_when_passed():
    s = surface('''
        import warnings

        def get(url, timeout=None, verify=_NoDefault, n_iter="deprecated", verbose=False, **kwargs):
            if timeout is not None:
                warnings.warn("The 'timeout' argument is deprecated.", DeprecationWarning)
            if verify is not _NoDefault:
                warnings.warn("verify is deprecated, use ssl_context", FutureWarning)
            if n_iter != "deprecated":
                warnings.warn("`n_iter` was deprecated in 1.1", FutureWarning)
            if verbose:
                warnings.warn("verbose is deprecated", DeprecationWarning)  # its value, not passing it
            if "proxies" in kwargs:
                warnings.warn("proxies= is deprecated", DeprecationWarning)
            app = kwargs.pop("app", None)
            if app is not None:
                warnings.warn("The 'app' shortcut is deprecated.", DeprecationWarning)
            if url is not None:
                warnings.warn("This call is deprecated", DeprecationWarning)  # doesn't name url

        class Prop:
            def __get__(self, instance, owner):
                if instance is not None:
                    warnings.warn("Accessing instance.x is deprecated", DeprecationWarning)
    ''')
    assert s.deprecated == {}
    assert sorted(s.deprecated_params["pkg.get"]) == ["app", "n_iter", "proxies", "timeout", "verify"]
    assert "pkg.Prop.__get__" not in s.deprecated_params


def test_parameter_decorators_rename_and_delete():
    s = surface('''
        @_api.rename_parameter("3.6", "s", "size")
        def scatter(x, size=None): ...

        @_api.delete_parameter("3.8", "resize", addendum="It has no effect.")
        def draw(resize=None): ...

        @deprecate_kwarg(old_arg_name="cols", new_arg_name="columns")
        def to_csv(columns=None): ...

        @util.deprecated_params(strategy=("1.4", "The strategy keyword is deprecated."))
        def create_engine(url, **kw): ...
    ''')
    assert s.deprecated_params == {
        "pkg.scatter": {"s": "'s' was renamed to 'size'"},
        "pkg.draw": {"resize": "'resize' is deprecated and will be removed. It has no effect."},
        "pkg.to_csv": {"cols": "'cols' was renamed to 'columns'"},
        "pkg.create_engine": {"strategy": "The strategy keyword is deprecated."},
    }


def test_names_a_module_getattr_warns_about():
    s = surface('''
        import warnings
        _MOVED = {"OldA": "NewA", "OldB": "NewB"}

        def __getattr__(name):
            if name == "ANTIALIAS":
                warnings.warn(f"{name} is deprecated, use LANCZOS", DeprecationWarning)
                return 1
            if name in _MOVED:
                warnings.warn(f"{name!r} is deprecated", DeprecationWarning)
                return 2
            if name == "Gone":
                warnings.warn("Gone was removed", DeprecationWarning)
                raise AttributeError(name)  # a tombstone: not served
            raise AttributeError(name)
    ''')
    assert s.deprecated == {"pkg.ANTIALIAS": "ANTIALIAS is deprecated, use LANCZOS",
                            "pkg.OldA": "'OldA' is deprecated", "pkg.OldB": "'OldB' is deprecated"}


def test_a_name_that_only_warns_before_the_function_raises_is_gone():
    # numpy 2: `np.object` warns, then falls through to an AttributeError
    new = surface('''
        import warnings
        __future_scalars__ = {"str", "object"}
        __former_attrs__ = {"object": "np.object was an alias"}

        def __getattr__(attr):
            if attr in __future_scalars__:
                warnings.warn(f"In the future `np.{attr}` will be a scalar.", FutureWarning)
            if attr in __former_attrs__:
                raise AttributeError(__former_attrs__[attr])
            if attr == "chararray":
                warnings.warn("chararray is deprecated", DeprecationWarning)
                return 1
            raise AttributeError(attr)
    ''', version="2.0")
    assert {"str", "object"}.isdisjoint(new.exports["pkg"]) and "chararray" in new.exports["pkg"]
    assert new.deprecated == {"pkg.chararray": "chararray is deprecated"}
    old = surface("object = object\nstr = str\nchararray = 1", version="1.0")
    assert {c.api: c.kind for c in diff_surfaces(old, new)} == {
        "pkg.object": "removed_attribute", "pkg.str": "removed_attribute", "pkg.chararray": "deprecated"}


@pytest.mark.parametrize("after", ["return globals()['_' + name]", "raise AttributeError(name)"])
def test_a_name_that_warns_and_is_then_served_stays(after):
    # served by the return after the warning, or renamed for a later branch
    s = surface(f'''
        import warnings
        _OLD = {{"Old": "New"}}
        def __getattr__(name):
            if name in _OLD:
                warnings.warn(f"{{name}} is deprecated", DeprecationWarning)
                name = _OLD[name]
            if name == "New":
                return 1
            {after}
    ''')
    assert "Old" in s.exports["pkg"] and s.deprecated == {"pkg.Old": "Old is deprecated"}


# ── what an upgrade newly deprecates ──────────────────────────────────────────

def test_the_diff_reports_only_what_the_upgrade_newly_deprecates():
    old = surface('''
        @deprecated("was already deprecated")
        def stale(): ...
        def fresh(a=None): ...
        def plain(): ...
        class Model:
            def dict(self): ...
    ''', version="1.0")
    new = surface('''
        @deprecated("was already deprecated")
        def stale(): ...
        @deprecated("`fresh` is deprecated; use `plain` instead.")
        def fresh(a=None):
            if a is not None:
                warnings.warn("a is deprecated", DeprecationWarning)
        def plain(): ...
        @deprecated("new in 2.0 and deprecated already")
        def brand_new(): ...
        class Model:
            @deprecated("The `dict` method is deprecated; use `model_dump` instead.")
            def dict(self): ...
    ''')
    found = {(c.kind, c.api, c.param): c for c in diff_surfaces(old, new)}
    assert set(found) == {("deprecated", "pkg.fresh", None), ("deprecated_param", "pkg.fresh", "a"),
                          ("deprecated", "pkg.Model.dict", None)}
    assert found["deprecated", "pkg.fresh", None].replacement == "plain"
    assert found["deprecated", "pkg.Model.dict", None].member_of == "Model"
    assert found["deprecated", "pkg.Model.dict", None].replacement == "model_dump"
    assert found["deprecated", "pkg.fresh", None].detail == \
        "'pkg.fresh' is deprecated in 2.0: `fresh` is deprecated; use `plain` instead."


def test_a_renamed_parameter_is_deprecated_not_removed():
    old = surface("def scatter(x, s=None): ...", version="1.0")
    new = surface('''
        @_api.rename_parameter("3.6", "s", "size")
        def scatter(x, size=None): ...
    ''')
    kinds = {(c.kind, c.param) for c in diff_surfaces(old, new)}
    assert ("removed_param", "s") not in kinds and ("deprecated_param", "s") in kinds


def test_a_deprecation_in_a_private_module_is_reported_where_code_reaches_it():
    """pytest's yield_fixture is defined in _pytest.fixtures, httpx's URL in
    httpx._urls: code uses pytest.yield_fixture and httpx.URL(...).raw."""
    def build(version, deprecate):
        dec = '@deprecated("use fixture instead")\n' if deprecate else ""
        prop = '    @property\n    @deprecated("URL.raw is deprecated.")\n' if deprecate else "    @property\n"
        return build_surface(version, {
            "pkg": ["from pkg._fixtures import yield_fixture\nfrom pkg._urls import URL\n"],
            "pkg._fixtures": [f"{dec}def yield_fixture(): ...\n"],
            "pkg._urls": [f"class URL:\n{prop}    def raw(self): ...\n"],
            "pkg._internal": [f"{dec}def helper(): ...\n"],
        })
    found = {(c.api, c.member_of) for c in diff_surfaces(build("1.0", False), build("2.0", True))}
    assert found == {("pkg.yield_fixture", None), ("pkg.URL.raw", "URL")}


# ── matching code ─────────────────────────────────────────────────────────────

def _risks(tmp_path, code, old_src, new_src):
    changes = diff_surfaces(surface(old_src, version="1.0"), surface(new_src))
    path = tmp_path / "app.py"
    path.write_text(textwrap.dedent(code), encoding="utf-8")
    return match_precise(scan_file(str(path), "pkg"), changes, "pkg")


OLD = '''
    def fetch(url, timeout=None): ...
    class Client:
        def __init__(self, app=None): ...
        def send(self): ...
    def __getattr__(name):
        if name == "LEGACY":
            return 1
        raise AttributeError(name)
'''
NEW = '''
    import warnings
    @deprecated("`fetch` is deprecated; use `get` instead.")
    def fetch(url, timeout=None):
        if timeout is not None:
            warnings.warn("timeout is deprecated", DeprecationWarning)
    class Client:
        def __init__(self, app=None):
            warnings.warn("Client is deprecated; use `AsyncClient` instead.", DeprecationWarning)
        def send(self): ...
    def __getattr__(name):
        if name == "LEGACY":
            warnings.warn("LEGACY is deprecated", DeprecationWarning)
            return 1
        raise AttributeError(name)
'''


def test_uses_of_deprecated_apis_are_deprecated_findings(tmp_path):
    risks = _risks(tmp_path, '''
        from pkg import fetch, Client, LEGACY
        import pkg
        fetch("u", timeout=3)
        c = Client()
        c.send()
        pkg.fetch("u")
    ''', OLD, NEW)
    got = sorted((r.usage.line, r.change.kind, r.change.param, r.severity) for r in risks)
    assert got == [
        (2, "deprecated", None, "deprecated"),  # importing LEGACY: its module's __getattr__ warns
        (4, "deprecated", None, "deprecated"),
        (4, "deprecated_param", "timeout", "deprecated"),
        (5, "deprecated", None, "deprecated"),  # Client(): its __init__ warns
        (7, "deprecated", None, "deprecated"),
    ]
    # importing fetch or Client doesn't warn; c.send() is not deprecated
    assert {r.usage.attr_chain for r in risks if r.usage.line == 2} == {"pkg.LEGACY"}


# ── deep mode inside a check (as in tests/test_project.py) ────────────────────

PKG = "fakepkg"  # not installed anywhere, so the project's files decide its version


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "requirements.txt").write_text(f"{PKG}==1.0.0\n")
    (tmp_path / "app.py").write_text(f"import {PKG}\n{PKG}.old_api(1)\n{PKG}.kept()\n")
    return tmp_path


@pytest.fixture
def fake_pypi(monkeypatch):
    when = [{"upload_time": "2026-01-01T00:00:00", "yanked": False}]
    info = {"info": {"version": "2.0.0"}, "releases": dict.fromkeys(("1.0.0", "1.1.0", "1.2.0", "2.0.0"), when)}
    monkeypatch.setattr(project, "get_pypi_info", lambda package, fresh=False: info)
    return info


def notes(*entries):
    report = ChangeReport(list(entries), ["changelog"], [], versions_read=["2.0.0"])
    report.history = list(entries)
    return lambda *a, **k: report


def test_deep_check_verifies_notes_that_deprecate_what_the_code_deprecates(proj, fake_pypi, monkeypatch):
    noted = ChangeEntry("deprecated", f"{PKG}.old_api", "``old_api`` is deprecated.", "1.2.0", confidence="high")
    monkeypatch.setattr(project, "collect_changes", notes(noted))
    monkeypatch.setattr(project, "get_api_changes", lambda *a: [
        APIChange("deprecated", f"{PKG}.old_api", f"'{PKG}.old_api' is deprecated in 2.0.0"),
        APIChange("deprecated", f"{PKG}.kept", f"'{PKG}.kept' is deprecated in 2.0.0: use `fresh` instead.",
                  replacement="fresh"),
    ])
    monkeypatch.setattr(project, "get_return_types", lambda *a: {})
    r = project.run_check(PKG, "2.0.0", str(proj), None, Config(), deep=True)
    by_line = {x["line"]: x for x in r["risks"]}
    assert r["deprecated_count"] == 2 and r["breaking_count"] == 0
    # the notes' finding stays, verified by the code; the code alone found kept()
    assert by_line[2]["change_description"] == noted.description and by_line[2]["precise"]
    assert by_line[3]["severity"] == "deprecated" and by_line[3]["precise"] and by_line[3]["replacement"] == "fresh"


def test_what_the_notes_say_breaks_stays_breaking(proj, fake_pypi, monkeypatch):
    removed = ChangeEntry("removed", f"{PKG}.old_api", "Removed ``old_api``.", "2.0.0", confidence="high")
    monkeypatch.setattr(project, "collect_changes", notes(removed))
    monkeypatch.setattr(project, "get_api_changes",
                        lambda *a: [APIChange("deprecated", f"{PKG}.old_api", "deprecated")])
    monkeypatch.setattr(project, "get_return_types", lambda *a: {})
    r = project.run_check(PKG, "2.0.0", str(proj), None, Config(), deep=True)
    assert [(x["line"], x["severity"], bool(x.get("precise"))) for x in r["risks"]] == [(2, "breaking", False)]


def test_migrate_leaves_deprecations_alone(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("from pkg import fetch\nfetch('u', timeout=3)\n", encoding="utf-8")
    new = surface(NEW)
    changes = diff_surfaces(surface(OLD, version="1.0"), new)
    plan = plan_migration(scan_file(str(path), "pkg"), changes, new, "pkg", [])
    assert plan.fixes == [] and plan.manual == []
