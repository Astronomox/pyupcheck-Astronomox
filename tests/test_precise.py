"""Tests for argument-level precise risk matching."""


from depshift.apisurface import APIChange
from depshift.precise import _short_name, _usage_callable, match_precise
from depshift.scanner import Usage


def make_usage(attr_chain: str, kwargs=None, usage_type="function_call") -> Usage:
    return Usage(
        file="test.py", line=1,
        code=f"{attr_chain}()",
        attr_chain=attr_chain,
        usage_type=usage_type,
        kwargs=kwargs or [],
    )


def make_change(kind: str, api: str, param=None) -> APIChange:
    return APIChange(
        kind=kind, api=api,
        detail=f"{kind} {api}",
        param=param,
    )


# ── helpers ───────────────────────────────────────────────────────────────────

def test_short_name():
    assert _short_name("requests.auth.HTTPBasicAuth") == "HTTPBasicAuth"


def test_usage_callable():
    u = make_usage("requests.get")
    assert _usage_callable(u) == "get"


# ── removed function ──────────────────────────────────────────────────────────

def test_removed_function_flagged():
    usage = make_usage("requests.get")
    change = make_change("removed_function", "requests.get")
    risks = match_precise([usage], [change], "requests")
    assert len(risks) == 1
    assert risks[0].severity == "breaking"


def test_removed_function_not_used_not_flagged():
    usage = make_usage("requests.post")
    change = make_change("removed_function", "requests.get")
    risks = match_precise([usage], [change], "requests")
    assert len(risks) == 0


# ── removed parameter ─────────────────────────────────────────────────────────

def test_removed_param_flagged_when_kwarg_used():
    usage = make_usage("requests.get", kwargs=["url", "verify"])
    change = make_change("removed_param", "requests.get", param="verify")
    risks = match_precise([usage], [change], "requests")
    assert len(risks) == 1
    assert risks[0].reason.startswith("You pass 'verify='")


def test_removed_param_not_flagged_when_kwarg_not_used():
    usage = make_usage("requests.get", kwargs=["url", "timeout"])
    change = make_change("removed_param", "requests.get", param="verify")
    risks = match_precise([usage], [change], "requests")
    assert len(risks) == 0


def test_removed_param_not_flagged_when_no_kwargs():
    usage = make_usage("requests.get", kwargs=[])
    change = make_change("removed_param", "requests.get", param="verify")
    risks = match_precise([usage], [change], "requests")
    assert len(risks) == 0


def test_multiple_removed_params_each_flagged():
    usage = make_usage("requests.get", kwargs=["verify", "cert", "timeout"])
    changes = [
        make_change("removed_param", "requests.get", param="verify"),
        make_change("removed_param", "requests.get", param="cert"),
    ]
    risks = match_precise([usage], changes, "requests")
    assert len(risks) == 2


# ── removed class ─────────────────────────────────────────────────────────────

def test_removed_class_flagged():
    usage = make_usage("requests.Session", usage_type="attribute_access")
    change = make_change("removed_class", "requests.Session")
    risks = match_precise([usage], [change], "requests")
    assert len(risks) == 1


# ── multiple usages ───────────────────────────────────────────────────────────

def test_multiple_usages_only_affected_flagged():
    usages = [
        make_usage("requests.get", kwargs=["verify"]),
        make_usage("requests.post", kwargs=["json"]),
        make_usage("requests.Session"),
    ]
    changes = [make_change("removed_param", "requests.get", param="verify")]
    risks = match_precise(usages, changes, "requests")
    assert len(risks) == 1
    assert risks[0].usage.attr_chain == "requests.get"


def test_no_changes_no_risks():
    usages = [make_usage("requests.get", kwargs=["verify"])]
    risks = match_precise(usages, [], "requests")
    assert len(risks) == 0


def test_no_usages_no_risks():
    changes = [make_change("removed_function", "requests.get")]
    risks = match_precise([], changes, "requests")
    assert len(risks) == 0


def test_short_name_does_not_cross_packages():
    usage = make_usage("flask.get")
    change = make_change("removed_function", "requests.get")
    assert match_precise([usage], [change], "flask") == []


def test_reexported_name_matches_within_package():
    # requests.get is defined in requests.api
    usage = make_usage("requests.get")
    change = make_change("removed_function", "requests.api.get")
    assert len(match_precise([usage], [change], "requests")) == 1


def test_removed_module_matches_by_prefix_only():
    change = make_change("removed_module", "requests.compat")
    hit = make_usage("requests.compat.urlparse")
    miss = make_usage("requests.utils.compat")
    risks = match_precise([hit, miss], [change], "requests")
    assert [r.usage.attr_chain for r in risks] == ["requests.compat.urlparse"]


def test_namespace_packages_are_separate():
    # google.protobuf's removal must not match a google.cloud usage
    usage = make_usage("google.cloud.storage.Message")
    change = make_change("removed_class", "google.protobuf.Message")
    assert match_precise([usage], [change], ["google.protobuf"]) == []
    hit = make_usage("google.protobuf.Message")
    assert len(match_precise([hit], [change], ["google.protobuf"])) == 1


