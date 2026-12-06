"""Tests for the changelog-based analyzer."""

import textwrap

from depshift.analyzer import analyze, match_usage_to_change, normalize_api
from depshift.changelog import ChangeEntry
from depshift.scanner import Usage, scan_file


def make_usage(attr_chain: str, usage_type: str = "function_call") -> Usage:
    return Usage(
        file="test.py", line=1, code=f"{attr_chain}()",
        attr_chain=attr_chain, usage_type=usage_type,
    )


def make_change(kind: str, api: str, version: str = "2.0") -> ChangeEntry:
    return ChangeEntry(
        kind=kind, api=api,
        description=f"{kind} {api}",
        version=version,
    )


# ── normalize_api ─────────────────────────────────────────────────────────────

def test_normalize_api_strips_parens():
    assert normalize_api("requests.get()", "requests") == "requests.get"


def test_normalize_api_lowercases():
    assert normalize_api("requests.get", "requests") == "requests.get"


def test_normalize_api_prepends_package():
    result = normalize_api("get", "requests")
    assert result == "requests.get"


# ── match_usage_to_change ─────────────────────────────────────────────────────

def test_direct_match_removed():
    usage = make_usage("requests.get")
    change = make_change("removed", "requests.get")
    risk = match_usage_to_change(usage, change, "requests")
    assert risk is not None
    assert risk.severity == "breaking"


def test_direct_match_deprecated():
    usage = make_usage("requests.packages")
    change = make_change("deprecated", "requests.packages")
    risk = match_usage_to_change(usage, change, "requests")
    assert risk is not None
    assert risk.severity == "deprecated"


def test_no_match_different_api():
    usage = make_usage("requests.get")
    change = make_change("removed", "requests.post")
    risk = match_usage_to_change(usage, change, "requests")
    assert risk is None


def test_child_match():
    usage = make_usage("requests.packages.urllib3")
    change = make_change("removed", "requests.packages")
    risk = match_usage_to_change(usage, change, "requests")
    assert risk is not None


# ── a change inside something the line uses ───────────────────────────────────

def _flagged(tmp_path, code, package, api):
    """(line, code, severity) of each line flagged for ``api`` being removed."""
    path = tmp_path / "app.py"
    path.write_text(textwrap.dedent(code))
    risks, _ = analyze(scan_file(str(path), package), [make_change("removed", api)], package)
    return sorted((r.usage.line, r.usage.code, r.severity) for r in risks)


def test_importing_a_module_is_not_using_each_member(tmp_path):
    # every plt.<name> the code uses is a line of its own
    code = """\
        import matplotlib.pyplot as plt
        from matplotlib import offsetbox
        plt.figure()
        offsetbox.AnnotationBbox(None, (0, 0))
    """
    assert _flagged(tmp_path, code, "matplotlib", "matplotlib.pyplot.register_cmap") == []
    assert _flagged(tmp_path, code, "matplotlib", "matplotlib.offsetbox.bbox_artist") == []


def test_the_member_the_code_uses_is_flagged(tmp_path):
    code = """\
        import matplotlib.pyplot as plt
        plt.register_cmap("x", None)
    """
    assert _flagged(tmp_path, code, "matplotlib", "matplotlib.pyplot.register_cmap") == [
        (2, 'plt.register_cmap("x", None)', "breaking")]


def test_a_star_import_or_a_module_passed_on_may_use_any_member(tmp_path):
    # the names a star import brings in aren't recorded; draw() may call
    # offsetbox.bbox_artist
    code = """\
        from matplotlib.pyplot import *
        from matplotlib import offsetbox
        register_cmap("x", None)
        draw(offsetbox)
    """
    assert _flagged(tmp_path, code, "matplotlib", "matplotlib.pyplot.register_cmap") == [
        (1, "from matplotlib.pyplot import *", "warning")]
    assert _flagged(tmp_path, code, "matplotlib", "matplotlib.offsetbox.bbox_artist") == [
        (4, "draw(offsetbox)", "warning")]


def test_an_object_used_for_another_member_does_not_use_this_one(tmp_path):
    # Series.str.__iter__ removed: names.str.capitalize() doesn't iterate,
    # nor does making the Series or slicing names.str; "for ch in
    # names.str" and zip() do, also next to another use on the line
    code = """\
        import pandas as pd
        names = pd.Series(["a"])
        names.str.capitalize()
        for ch in names.str:
            pass
        zip(names.str, names.str.upper())
        names.str[0:3]
        names.str.upper(); zip(names.str)
    """
    assert _flagged(tmp_path, code, "pandas", "pandas.Series.str.__iter__") == [
        (4, "for ch in names.str:", "warning"),
        (6, "zip(names.str, names.str.upper())", "warning"),
        (8, "names.str.upper(); zip(names.str)", "warning"),
    ]
    # slicing is what changed
    assert _flagged(tmp_path, code, "pandas", "pandas.Series.str.__getitem__") == [
        (4, "for ch in names.str:", "warning"),
        (6, "zip(names.str, names.str.upper())", "warning"),
        (7, "names.str[0:3]", "warning"),
        (8, "names.str.upper(); zip(names.str)", "warning"),
    ]


def test_what_a_call_returned_used_for_another_member(tmp_path):
    # "DataFrame.groupby.aggregate" changed: .sum() on what groupby returned
    # is a usage of its own and isn't aggregate; a kept or indexed result may
    # be used for anything
    code = """\
        import pandas as pd
        df = pd.DataFrame({"a": [1]})
        df.groupby("key").sum()
        g = df.groupby("key")
        g.aggregate("sum")
        df.groupby("key")["a"].mean()
    """
    assert _flagged(tmp_path, code, "pandas", "pandas.DataFrame.groupby.aggregate") == [
        (4, 'g = df.groupby("key")', "warning"),
        (5, 'g.aggregate("sum")', "breaking"),
        (6, 'df.groupby("key")["a"].mean()', "warning"),
    ]


# ── analyze ───────────────────────────────────────────────────────────────────

def test_analyze_returns_risks_and_safe():
    usages = [
        make_usage("requests.get"),
        make_usage("requests.post"),
        make_usage("requests.Session"),
    ]
    changes = [
        make_change("removed", "requests.get"),
    ]
    risks, safe = analyze(usages, changes, "requests")
    assert len(risks) == 1
    assert risks[0].usage.attr_chain == "requests.get"
    assert len(safe) == 2


def test_analyze_no_changes_all_safe():
    usages = [make_usage("requests.get"), make_usage("requests.post")]
    risks, safe = analyze(usages, [], "requests")
    assert len(risks) == 0
    assert len(safe) == 2


def test_analyze_sort_order():
    usages = [make_usage("flask.deprecated_thing"), make_usage("flask.removed_thing")]
    changes = [
        make_change("deprecated", "flask.deprecated_thing"),
        make_change("removed", "flask.removed_thing"),
    ]
    risks, _ = analyze(usages, changes, "flask")
    # breaking should come first
    assert risks[0].severity == "breaking"