# ── a name shared with something removed ─────────────────────────────────────

def _surface(version, functions=(), classes=(), modules=("pkg",), exports=None):
    from depshift.apisurface import APISurface, FuncSig
    s = APISurface(version=version, modules=set(modules), classes=set(classes))
    s.functions = {f: FuncSig(name=f, params=[]) for f in functions}
    s.exports = {m: set(names) for m, names in (exports or {}).items()}
    return s


def test_a_method_is_not_a_removed_function_of_the_same_name():
    """pandas 0.18 -> 3.1 with --deep: ``pandas.core.common.isnull`` went, and
    ``Series.isnull``, ``df.index`` and ``Index.union`` were reported as
    breaking with it. Only the paths the old version had match."""
    from depshift.apisurface import diff_surfaces
    mods = ("pkg", "pkg.core", "pkg.core.common", "pkg.core.missing", "pkg.core.series", "pkg.io.constants")
    old = _surface("1.0", ["pkg.core.common.isnull", "pkg.core.series.Series.isnull"],
                   ["pkg.core.series.Series", "pkg.io.constants.index"], mods,
                   {"pkg": {"isnull", "Series"}})
    new = _surface("2.0", ["pkg.core.missing.isnull", "pkg.core.series.Series.isnull"],
                   ["pkg.core.series.Series"], [m for m in mods if m != "pkg.core.common"],
                   {"pkg": {"isnull", "Series"}})
    changes = diff_surfaces(old, new)
    usages = [make_usage("pkg.Series.isnull"), make_usage("pkg.read_csv.index", usage_type="attribute_access"),
              make_usage("pkg.DataFrame.index", usage_type="attribute_access"), make_usage("pkg.isnull"),
              make_usage("pkg.io.constants.index")]
    hit = {r.usage.attr_chain for r in match_precise(usages, changes, "pkg")}
    # pkg.isnull still works; only the removed class's own path breaks
    assert hit == {"pkg.io.constants.index"}


def test_a_re_export_the_old_version_had_still_matches():
    """``requests.get`` is ``requests.api.get``: removing it breaks both paths.
    So does ``numpy.product``, whose re-export NumPy 1.26 builds at run time
    (``__all__ += fromnumeric.__all__``): any module of the old version can
    have re-exported it."""
    from depshift.apisurface import diff_surfaces
    old = _surface("1.0", ["requests.api.get"], modules=("requests", "requests.api"),
                   exports={"requests": {"get"}})
    new = _surface("2.0", modules=("requests", "requests.api"))
    changes = diff_surfaces(old, new)
    hit = match_precise([make_usage("requests.get"), make_usage("requests.Session.get")], changes, "requests")
    assert [r.usage.attr_chain for r in hit] == ["requests.get"]
    old = _surface("1.26", ["numpy.core.fromnumeric.product"],
                   modules=("numpy", "numpy.core", "numpy.core.fromnumeric"))
    new = _surface("2.0", modules=("numpy", "numpy.core", "numpy.core.fromnumeric"))
    hit = match_precise([make_usage("numpy.product"), make_usage("numpy.ndarray.product")],
                        diff_surfaces(old, new), "numpy")
    assert [r.usage.attr_chain for r in hit] == ["numpy.product"]


def test_uses_of_an_object_made_by_something_removed(tmp_path):
    """``gmm = GMM(...)`` is reported; ``gmm.predict_proba(X)``, what it
    returned and the fit in ``GMM(...).fit(X)`` use that object and don't
    reach GMM again. A method gone from a class that is still there is still
    reported through an object of it."""
    import textwrap

    from depshift.scanner import scan_file
    path = tmp_path / "app.py"
    path.write_text(textwrap.dedent("""\
        from sklearn.mixture import GMM
        from sklearn.cross_validation import cross_val_score
        from sklearn.linear_model import Ridge
        gmm = GMM(n_components=4).fit(X)
        probs = gmm.predict_proba(X)
        probs.max(1)
        scores = cross_val_score(model, X, y)
        scores.mean()
        r = Ridge()
        r.old_method()
    """))
    changes = [
        APIChange(kind="removed_export", api="sklearn.mixture.GMM", detail="'GMM' can no longer be imported"),
        APIChange(kind="removed_module", api="sklearn.cross_validation", detail="module removed"),
        APIChange(kind="removed_function", api="sklearn.linear_model.Ridge.old_method", detail="method removed",
                  member_of="Ridge"),
    ]
    found = sorted((r.usage.line, r.usage.attr_chain)
                   for r in match_precise(scan_file(str(path), "sklearn"), changes, "sklearn"))
    assert found == [
        (1, "sklearn.mixture.GMM"),
        (2, "sklearn.cross_validation.cross_val_score"),
        (4, "sklearn.mixture.GMM"),
        (7, "sklearn.cross_validation.cross_val_score"),
        (10, "sklearn.linear_model.Ridge.old_method"),
    ]
