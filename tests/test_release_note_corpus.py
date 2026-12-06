"""Release-note readings checked against 138 real upgrades (Django, Flask,
NumPy, pandas, SQLAlchemy, matplotlib, JAX, pydantic, pytest, scikit-learn
and others), each note compared with what the project actually did. Every
case below is a note, or the shape of one, that was read wrong before:
an API reported removed that wasn't, a removal missed, a parameter turned
into the owner of its own function."""

import time

from depshift.analyzer import match_usage_to_change
from depshift.changelog import (
    _promote_named_removals,
    _promote_scheduled_removals,
    _promote_swept_deprecations,
)
from depshift.release_notes import (
    _SWEEP,
    ChangeEntry,
    _classify_item,
    _members_of,
    parse_changelog_text,
)
from depshift.scanner import Usage


def read(note: str, section: str | None = None, version: str = "2.0") -> dict[str, tuple[str, str]]:
    """{api: (kind, confidence)} for one note."""
    return {e.api: (e.kind, e.confidence) for e in _classify_item(note, section, version)}


def call(chain: str, code: str = "", kwargs=(), positional: int = 0) -> Usage:
    return Usage("app.py", 1, code or chain, chain, "function_call",
                 call_args=[f"pos:{positional}"], kwargs=list(kwargs))


def attr(chain: str) -> Usage:
    return Usage("app.py", 1, chain, chain, "attribute_access")


# ── what kind of change ───────────────────────────────────────────────────────

def test_a_removal_still_to_come_is_a_deprecation():
    """JAX 0.3.15: read as removed, which put "removed in 0.4.24" alarms on
    APIs that were still there."""
    assert read("``jax.foo`` is deprecated and will be removed in a future release.")["jax.foo"][0] == "deprecated"
    assert read("``bar`` is scheduled for removal.")["bar"][0] == "deprecated"


def test_a_removal_to_come_stays_a_deprecation_under_a_removals_heading():
    """astropy 6.0: "``Reader`` will be removed." under API changes."""
    assert read("``Reader`` will be removed. Instead supply the equivalent ``format`` argument.",
                "removed")["Reader"][0] == "deprecated"


def test_removing_from_the_docs_is_not_an_api_removal():
    """flask-sqlalchemy: dropping something from the docs blocked a real
    promotion as if the API had gone."""
    assert not parse_changelog_text("- Removed ``SQLALCHEMY_FOO`` from the documentation examples.", "3.0")


def test_removing_something_at_run_time_is_not_a_removal():
    """Flask 2.0: "Include ``samesite`` and ``secure`` options when removing
    the session cookie" became a removal of secure.samesite."""
    assert read("Include ``samesite`` and ``secure`` options when removing the session cookie. :pr:`3726`") == {}


def test_no_longer_takes_a_parameter():
    """Flask 2.1: every flask.json call was flagged breaking."""
    assert read("``json`` functions no longer take an ``encoding`` parameter.") == {"json.encoding": ("removed", "high")}
    assert read("The setting no longer takes effect.") == {}


def test_myst_roles_are_read_like_rest_roles():
    """JAX writes {func}`jax.numpy.sort`."""
    found = read("The `kind` argument to {func}`jax.numpy.sort` and {func}`jax.numpy.argsort` is deprecated.")
    assert set(found) == {"jax.numpy.sort.kind", "jax.numpy.argsort.kind"}
    (entry,) = _classify_item("{func}`jax.nn.normalize` is deprecated. Use {func}`jax.nn.standardize` instead.",
                              None, "0.3.5")
    assert entry.api == "jax.nn.normalize" and entry.replacement == "jax.nn.standardize"


def test_prose_shorthand_is_not_an_api():
    """pyparsing "Removed Py2.x support", NumPy's "e.g." in prose."""
    assert "Py2.x" not in read("Removed Py2.x support and other deprecated features.")
    assert not {"e.g", "i.e"} & set(read("Removed things that were deprecated, e.g. old_func and i.e. stuff."))


# ── lists and their introductions ─────────────────────────────────────────────

def test_this_includes_continues_the_sentence_before():
    text = ("Deprecated functions have been removed. This includes:\n\n"
            "- ``old_a``\n- ``old_b``\n")
    apis = {e.api: e.kind for e in parse_changelog_text(text, "2.0")}
    assert apis.get("old_a") == "removed" and apis.get("old_b") == "removed"


def test_an_item_can_open_with_where_its_names_live():
    """JAX 0.4.24: "From ``jax.core``: ``a``, ``b``" under a removal list."""
    text = ("The following deprecated APIs were removed:\n\n"
            "- From ``jax.core``: ``non_negative_dim``, ``DimSize``\n")
    assert {e.api for e in parse_changelog_text(text, "0.4.24")} >= {"jax.core.non_negative_dim", "jax.core.DimSize"}


def test_a_parameter_removed_from_a_list_of_functions():
    """Django 5.0: "The ``is_dst`` argument is removed from:" then the functions."""
    text = ("The ``is_dst`` argument is removed from:\n\n"
            "- ``QuerySet.datetimes()``\n- ``django.utils.timezone.make_aware()``\n")
    apis = {e.api for e in parse_changelog_text(text, "5.0")}
    assert apis == {"QuerySet.datetimes.is_dst", "django.utils.timezone.make_aware.is_dst"}


def test_an_item_that_says_something_itself_stands_alone():
    """SQLAlchemy 2.0's long list: only the items that say nothing complete
    their parent's sentence."""
    text = ("Changes to the ORM, including:\n\n"
            "- ``Query.from_self()`` is removed.\n")
    assert {e.api: e.kind for e in parse_changelog_text(text, "2.0")} == {"Query.from_self": "removed"}


def test_examples_of_what_was_removed():
    """SQLAlchemy 2.0: "remove all pre-2.0 behaviors ..., including, but not
    limited to:" then "The ``.bind`` attribute and parameter from
    :class:`.MetaData`, :class:`.Table`". MetaData itself stays."""
    text = ("Migrated the codebase to remove all pre-2.0 behaviors and architectures that were previously "
            "noted as deprecated for removal in 2.0, including, but not limited to:\n\n"
            "* The ``.bind`` attribute and parameter from :class:`.MetaData`,\n"
            "  :class:`.Table`, and from all DDL/DML/DQL elements\n")
    found = {e.api: (e.kind, e.confidence) for e in parse_changelog_text(text, "2.0.0b1")}
    assert found == {"MetaData.bind": ("removed", "medium"), "Table.bind": ("removed", "medium")}
    bind = next(e for e in parse_changelog_text(text, "2.0.0b1") if e.api == "MetaData.bind")
    assert match_usage_to_change(call("sqlalchemy.MetaData", "MetaData()"), bind, "sqlalchemy") is None
    passing = call("sqlalchemy.MetaData", "MetaData(bind=engine)", ["bind"])
    assert match_usage_to_change(passing, bind, "sqlalchemy").severity == "breaking"


def test_examples_of_where_it_happened_are_not_what_changed():
    text = ("The ``axis`` argument is deprecated in several functions, including:\n\n"
            "- ``first_fn()``\n")
    assert {e.api for e in parse_changelog_text(text, "2.0")} == {"first_fn.axis"}


def test_a_change_block_heading_ends_with_its_block():
    """SQLAlchemy's ``.. change::`` blocks: a "**Synopsis**"-style line in
    one block was the heading of every later block, and Query.join's
    removal read as a deprecation. What goes is passing strings: join
    itself stays, so its calls are worth a look, not broken."""
    text = (".. change::\n    :tags: orm\n\n    Some setup.\n\n    **Deprecated**\n\n"
            "    ``Foo.bar`` is now a no-op.\n\n"
            ".. change::\n    :tags: orm\n\n"
            "    The :meth:`_orm.Query.join` method no longer accepts strings for relationship names.\n")
    join = [e for e in parse_changelog_text(text, "2.0") if e.api == "_orm.Query.join"]
    assert join and join[0].kind == "removed" and join[0].confidence == "low"


def test_what_no_longer_supports_something_stays():
    """pydantic 2.0: "`Field` no longer supports arbitrary keyword arguments"
    flagged every Field as removed; marshmallow 3.0.0b18 writes "``prefix``
    parameter or ``Schema`` class is removed" for Schema's prefix."""
    assert read("`Field` no longer supports arbitrary keyword arguments to be added to the JSON schema.")[
        "Field"][1] == "low"
    assert read("``foo`` is no longer supported.")["foo"] == ("removed", "high")
    # a way of calling it that breaks is still the API's change
    assert read("``@pytest.fixture`` no longer supports positional arguments, pass all arguments by keyword "
                "instead.")["pytest.fixture"] == ("removed", "high")
    found = read("``Retry`` no longer supports ``method_whitelist``.")
    assert found["Retry"][1] == "low" and found["method_whitelist"][1] != "low"
    assert read("``prefix`` parameter or ``Schema`` class is removed (:issue:`991`). The same can be achieved "
                "using a ``@post_dump`` method.") == {"Schema.prefix": ("removed", "medium")}


# ── members and their holders ─────────────────────────────────────────────────

def test_members_named_by_their_class():
    """matplotlib 3.6: "the ``font_family`` ... attributes of ``TexManager``"."""
    found = read("The ``font_family`` and ``font_families`` attributes of ``TexManager`` are deprecated.")
    assert found == {"TexManager.font_family": ("deprecated", "medium"),
                     "TexManager.font_families": ("deprecated", "medium")}


def test_members_of_several_holders():
    found = read("The ``a`` and ``b`` methods of ``X`` and ``Y`` are removed.")
    assert set(found) == {"X.a", "Y.a", "X.b", "Y.b"}


def test_an_object_named_in_lower_case_leaves_the_members_bare():
    """Flask: "properties on ``app``" is a Flask instance, which code names
    Flask; app.use_x_sendfile would never match flask.Flask.use_x_sendfile."""
    assert set(read("The ``use_x_sendfile`` and ``env`` properties on ``app`` are deprecated.")) == \
        {"use_x_sendfile", "env"}


def test_members_of_a_module_of_classes_stay_bare():
    """matplotlib: "attributes of ``axisartist`` classes" names no owner."""
    assert set(read("The ``grid_info`` attribute of ``axisartist`` classes is deprecated.")) == {"grid_info"}


def test_rest_plural_of_a_class():
    """matplotlib writes `.Locator`\\s for "Locators"."""
    found = read("The ``set_locs`` methods of `.Locator`\\s and `.Formatter`\\s are deprecated.")
    assert set(found) == {"Locator.set_locs", "Formatter.set_locs"}


def test_a_wildcard_member_is_no_api():
    """JAX: "the `define_*_state` methods of {data}`jax.config`"."""
    assert set(read("The `define_*_state` methods of {data}`jax.config` are removed.")) <= {"unknown"}


def test_members_given_as_examples_after_their_holder():
    """SQLAlchemy 2.0: methods on :class:`_sql.Select` such as ..."""
    found = read('Legacy "in-place mutator" methods on :class:`_sql.Select` such as ``append_whereclause()``, '
                 "``append_order_by()`` etc are removed.")
    assert set(found) == {"_sql.Select.append_whereclause", "_sql.Select.append_order_by"}


def test_every_member_phrase_of_a_note():
    """matplotlib 3.6: two phrases, and parameters "and/or attributes"."""
    found = read("The ``window`` or ``win`` parameters and/or attributes of ``NavigationToolbar2Tk``, "
                 "``NavigationToolbar2GTK3``, and the ``lastrect`` attribute of ``NavigationToolbar2Tk`` "
                 "have been removed.")
    assert set(found) == {"NavigationToolbar2Tk.window", "NavigationToolbar2GTK3.window", "NavigationToolbar2Tk.win",
                          "NavigationToolbar2GTK3.win", "NavigationToolbar2Tk.lastrect"}
    assert {c for _, c in found.values()} == {"medium"}


def test_a_long_list_of_names_reads_fast():
    """One regex for the whole run backtracked for 17 s on a NumPy item."""
    line = ", ".join(f"``name_{i}``" for i in range(300)) + " and more were changed in some way"
    start = time.perf_counter()
    assert _members_of(line) is None
    read(line)
    assert time.perf_counter() - start < 1.0


def test_any_list_of_names_reads_fast():
    """Twenty names then "have been removed" took 2 s, forty never finished:
    "``a``, ``b``" also read as "``a`", "`, `", "`b``", and a space between
    names as many ways to split it. Each shape here is linear now; the old
    reading of sixty names would not finish."""
    start = time.perf_counter()
    for spans in ([f"``n{i}``" for i in range(60)], [f":func:`n{i}`" for i in range(60)],
                  [f"``n{i}=1``" for i in range(60)]):
        for join in (", ", " ", " and ", "/", ", or "):
            for head, tail in (("", " have been removed."), ("Deprecated ", " in ``foo`` are deprecated."),
                               ("", " parameters are deprecated."), ("The ", " were changed in some way"),
                               ("", " to ``Y``")):
                read(head + join.join(spans) + tail, "removed")
    assert time.perf_counter() - start < 20


# ── parameters and their owners ───────────────────────────────────────────────

def test_a_hook_then_its_parameter():
    """pytest 8: ":hook:`pytest_ignore_collect` - the ``path`` parameter"
    gave path.pytest_ignore_collect."""
    found = read(":hook:`pytest_ignore_collect` - the ``path`` parameter - use ``collection_path`` instead.",
                 "deprecated")
    assert set(found) == {"pytest_ignore_collect.path"}


def test_owners_then_their_parameters():
    """bleach 6: "``bleach.clean``, ``Cleaner``: the ``tags`` and
    ``protocols`` arguments were changed"."""
    found = read("``bleach.clean``, ``bleach.sanitizer.Cleaner``: the ``tags`` and ``protocols`` arguments "
                 "were changed from lists to sets.", "removed")
    assert set(found) == {"bleach.clean.tags", "bleach.clean.protocols",
                          "bleach.sanitizer.Cleaner.tags", "bleach.sanitizer.Cleaner.protocols"}
    assert {c for _, c in found.values()} == {"high"}


def test_the_parameter_named_alone_is_not_an_owner():
    assert set(read("The ``startdir`` parameter is deprecated.")) == {"startdir"}


def test_names_listed_before_options_are_the_options():
    """xgboost, scikit-learn, Flask: "``a`` and ``b`` options" read as b's options."""
    assert set(read("The ``predictor`` and ``use_gpu`` parameters are removed.")) == {"predictor", "use_gpu"}


def test_a_type_of_argument_is_not_its_owner():
    """pyOpenSSL 23: "``cryptography``'s ``x509.CertificateRevocationList`` arguments"."""
    found = read("Changed ``OpenSSL.crypto.X509Store.add_crl`` to also accept ``cryptography``'s "
                 "``x509.CertificateRevocationList`` arguments in addition to the now deprecated "
                 "``OpenSSL.crypto.CRL`` arguments.")
    assert "x509.CertificateRevocationList.cryptography" not in found
    assert found["OpenSSL.crypto.CRL"] == ("deprecated", "medium")


def test_an_owner_then_its_parameter_side_by_side():
    """Werkzeug 2.3: "The ``Map`` ``charset`` parameter and
    ``Request.url_charset`` property are deprecated" gave charset.Map."""
    assert read("The ``Map`` ``charset`` parameter and ``Request.url_charset`` property are deprecated.") == {
        "Map.charset": ("deprecated", "medium"), "Request.url_charset": ("deprecated", "medium")}


def test_a_parameter_of_several_functions():
    found = read("The ``even`` argument of ``simpson`` and ``cumulative_simpson`` has been removed.")
    assert set(found) == {"simpson.even", "cumulative_simpson.even"}


def test_every_parameter_of_a_list():
    """JAX 0.4.21: "Passing the `condition`, `x`, and `y` parameters to
    `jax.numpy.where` by keyword arguments has been deprecated"."""
    found = read("Passing the `condition`, `x`, and `y` parameters to `jax.numpy.where` by keyword arguments "
                 "has been deprecated, to match `numpy.where`.")
    assert found == {f"jax.numpy.where.{p}": ("deprecated", "medium") for p in ("condition", "x", "y")}


def test_whose_method_the_parameter_belongs_to():
    """scikit-learn 1.3: "The `sample_weight` parameter in `predict` for
    :meth:`cluster.KMeans.predict`" flagged every KMeans.predict call."""
    found = read("|API| The `sample_weight` parameter in `predict` for :meth:`cluster.KMeans.predict` and "
                 ":meth:`cluster.MiniBatchKMeans.predict` is now deprecated and will be removed in v1.5.")
    assert found == {"cluster.KMeans.predict.sample_weight": ("deprecated", "medium"),
                     "cluster.MiniBatchKMeans.predict.sample_weight": ("deprecated", "medium")}


def test_a_parameter_removed_from_a_function_and_its_methods():
    """pandas 2.0: the top-level factorize was lost."""
    found = read("Removed ``na_sentinel`` argument from :func:`factorize`, :meth:`.Index.factorize`, and "
                 ":meth:`.ExtensionArray.factorize` (:issue:`47157`)", "removed")
    assert set(found) == {"factorize.na_sentinel", "Index.factorize.na_sentinel", "ExtensionArray.factorize.na_sentinel"}


def test_some_parameters_of_a_function_are_not_the_function():
    """Flask 2.2: "Some parameters in ``send_file`` and
    ``send_from_directory`` were renamed" flagged every send_file call."""
    found = read("Some parameters in ``send_file`` and ``send_from_directory`` were renamed in 2.0. "
                 "The deprecation period for the old names is extended to 2.2.")
    assert {c for _, c in found.values()} == {"low"}


def test_parameters_of_each_clause_go_to_their_own_function():
    """pandas 2.0: "``levels`` and ``codes`` from :meth:`MultiIndex.copy`"
    became Index.levels.dtype and the like."""
    found = read("Remove arguments ``names`` and ``dtype`` from :meth:`Index.copy` and ``levels`` and ``codes`` "
                 "from :meth:`MultiIndex.copy` (:issue:`35853`)", "removed")
    assert set(found) == {"Index.copy.names", "Index.copy.dtype", "MultiIndex.copy.levels", "MultiIndex.copy.codes"}
    found = read("Deprecated unused arguments ``encoding`` and ``verbose`` in :meth:`Series.to_excel` and "
                 ":meth:`DataFrame.to_excel` (:issue:`47912`)")
    assert found == {f"{o}.to_excel.{p}": ("deprecated", "medium")
                     for o in ("Series", "DataFrame") for p in ("encoding", "verbose")}


def test_a_replacement_is_not_the_owner_of_the_parameter():
    """pandas 2.0: "use :meth:`PeriodIndex.to_timestamp` instead" got the
    removed ``how``; "use ``lineterminator`` instead" got line_terminator."""
    assert set(read("Removed argument ``how`` from :meth:`PeriodIndex.astype`, use "
                    ":meth:`PeriodIndex.to_timestamp` instead (:issue:`37982`)", "removed")) == {"PeriodIndex.astype.how"}
    assert set(read("Removed argument ``line_terminator`` from :meth:`DataFrame.to_csv` and :meth:`Series.to_csv`, "
                    "use ``lineterminator`` instead (:issue:`45302`)", "removed")) == {
        "DataFrame.to_csv.line_terminator", "Series.to_csv.line_terminator"}


def test_what_the_note_names_before_the_parameter():
    """pandas 2.0: the attributes before "and argument ``freq`` from" were lost."""
    found = read("Removed deprecated :attr:`Timestamp.freq`, :attr:`Timestamp.freqstr` and argument ``freq`` from "
                 "the :class:`Timestamp` constructor and :meth:`Timestamp.fromordinal` (:issue:`14146`)", "removed")
    assert set(found) == {"Timestamp.freq", "Timestamp.freqstr", "Timestamp.fromordinal.freq"}


def test_a_renamed_parameter_belongs_to_the_classes_after_it():
    """scikit-learn 1.2: "Rename ... `base_estimator` to `estimator` in
    :class:`X`" made the new name the owner (estimator.base_estimator)."""
    found = read("|Enhancement| Rename parameter `base_estimator` to `estimator` in "
                 ":class:`linear_model.RANSACRegressor` to improve readability and consistency.")
    assert set(found) == {"linear_model.RANSACRegressor.base_estimator"}
    found = read("|API| Rename the constructor parameter `base_estimator` to `estimator` in the following classes: "
                 ":class:`ensemble.BaggingClassifier`, :class:`ensemble.BaggingRegressor`.")
    assert set(found) == {"ensemble.BaggingClassifier.base_estimator", "ensemble.BaggingRegressor.base_estimator"}


def test_a_method_of_a_class():
    """scikit-learn 1.3: the whole LearningCurveDisplay was reported deprecated."""
    found = read("|API| The parameter `log_scale` in the method `plot` of the class "
                 ":class:`model_selection.LearningCurveDisplay` has been deprecated in 1.3 and will be removed in 1.5.")
    assert found == {"model_selection.LearningCurveDisplay.plot.log_scale": ("deprecated", "medium")}


def test_passing_a_value_to_a_function():
    """matplotlib 3.8, Django 4.1: "passing ``keep_empty=True`` to
    `.backend_pdf.PdfPages`" flagged every PdfPages."""
    found = read("A zero-page pdf is not valid, thus passing ``keep_empty=True`` to `.backend_pdf.PdfPages` and "
                 "`.backend_pgf.PdfPages`, and the ``keep_empty`` attribute of these classes, are deprecated.")
    assert set(found) == {"backend_pdf.PdfPages.keep_empty", "backend_pgf.PdfPages.keep_empty"}
    found = read("The ability to pass ``nulls_first=False`` or ``nulls_last=False`` to ``Expression.asc()`` and "
                 "``Expression.desc()`` methods, and the ``OrderBy`` expression is deprecated. Use ``None`` instead.")
    assert found == {f"Expression.{m}.{p}": ("deprecated", "medium")
                     for m in ("asc", "desc") for p in ("nulls_first", "nulls_last")}
    # matched only where the value is passed
    entry = _classify_item("The ability to pass ``nulls_first=False`` to ``Expression.asc()`` is deprecated.",
                           None, "4.1")[0]
    assert match_usage_to_change(call("django.db.models.F.asc", kwargs=["nulls_first"]), entry, "django")
    assert match_usage_to_change(call("django.db.models.F.asc"), entry, "django") is None


def test_advice_to_pass_a_value_is_not_the_change():
    """urllib3 2.0, pandas 2.1: "Instead pass ``chunked=True`` to
    ``HTTPConnection.request()``" put the deprecation on the advice."""
    found = read("Deprecated ``HTTPConnection.request_chunked()`` method which will be removed in urllib3 v2.1.0. "
                 "Instead pass ``chunked=True`` to ``HTTPConnection.request()``.")
    assert found["HTTPConnection.request_chunked"] == ("deprecated", "medium")
    assert "HTTPConnection.request.chunked" not in found
    found = read("Parsing datetimes with mixed time zones is deprecated and shows a warning unless user passes "
                 "``utc=True`` to :func:`to_datetime` (:issue:`50887`)", "deprecated")
    assert "to_datetime.utc" not in found


def test_a_parameter_of_an_undocumented_method():
    """Django 4.1: "The ``object`` argument of undocumented
    ``ModelAdmin.log_addition()``, ``log_change()``" reported the methods removed."""
    found = read("The ``object`` argument of undocumented ``ModelAdmin.log_addition()``, ``log_change()``, and "
                 "``log_deletion()`` methods is renamed to ``obj``.")
    assert set(found) == {f"ModelAdmin.{m}.object" for m in ("log_addition", "log_change", "log_deletion")}
    found = read("The ``where_class`` property of ``django.db.models.sql.query.Query`` and the ``where_class`` "
                 "argument to the private ``get_extra_restriction()`` methods of ``ForeignObject`` and "
                 "``ForeignObjectRel`` are removed.")
    assert found == {"django.db.models.sql.query.Query.where_class": ("removed", "medium"),
                     "ForeignObject.get_extra_restriction.where_class": ("removed", "medium"),
                     "ForeignObjectRel.get_extra_restriction.where_class": ("removed", "medium")}


def test_how_arguments_are_passed_stays_on_the_callable():
    """Django 5.0: the positional arguments of BaseConstraint are what
    changes; the analyzer then flags only calls that pass them positionally."""
    assert set(read("Passing positional arguments ``name`` and ``violation_error_message`` to "
                    ":class:`~django.db.models.BaseConstraint` is deprecated in favor of keyword-only arguments.")) == {
        "django.db.models.BaseConstraint"}


def test_old_names_replaced_by_new_ones():
    """Flask 2.2: the new names were reported removed, and send_from_directory's
    filename was put on send_file."""
    found = {e.api: e.replacement for e in _classify_item(
        "Old names for some ``send_file`` parameters have been removed. ``download_name`` replaces "
        "``attachment_filename``, ``max_age`` replaces ``cache_timeout``, and ``etag`` replaces ``add_etags``. "
        "Additionally, ``path`` replaces ``filename`` in ``send_from_directory``.", None, "2.2.0")}
    assert found == {"send_file.attachment_filename": "download_name", "send_file.cache_timeout": "max_age",
                     "send_file.add_etags": "etag", "send_from_directory.filename": "path"}
    assert read("``pass_context`` replaces ``contextfunction``.", "deprecated") == {
        "contextfunction": ("deprecated", "high")}


# ── what the note is about ────────────────────────────────────────────────────

def test_an_ordinary_word_is_a_subject_only_as_code():
    """Flask 2.0.1: "Registering the same blueprint with the same name
    multiple times is deprecated" made ``name`` (an option) deprecated."""
    found = read("``register_blueprint`` takes a ``name`` option to change the (pre-dotted) name the blueprint "
                 "is registered with. Registering the same blueprint with the same name multiple times is "
                 "deprecated. :issue:`1091`")
    assert found["name"][1] == "low"


def test_names_are_case_sensitive():
    """SQLAlchemy 2.0: "connections removed" made Connection removed."""
    found = read(':class:`_engine.Engine` and :class:`_engine.Connection` now use the new 2.0 style of working, '
                 'which includes "autobegin", library level autocommit removed, subtransactions and "branched" '
                 "connections removed")
    assert found["_engine.Connection"][1] == "low"


def test_plain_dotted_names_are_code():
    """networkx 3.0 writes names without backticks."""
    assert read("Remove deprecated function nx.info (#5759)")["nx.info"] == ("removed", "medium")
    assert read("Remove networkx.testing subpackage (#5782)")["networkx.testing"] == ("removed", "medium")


def test_a_name_inside_a_longer_path_is_not_that_name():
    """matplotlib 3.6: matplotlib.cbook.deprecation was deprecated, not matplotlib.cbook."""
    found = read("The module ``matplotlib.cbook.deprecation`` was previously deprecated in Matplotlib 3.4, "
                 "along with deprecation-related API in ``matplotlib.cbook``.")
    assert found["matplotlib.cbook"][1] == "low" and found["matplotlib.cbook.deprecation"][1] == "medium"
    assert read("The ``matplotlib.tri.*`` submodules are deprecated.  All functionality is available in "
                "``matplotlib.tri`` directly.")["matplotlib.tri"][1] == "low"


def test_using_an_api_is_deprecated_unless_under_a_condition():
    """sentry-sdk 2.0 and matplotlib 3.6."""
    assert read("Using the `Hub` directly as well as using hub-based APIs has been deprecated.")["Hub"] == \
        ("deprecated", "medium")
    assert read("Calling  `~.get_path_collection_extents` with an empty *offsets* parameter has an ambiguous "
                "interpretation and is therefore deprecated.")["get_path_collection_extents"][1] == "low"


def test_ways_of_calling_an_api_are_not_the_api():
    """SQLAlchemy 2.0: "Legacy forms of :func:`_sql.select` removed" flagged every select()."""
    found = read('Legacy forms of :func:`_sql.select` removed, including ``select([cols])``, the "whereclause" '
                 "and keyword parameters of ``some_table.select()``.")
    assert found["_sql.select"][1] == "low"


def test_what_the_explanation_says_is_gone():
    """pydantic 2: "`field`: this argument used to be a `ModelField` object,
    which was a quasi-internal class that no longer exists"."""
    text = ("Some of these arguments have been removed from `@field_validator` in Pydantic V2:\n\n"
            "* `field`: this argument used to be a `ModelField` object, which was a quasi-internal class "
            "that no longer exists in Pydantic V2.\n")
    found = {e.api: (e.kind, e.confidence) for e in parse_changelog_text(text, "2.0")}
    assert found["field_validator.field"][0] == "removed" and found["ModelField"] == ("removed", "high")


def test_a_change_to_how_an_api_is_called():
    """matplotlib 3.7: "All parameters to ``MultiCursor`` starting from
    *useblit* are becoming keyword-only" is about MultiCursor, not low."""
    note = ("All parameters to ``MultiCursor`` starting from *useblit* are becoming keyword-only "
            "(passing them positionally is deprecated).")
    (entry,) = _classify_item(note, None, "3.7.0")
    assert entry.api == "MultiCursor" and entry.confidence != "low"
    positional = call("matplotlib.widgets.MultiCursor", "MultiCursor(c, axes, True)", positional=3)
    keywords = call("matplotlib.widgets.MultiCursor", "MultiCursor(c, axes, useblit=True)", ["useblit"], positional=2)
    assert match_usage_to_change(positional, entry, "matplotlib") is not None
    assert match_usage_to_change(call("matplotlib.widgets.MultiCursor", "MultiCursor(canvas=c)", ["canvas"]),
                                 entry, "matplotlib") is None
    assert match_usage_to_change(keywords, entry, "matplotlib") is not None  # axes is still positional


def test_a_bare_name_the_explanation_prefers_over_a_dotted_one():
    """flask-sqlalchemy 3.0: the setting was dropped for the advice's db.session.commit."""
    found = read("``SQLALCHEMY_COMMIT_ON_TEARDOWN`` is deprecated. It can cause various design issues that are "
                 "difficult to debug. Call ``db.session.commit()`` directly instead.")
    assert found["SQLALCHEMY_COMMIT_ON_TEARDOWN"] == ("deprecated", "medium")
    assert found["db.session.commit"][1] == "low"


def test_a_bare_name_only_where_the_note_opens_with_it():
    """matplotlib 3.6, tornado, Django 5.0: keeping bare subjects put alarms
    on Text, TCPServer and GET."""
    assert set(read("``Text.get_prop_tup`` is removed with no replacements (because the `.Text` class cannot "
                    "know whether a backend needs to update cache e.g. its glyph cache).")) == {"Text.get_prop_tup"}
    assert set(read("Multi-process `.TCPServer.bind`/`.TCPServer.start` is deprecated. See `.TCPServer` docs "
                    "for supported alternatives.")) == {"TCPServer.bind", "TCPServer.start"}
    assert set(read("Support for logging out via ``GET`` requests in the ``django.contrib.auth.views.LogoutView`` "
                    "and ``django.contrib.auth.views.logout_then_login()`` is removed.")) == {
        "django.contrib.auth.views.LogoutView", "django.contrib.auth.views.logout_then_login"}
    assert read("The ``cookie_jar`` attribute is deprecated. ``http.cookiejar`` is no longer used for storage.")[
        "cookie_jar"] == ("deprecated", "medium")


def test_a_bare_name_listed_after_a_dotted_one_lives_beside_it():
    """Flask 2.3, Werkzeug 2.3, Django 4.0."""
    assert set(read("The ``json.htmlsafe_dumps`` and ``htmlsafe_dump`` functions are removed.")) == {
        "json.htmlsafe_dumps", "json.htmlsafe_dump"}
    assert set(read("The methods ``WWWAuthenticate.set_basic`` and ``set_digest`` are deprecated.")) == {
        "WWWAuthenticate.set_basic", "WWWAuthenticate.set_digest"}
    # not what Sphinx resolves elsewhere ("`.Index`"), nor a name the note
    # already gave on its own
    found = read("Deprecated allowing non-standard inputs in :func:`take`, pass either a ``numpy.ndarray``, "
                 ":class:`.ExtensionArray`, :class:`.Index`, or :class:`.Series` (:issue:`52981`)")
    assert not {"numpy.ExtensionArray", "numpy.Index", "numpy.Series"} & set(found)
    found = read("`upcaseTokens` and `downcaseTokens` - convert to using `pyparsing_common.upcaseTokens` and "
                 "`downcaseTokens`", "removed")
    assert "pyparsing_common.downcaseTokens" not in found


def test_the_holder_then_its_members():
    """SciPy 1.11: "The `scipy.signal` functions ``bspline``, ``quadratic`` &
    ``cubic`` are deprecated" deprecated all of scipy.signal."""
    found = read("The `scipy.signal` functions ``bspline``, ``quadratic`` & ``cubic`` are deprecated and will be "
                 "removed in SciPy 1.13.")
    assert found == {f"scipy.signal.{f}": ("deprecated", "medium") for f in ("bspline", "quadratic", "cubic")}
    assert set(read("Deprecated ``core.internals`` members ``Block``, ``ExtensionBlock``, and ``DatetimeTZBlock``, "
                    "use public APIs instead (:issue:`55139`)")) == {
        "core.internals.Block", "core.internals.ExtensionBlock", "core.internals.DatetimeTZBlock"}


def test_what_will_not_be_removed():
    """Click 8.0: "A custom directory will not be removed automatically"
    read as a removal of CLIRunner.isolated_filesystem."""
    assert not read("Control the location of the temporary directory created by `CLIRunner.isolated_filesystem` by "
                    "passing `temp_dir`. A custom directory will not be removed automatically.")


def test_a_new_home_is_the_replacement():
    """jsonschema 4.19: the recommended import was reported deprecated."""
    entries = _classify_item("Importing the ``Validator`` protocol directly from the package root is deprecated. "
                             "Import it from ``jsonschema.protocols.Validator`` instead.", None, "4.19.0")
    assert [(e.api, e.kind, e.replacement) for e in entries] == [
        ("Validator", "deprecated", "jsonschema.protocols.Validator")]


def test_header_files_are_not_apis():
    """NumPy 2.0: ``npy_interrupt.h`` hid the macro the note removes."""
    assert read("``npy_interrupt.h`` and the corresponding macros like ``NPY_SIGINT_ON`` have been removed.")[
        "NPY_SIGINT_ON"][0] == "removed"


# ── "Remove previously deprecated code" ───────────────────────────────────────

def test_only_general_wording_is_a_sweep():
    for sweep in ("Remove previously deprecated code.", "All deprecated functions have been removed.",
                  "Removed deprecated APIs.", "Remove all deprecated code that was deprecated in 2.x."):
        assert _SWEEP.search(sweep), sweep
    for specific in ("Remove deprecated function is_string_like", "Remove deprecated ``foo`` function.",
                     "Deprecated code paths now warn."):
        assert not _SWEEP.search(specific), specific


def _entry(kind, api, version, description, **kw):
    return ChangeEntry(kind=kind, api=api, description=description, version=version,
                       confidence=kw.pop("confidence", "high"), **kw)


SWEEP_300 = _entry("removed", "unknown", "3.0.0", "Remove previously deprecated code.")


def _promoted(entries, current="1.0", target="3.0.0"):
    from packaging.version import Version
    out = _promote_swept_deprecations(entries, Version(current), Version(target))
    return {(e.api, e.version) for e in out if e.description.startswith("Removed in ")}


def test_a_sweep_removes_what_was_deprecated_before_it():
    dep = _entry("deprecated", "old_func", "2.2.0", "``old_func`` is deprecated.")
    assert _promoted([dep, SWEEP_300]) == {("old_func", "3.0.0")}


def test_a_sweep_does_not_remove_what_went_earlier():
    """Flask 3.0: Config.from_json, json.htmlsafe_dumps ... went in 2.1-2.3,
    and 3.0's sweep re-reported them."""
    dep = _entry("deprecated", "old_func", "2.0.0", "``old_func`` is deprecated.")
    gone = _entry("removed", "old_func", "2.1.0", "``old_func`` is removed.")
    assert _promoted([dep, gone, SWEEP_300]) == set()


def test_a_bare_deprecation_removed_under_a_fuller_name_is_not_swept_again():
    """Flask: the ``encoding`` option (2.0) went as json.encoding in 2.1."""
    dep = _entry("deprecated", "encoding", "2.0.0", "The ``encoding`` option to JSON functions is deprecated.")
    gone = _entry("removed", "json.encoding", "2.1.0", "``json`` functions no longer take an ``encoding`` parameter.")
    assert _promoted([dep, gone, SWEEP_300]) == set()


def test_a_sweep_keeps_what_the_notes_deprecate_again_later():
    """Flask 2.1's sweep left send_file's old names: 2.2 extended their deprecation."""
    dep = _entry("deprecated", "attachment_filename", "2.0.0", "``attachment_filename`` is deprecated.")
    sweep = _entry("removed", "unknown", "2.1.0", "Remove previously deprecated code.")
    again = _entry("deprecated", "attachment_filename", "2.2.0",
                   "The deprecation period for ``attachment_filename`` is extended to 2.2.")
    assert ("attachment_filename", "2.1.0") not in _promoted([dep, sweep, again])


def test_a_scheduled_removal_gives_way_to_the_real_one():
    """urllib3: HTTPResponse.getheaders() "will be removed in v2.1.0" went in 2.6.0."""
    from packaging.version import Version
    dep = _entry("deprecated", "HTTPResponse.getheaders", "2.0.0",
                 "``HTTPResponse.getheaders()`` is deprecated and will be removed in v2.1.0.", removed_in="2.1.0")
    real = _entry("removed", "HTTPResponse.getheaders", "2.6.0", "Removed ``HTTPResponse.getheaders()``.")
    out = _promote_scheduled_removals([dep, real], Version("1.26"), Version("2.7"))
    assert not [e for e in out if e.description.startswith("Removed in 2.1.0")]


def test_a_bare_deprecation_goes_when_its_member_is_removed():
    """Flask 2.3: ``before_first_request`` (deprecated in 2.2) went as
    "``app.before_first_request`` ... decorators are removed"."""
    from packaging.version import Version
    dep = _entry("deprecated", "before_first_request", "2.2.0", "``before_first_request`` is deprecated.")
    gone = _entry("removed", "app.before_first_request", "2.3.0",
                  "``app.before_first_request`` and ``bp.before_app_first_request`` decorators are removed.")
    out = _promote_named_removals([dep, gone], Version("1.1"), Version("2.3.3"))
    assert [(e.api, e.version) for e in out if e.description.startswith("Removed in ")] == \
        [("before_first_request", "2.3.0")]


def test_a_move_or_a_behaviour_is_not_that_removal():
    """pydantic 2 moved parse_obj_as to pydantic.deprecated; pandas 2 changed
    what astype casts. Neither function went."""
    from packaging.version import Version
    moved = [_entry("deprecated", "parse_obj_as", "2.0", "``parse_obj_as`` is deprecated."),
             _entry("removed", "pydantic.tools.parse_obj_as", "2.0",
                    "`pydantic.tools.parse_obj_as` replaced by ``pydantic.deprecated.tools.parse_obj_as``",
                    replacement="pydantic.deprecated.tools.parse_obj_as")]
    behaviour = [_entry("deprecated", "astype", "1.5.0", "Deprecated ``.astype`` to datetime64."),
                 _entry("removed", "DataFrame.astype", "2.0.0",
                        ":meth:`DataFrame.astype` casting datetime64 data to other resolutions now raises.")]
    for entries, current, target in ((moved, "1.10", "2.7"), (behaviour, "1.5", "2.2")):
        out = _promote_named_removals(entries, Version(current), Version(target))
        assert not [e for e in out if e.description.startswith("Removed in ")]


# ── matching code ─────────────────────────────────────────────────────────────

def test_a_member_named_by_its_class_matches_code_that_reaches_it_through_a_module():
    change = _entry("deprecated", "TexManager.font_family", "3.6.0", "The ``font_family`` attribute ... deprecated.",
                    confidence="medium")
    assert match_usage_to_change(attr("matplotlib.texmanager.TexManager.font_family"), change, "matplotlib")
    assert match_usage_to_change(attr("matplotlib.texmanager.TexManager.get_font"), change, "matplotlib") is None


def test_an_engine_made_by_create_engine():
    """SQLAlchemy 2.0: engine.execute(...) is Engine.execute, and the docs
    write it :class:`_engine.Engine`."""
    for api in ("Engine.execute", "_engine.Engine.execute"):
        change = _entry("removed", api, "2.0.0", "``Engine.execute`` is removed.", confidence="medium")
        assert match_usage_to_change(call("sqlalchemy.create_engine.execute"), change, "sqlalchemy").severity == \
            "breaking"
        assert match_usage_to_change(call("sqlalchemy.create_engine.connect"), change, "sqlalchemy") is None
    pipeline = _entry("deprecated", "Pipeline.fit_params", "1.0", "``Pipeline.fit_params`` is deprecated.")
    assert match_usage_to_change(attr("sklearn.pipeline.make_pipeline.fit_params"), pipeline, "sklearn")
    # get_ is too common a prefix to mean "makes one"
    engine = _entry("removed", "Engine.execute", "2.0.0", "``Engine.execute`` is removed.")
    assert match_usage_to_change(call("sqlalchemy.get_engine.execute"), engine, "sqlalchemy") is None


def test_a_parameter_the_functions_of_a_module_no_longer_take():
    (change,) = _classify_item("``json`` functions no longer take an ``encoding`` parameter.", None, "2.1.0")
    passing = call("flask.json.dumps", "json.dumps(x, encoding='utf-8')", ["encoding"], positional=1)
    assert match_usage_to_change(passing, change, "flask").severity == "breaking"
    assert match_usage_to_change(call("flask.json.dumps", "json.dumps(x)", positional=1), change, "flask") is None


# ── who the note is about ─────────────────────────────────────────────────────

def test_where_the_members_live_then_the_members():
    """matplotlib 3.6: "In `~.LogLocator`, the methods ``base`` and ``subs``"."""
    note = ("In `~.LogLocator`, the methods ``base`` and ``subs`` for setting the respective parameter are "
            "deprecated. Instead, use ``set_params(base=..., subs=...)``.")
    assert read(note, "deprecated", "3.6.0") == {"LogLocator.base": ("deprecated", "high"),
                                                 "LogLocator.subs": ("deprecated", "high")}


def test_every_name_of_a_run_is_what_changed():
    """pandas 2.1, NumPy 2.0: the second name changes as much as the first."""
    assert read("Deprecated the methods :meth:`Series.bool` and :meth:`DataFrame.bool` (:issue:`51749`)",
                "deprecated", "2.1.0") == {"Series.bool": ("deprecated", "high"),
                                           "DataFrame.bool": ("deprecated", "high")}
    assert read("``np.geterrobj``, ``np.seterrobj`` and the related ufunc keyword argument ``extobj=`` have been "
                "removed.  The preferred replacement for all of these is using the context manager "
                "``with np.errstate():``.", "removed", "2.0.0") == {"np.geterrobj": ("removed", "high"),
                                                                    "np.seterrobj": ("removed", "high")}
    # a sentence about several methods says what they do now; they stay
    found = read(":meth:`DataFrame.values`, :meth:`DataFrame.to_numpy`, :meth:`DataFrame.xs`, "
                 ":meth:`DataFrame.reindex`, :meth:`DataFrame.fillna`, and :meth:`DataFrame.replace` no longer "
                 "silently consolidate the underlying arrays; do ``df = df.copy()`` to ensure consolidation "
                 "(:issue:`49356`)", "removed", "2.0.0")
    assert len(found) == 6 and {conf for _, conf in found.values()} == {"low"}


def test_names_that_refuse_some_input_stay():
    """pandas 3.0: ``read_json("data.json")`` still works; only raw JSON text
    is refused. A run of names reads as one name does."""
    found = read(":func:`read_excel`, :func:`read_json`, :func:`read_html`, and :func:`read_xml` no longer accept "
                 "raw string or byte representation of the data. That type of data must be wrapped in a "
                 ":py:class:`StringIO` or :py:class:`BytesIO` (:issue:`53767`)", "removed", "3.0.0")
    assert {api: conf for api, (_, conf) in found.items() if api.startswith("read_")} == dict.fromkeys(
        ("read_excel", "read_json", "read_html", "read_xml"), "low")
    assert read("``read_json`` no longer accepts raw strings", "removed") == {"read_json": ("removed", "low")}
    # calls made that way all break; and what is gone is gone
    assert read("``foo``, ``bar`` no longer accept positional arguments", "removed") == dict.fromkeys(
        ("foo", "bar"), ("removed", "high"))
    assert read("``foo``, ``bar`` and ``qux`` are no longer supported", "removed") == dict.fromkeys(
        ("foo", "bar", "qux"), ("removed", "high"))


def test_an_argument_no_longer_taken_by_several_callables():
    """Each callable of the run loses the argument, not only the last."""
    assert read("``foo``, ``bar`` and ``qux`` no longer accept a ``timeout`` argument", "removed") == dict.fromkeys(
        ("foo.timeout", "bar.timeout", "qux.timeout"), ("removed", "high"))
    assert read(":func:`foo` and :func:`bar` no longer take a ``timeout`` argument", "removed") == dict.fromkeys(
        ("foo.timeout", "bar.timeout"), ("removed", "high"))
    assert read("``json`` functions no longer take an ``encoding`` parameter", "removed") == {
        "json.encoding": ("removed", "high")}


def test_what_the_note_says_stays():
    """attrs 22.1: "This does not affect the *cmp* argument to `attr.s`"."""
    note = ("The deprecated `cmp` attribute of `attrs.Attribute` has been removed. This does not affect the *cmp* "
            "argument to `attr.s` that can be used as a shortcut to set *eq* and *order* at the same time. "
            "[#939](https://github.com/python-attrs/attrs/issues/939)")
    assert read(note, "removed", "22.1.0") == {"attrs.Attribute.cmp": ("removed", "high")}


def test_a_name_inside_an_action_is_not_what_changed():
    """pandas 2.1 and 3.0, Pillow 10.3, marshmallow 3.0: subclassing ``Index``,
    constructing a ``DataFrame``, replacing ``eval()`` with ``lambda_eval()``,
    special-casing in ``fields.List``. Each class or function stays."""
    assert read("Deprecated explicit support for subclassing :class:`Index` (:issue:`45289`)", "deprecated",
                "2.1.0") == {"Index": ("deprecated", "low")}
    assert read("Deprecated constructing a :class:`DataFrame` from a list of sequences with mismatched lengths, "
                "which silently pads the shorter sequences with NaN. Make all the sequences the same length before "
                "constructing instead (:issue:`65751`)", "deprecated", "3.0.0") == {"DataFrame": ("deprecated", "low")}
    found = read("Deprecate ``eval()``, replacing it with ``lambda_eval()`` and ``unsafe_eval()`` #7927 "
                 "[radarhere, hugovk]", None, "10.3.0")
    assert found["eval"] == ("deprecated", "medium")
    assert found["lambda_eval"][1] == found["unsafe_eval"][1] == "low"
    found = read("*Backwards-incompatible*: Remove special-casing in ``fields.List`` and ``fields.Tuple`` for "
                 "accessing nested attributes (:pr:`1188`). Use ``fields.List(fields.Pluck(...))`` instead.",
                 None, "3.0.0rc6")
    assert found and {conf for _, conf in found.values()} == {"low"}
    assert read("Subtracting a :class:`Timedelta` from a :class:`.Day` is no longer supported.", "removed",
                "3.0.0") == {"Timedelta": ("removed", "low"), "Day": ("removed", "low")}


def test_a_call_in_some_case_is_not_the_callable():
    """pandas 1.5, 2.1, 2.2 and dask: what a call does with some value, or
    some index, changes; the method stays."""
    for note, section, version in (
            ("Deprecated :meth:`~Series.fillna` with an incompatible value that requires dtype casting. In a "
             "future version, this will raise instead. Explicitly cast to a common dtype before filling "
             "(:issue:`45153`)", "deprecated", "1.5.0"),
            ("Deprecated :meth:`Series.resample` and :meth:`DataFrame.resample` with a :class:`PeriodIndex` (and "
             "the 'convention' keyword), convert to :class:`DatetimeIndex` (with ``.to_timestamp()``) before "
             "resampling instead (:issue:`53481`).", "deprecated", "2.2.0"),
            ("Deprecate ``DataFrame.fillna``/``Series.fillna`` with ``method`` (:pr:`10349`) `Irina Truong`_",
             "deprecated", "2023.6.1"),
            ("Deprecated :class:`Series` and :class:`Resampler` reducers (e.g. ``min``, ``max``, ``sum``, ``mean``) "
             "raising a ``NotImplementedError`` when the dtype is non-numric and ``numeric_only=True`` is provided; "
             "this will raise a ``TypeError`` in a future version (:issue:`47500`)", "deprecated", "1.5.0"),
            ("Deprecated :func:`concat` behavior when any of the objects being concatenated have length 0; in the "
             "past the dtypes of empty objects were ignored when determining the resulting dtype, in a future "
             "version they will not (:issue:`39122`)", "deprecated", "2.1.0"),
            ("Deprecated behavior of :meth:`DatetimeIndex.union` with mixed timezones; in a future version both will "
             "be cast to UTC instead of object dtype (:issue:`39328`)", "deprecated", "1.3.0"),
            # names first, then the case (and a comma missing between two of them)
            (":meth:`DatetimeIndex.astype`, :meth:`TimedeltaIndex.astype`, :meth:`PeriodIndex.astype` "
             ":meth:`Series.astype`, :meth:`DataFrame.astype` with ``datetime64``, ``timedelta64`` or "
             ':class:`PeriodDtype` dtypes no longer allow converting to integer dtypes other than "int64", do '
             "``obj.astype('int64', copy=False).astype(dtype)`` instead (:issue:`49715`)", "removed", "2.0.0")):
        found = read(note, section, version)
        assert found and {conf for _, conf in found.values()} == {"low"}, note
    # "with" that is no case
    assert read("Removed ``foo`` with no replacement.", "removed")["foo"][1] != "low"
    found = read("Deprecated ``foo``, with ``bar`` suggested instead.", "deprecated")
    assert found["foo"][1] != "low" and found["bar"][1] == "low"


def test_a_case_names_its_own_parameters():
    """NumPy 2.0: ``s`` and ``axes`` describe when the fft functions warn."""
    found = read("Using ``fftn``, ``ifftn``, ``rfftn``, ``irfftn``, ``fft2``, ``ifft2``, ``rfft2`` or ``irfft2`` "
                 "with the ``s`` parameter set to a value that is not ``None`` and the ``axes`` parameter set to "
                 "``None`` has been deprecated, in line with the array API standard. To retain current behaviour, "
                 "pass a sequence [0, ..., k-1] to ``axes`` for an array of dimension k.", "deprecated", "2.0.0")
    assert {"fftn", "irfft2", "s", "axes"} <= set(found)
    assert {conf for _, conf in found.values()} == {"low"}


def test_values_are_not_apis():
    """pandas 2.1: "Deprecated strings ``T``, ``t``, ``L`` and ``l`` denoting units"."""
    found = read("Deprecated strings ``T``, ``t``, ``L`` and ``l`` denoting units in :func:`to_timedelta` "
                 "(:issue:`52536`)", "deprecated", "2.1.0")
    assert {"T", "t", "L", "l"} <= set(found) and {conf for _, conf in found.values()} == {"low"}


def test_an_undone_change():
    """pandas 2.1.2 reverted a deprecation; dask followed."""
    assert read("Reverted deprecation of ``fill_method=None`` in :meth:`DataFrame.pct_change`, "
                ":meth:`Series.pct_change`, :meth:`DataFrameGroupBy.pct_change`, and "
                ":meth:`SeriesGroupBy.pct_change`; the values ``'backfill'``, ``'bfill'``, ``'pad'``, and "
                "``'ffill'`` are still deprecated (:issue:`53491`)", "deprecated", "2.1.2") == {}
    assert read("Match ``pandas`` reverting ``apply`` deprecation (:pr:`10531`) `James Bourbeau`_", None,
                "2023.9.3") == {}


def test_a_proposal_is_not_a_decision():
    """pandas 2.0: a PDEP proposes removing ``inplace`` and ``copy``. A link
    to a proposal (scikit-learn's SLEPs) proposes nothing."""
    found = read("A current PDEP proposes the deprecation and removal of the keywords ``inplace`` and ``copy`` for "
                 "all but a small subset of methods from the pandas API. The current discussion takes place at "
                 "`here <https://github.com/pandas-dev/pandas/pull/51466>`_. The keywords won't be necessary anymore "
                 "in the context of Copy-on-Write. If this proposal is accepted, both keywords would be deprecated in "
                 "the next release of pandas and removed in pandas 3.0.", "removed", "2.0.0")
    assert found and {conf for _, conf in found.values()} == {"low"}
    linked = read("Deprecated ``foo`` (see `SLEP009 <https://scikit-learn-enhancement-proposals.readthedocs.io/en/"
                  "latest/slep009/proposal.html>`_).", "deprecated", "1.1.0")
    assert linked == {"foo": ("deprecated", "high")}


def test_a_new_type_for_what_an_attribute_holds():
    """scikit-learn 0.19: ``named_steps`` became a Bunch; it stays."""
    found = read("Replace attribute ``named_steps`` ``dict`` to :class:`utils.Bunch` in :class:`pipeline.Pipeline` "
                 "to enable tab completion in interactive environment. In the case conflict value on ``named_steps`` "
                 "and ``dict`` attribute, ``dict`` behavior will be prioritized. :issue:`8481` by "
                 ":user:`Herilalaina Rakotoarison <herilalaina>`.", "removed", "0.19.0")
    assert found and {conf for _, conf in found.values()} == {"low"}


def test_a_keyword_argument_by_its_form_or_in_a_callable():
    """pandas 2.1, dask 2024.1, astropy 6.0, matplotlib 3.7."""
    assert read("Deprecated ``axis=1`` in :meth:`DataFrame.ewm`, :meth:`DataFrame.rolling`, "
                ":meth:`DataFrame.expanding`, transpose before calling the method instead (:issue:`51778`)",
                "deprecated", "2.1.0") == {f"DataFrame.{m}.axis": ("deprecated", "high")
                                           for m in ("ewm", "rolling", "expanding")}
    assert read('Deprecate ``npartitions="auto"`` for ``set_index`` & ``sort_values`` (:pr:`10750`) `Miles`_',
                "deprecated", "2024.1.0") == {"set_index.npartitions": ("deprecated", "high"),
                                              "sort_values.npartitions": ("deprecated", "high")}
    assert read("Deprecate ``convert_dtype`` in ``apply`` (:pr:`10827`) `Miles`_", "deprecated", "2024.1.1") == {
        "apply.convert_dtype": ("deprecated", "high")}
    assert read("Removed deprecated ``midpoint_epoch`` in ``fold`` function; use ``epoch_time`` instead. [#15462]",
                "removed", "6.0.0") == {"fold.midpoint_epoch": ("removed", "high")}
    assert read("``auto_add_to_figure=True`` for ``Axes3D`` is no longer supported. Instead use "
                "``fig.add_axes(ax)``.", "removed", "3.7.0") == {"Axes3D.auto_add_to_figure": ("removed", "high")}


def test_parameters_passed_by_keyword():
    """JAX 0.4.21: the keywords of ``jax.numpy.where`` went, not the function."""
    found = read("Passing the `condition`, `x`, and `y` parameters to `jax.numpy.where` by keyword arguments has "
                 "been deprecated, to match `numpy.where`.", None, "0.4.21")
    assert found == {f"jax.numpy.where.{p}": ("deprecated", "medium") for p in ("condition", "x", "y")}


def test_the_parameter_a_change_is_for():
    """scikit-learn 1.1: "The `verbose` parameter was deprecated for :class:`impute.SimpleImputer`"."""
    assert read("|API| The `verbose` parameter was deprecated for :class:`impute.SimpleImputer`. A warning will always "
                "be raised upon the removal of empty columns. :pr:`21448` by :user:`Oleh Kozynets <OlehKSS>` and "
                ":user:`Christian Ritter <chritter>`.", None, "1.1.0") == {
        "impute.SimpleImputer.verbose": ("deprecated", "medium")}


def test_a_parameter_renamed_with_more_than_one_owner():
    """matplotlib 3.6: the verb after the owners is the parameter's."""
    assert read("The *transOffset* parameter of `.Collection.set_offset_transform` and the various "
                "``create_collection`` methods of legend handlers has been renamed to *offset_transform* "
                "(consistently with the property name).", "deprecated", "3.6.0") == {
        "Collection.set_offset_transform.transOffset": ("deprecated", "high")}


def test_the_whole_name_where_the_note_writes_it():
    """matplotlib 3.7: ``offsetbox.bbox_artist`` goes, `.patches.bbox_artist` is the advice."""
    assert read("``offsetbox.bbox_artist`` is deprecated. This is just a wrapper to call `.patches.bbox_artist` if a "
                "flag is set in the file, so use that directly if you need the behavior.", "deprecated",
                "3.7.0") == {"offsetbox.bbox_artist": ("deprecated", "high"),
                             "patches.bbox_artist": ("deprecated", "low")}


def test_one_key_of_a_mapping():
    """matplotlib 3.10: one rcParam is deprecated, not rcParams, and the
    ``boxplot`` the relative clause names stays."""
    found = read('``rcParams["boxplot.vertical"]``, which controlled the orientation of ``boxplot``, is deprecated '
                 "without replacement.", "deprecated", "3.10.0")
    assert found and {conf for _, conf in found.values()} == {"low"}
    assert read("``matplotlib.cm.get_cmap``; use ``matplotlib.colormaps[name]`` instead if you have a `str`.",
                "deprecated", "3.6.0") == {"matplotlib.cm.get_cmap": ("deprecated", "high")}


def test_a_case_left_out():
    """matplotlib 3.8: "Not passing a *container* argument" concerns some calls."""
    assert read("Not passing a *container* argument to `.BboxBase.anchored` is now deprecated.", "deprecated",
                "3.8.0") == {"BboxBase.anchored": ("deprecated", "low")}


def test_what_a_fixed_bug_did_is_not_a_change():
    """scikit-learn 0.19.1: the regression "no longer supported" metrics; the fix restores them."""
    assert read("Fixed a regression in :class:`manifold.TSNE` where it no longer supported metrics other than "
                "'euclidean' and 'precomputed'. :issue:`9623` by :user:`Oli Blum <oliblum90>`.", None,
                "0.19.1") == {}


def test_a_new_behaviour_among_expired_deprecations():
    """SciPy 1.9: `scipy.spatial.distance` stays and checks its input."""
    assert read("`scipy.spatial.distance` now enforces that the input vectors are one-dimensional.", "removed",
                "1.9.0") == {"scipy.spatial.distance": ("removed", "low")}


def test_methods_of_some_kind_of_object():
    """scikit-learn 0.17: "The ``decision_function`` on all regressors"."""
    found = read("The ``decision_function`` on all regressors was deprecated and will be removed in 0.19.  Use "
                 "``predict`` instead.", None, "0.17")
    assert found == {"decision_function": ("deprecated", "low")}


def test_members_left_unnamed_and_what_holds_them():
    """scikit-learn 0.19, NumPy 2.0: the functions in sklearn.utils, the
    aliases of np.dtype. Unless the note says the holder went too
    (matplotlib 3.6's ``mpl_toolkits.axes_grid``)."""
    assert read("The following backported functions in :mod:`sklearn.utils` have been removed or deprecated "
                "accordingly. :issue:`8854` and :issue:`8874` by :user:`Naoya Kanai <naoyak>`", None,
                "0.19.0") == {"sklearn.utils": ("removed", "low")}
    assert read("Support for seven data type string aliases has been removed from ``np.dtype``: ``int0``, "
                "``uint0``, ``void0``, ``object0``, ``str0``, ``bytes0`` and ``bool8``.", "removed",
                "2.0.0") == {"np.dtype": ("removed", "low")}
    found = read("The ``mpl_toolkits.axes_grid`` module has been removed. All functionality from "
                 "``mpl_toolkits.axes_grid`` can be found in either `mpl_toolkits.axes_grid1` or "
                 "`mpl_toolkits.axisartist`. Axes classes from ``mpl_toolkits.axes_grid`` based on ``Axis`` from "
                 "`mpl_toolkits.axisartist` can be found in `mpl_toolkits.axisartist`.", "removed", "3.6.0")
    assert found["mpl_toolkits.axes_grid"] == ("removed", "high")
    assert found["mpl_toolkits.axes_grid1"][1] == found["mpl_toolkits.axisartist"][1] == "low"


def test_the_kind_of_member_then_the_members_then_whose():
    """scikit-learn 0.17, 0.24, 1.2."""
    assert read("The property ``residues_`` of :class:`linear_model.LinearRegression` is deprecated and will be "
                "removed in 0.19.", None, "0.17") == {
        "linear_model.LinearRegression.residues_": ("deprecated", "medium")}
    found = read("|API| The attributes ``coef_`` and ``intercept_`` are now deprecated in "
                 ":class:`naive_bayes.MultinomialNB`, :class:`naive_bayes.ComplementNB`, "
                 ":class:`naive_bayes.BernoulliNB` and :class:`naive_bayes.CategoricalNB`, and will be removed in "
                 "v1.1 (renaming of 0.26). :pr:`17427` by :user:`Juan Carlos Alfaro Jiménez <alfaro96>`.", None,
                 "0.24.0")
    assert found == {f"naive_bayes.{c}.{a}": ("deprecated", "medium")
                     for c in ("MultinomialNB", "ComplementNB", "BernoulliNB", "CategoricalNB")
                     for a in ("coef_", "intercept_")}
    assert set(read("|API| :class:`cluster.MiniBatchKMeans` attributes, `counts_` and `init_size_`, are deprecated "
                    "and will be removed in 1.1 (renaming of 0.26). :pr:`17864` by "
                    ":user:`Jérémie du Boisberranger <jeremiedbb>`.", None, "0.24.0")) == {
        "cluster.MiniBatchKMeans.counts_", "cluster.MiniBatchKMeans.init_size_"}
    # the new name between the member and its owners renames, it isn't renamed
    entries = _classify_item(
        "|API| Rename the fitted attribute `base_estimator_` to `estimator_` in the following classes: "
        ":class:`ensemble.BaggingClassifier`, :class:`ensemble.BaggingRegressor`, :class:`ensemble.AdaBoostClassifier`, "
        ":class:`ensemble.AdaBoostRegressor`, :class:`ensemble.RandomForestClassifier`, "
        ":class:`ensemble.RandomForestRegressor`, :class:`ensemble.ExtraTreesClassifier`, "
        ":class:`ensemble.ExtraTreesRegressor`, :class:`ensemble.RandomTreesEmbedding`, "
        ":class:`ensemble.IsolationForest`. `base_estimator_` is deprecated in 1.2 and will be removed in 1.4. "
        ":pr:`23819` by :user:`Adrian Trujillo <trujillo9616>` and :user:`Edoardo Abati <EdAbati>`.", None, "1.2.0")
    assert len(entries) == 10
    assert {(e.api.rsplit(".", 1)[-1], e.kind, e.confidence, e.removed_in) for e in entries} == {
        ("base_estimator_", "deprecated", "medium", "1.4")}


def test_names_then_where_they_live():
    """matplotlib 3.7: "``unit_cube``, ``tunit_cube``, and ``tunit_edges`` of `.Axes3D`"."""
    assert read("``unit_cube``, ``tunit_cube``, and ``tunit_edges`` of `.Axes3D` are deprecated without "
                "replacements. If you rely on them, please copy the code of the corresponding private function "
                "(name starting with ``_``).", "deprecated", "3.7.0") == {
        f"Axes3D.{m}": ("deprecated", "high") for m in ("unit_cube", "tunit_cube", "tunit_edges")}


def test_members_after_a_colon():
    """setuptools 68: "Remove deprecated APIs in ``easy_install``: ``get_script_args``, ..."."""
    assert read("#3948: Remove deprecated APIs in ``easy_install``: ``get_script_args``, ``get_script_header`` and "
                "``get_writer``. The direct usage of ``easy_install`` has been deprecated since v58.3.0, and the "
                "warnings regarding these APIs predate that version.", "removed", "68.0.0") == dict.fromkeys(
        ("get_script_args", "get_script_header", "get_writer"), ("removed", "high"))


def test_the_following_members_of_a_class():
    """matplotlib 3.8: an aside between two names doesn't end the list, and
    the advice in it (``Figure.pick``) is no member."""
    found = read("The following methods of `.FigureCanvasBase`: ``pick`` (use ``Figure.pick`` instead), ``resize``, "
                 "``draw_event``, ``resize_event``, ``close_event``, ``key_press_event``, ``key_release_event``, "
                 "``pick_event``, ``scroll_event``, ``button_press_event``, ``button_release_event``, "
                 "``motion_notify_event``, ``leave_notify_event``, ``enter_notify_event`` (for all the ``foo_event`` "
                 "methods, construct the relevant `.Event` object and call ``canvas.callbacks.process(event.name, "
                 "event)`` instead).", "removed", "3.8.0")
    assert len(found) == 14 and set(found.values()) == {("removed", "high")}
    assert all(api.startswith("FigureCanvasBase.") for api in found)
    assert read("The following methods of `.RendererCairo`: ``set_ctx_from_surface`` and ``set_width_height`` (use "
                "``set_context`` instead, which automatically infers the canvas size).", "removed", "3.8.0") == {
        "RendererCairo.set_ctx_from_surface": ("removed", "high"),
        "RendererCairo.set_width_height": ("removed", "high")}


def test_call_parentheses_are_not_an_aside():
    """Django 4.0/5.0, SQLAlchemy 2.0: ``get_joining_columns()`` keeps its owners."""
    found = read("The ``get_joining_columns()`` method of ``ForeignObject`` and ``ForeignObjectRel`` is deprecated. "
                 "Starting with Django 6.0, ``django.db.models.sql.datastructures.Join`` will no longer fallback to "
                 "``get_joining_columns()``. Subclasses should implement ``get_joining_fields()`` instead.",
                 "deprecated", "5.0")
    assert found["ForeignObject.get_joining_columns"] == found["ForeignObjectRel.get_joining_columns"] == (
        "deprecated", "high")
    assert read('Legacy "in-place mutator" methods on :class:`_sql.Select` such as ``append_whereclause()``, '
                "``append_order_by()`` etc are removed.", None, "2.0") == {
        "_sql.Select.append_whereclause": ("removed", "medium"), "_sql.Select.append_order_by": ("removed", "medium")}
    assert set(read("The ``where_class`` property of ``django.db.models.sql.query.Query`` and the ``where_class`` "
                    "argument to the private ``get_extra_restriction()`` method of ``ForeignObject`` and "
                    "``ForeignObjectRel`` are removed. If needed, initialize ``django.db.models.sql.where.WhereNode`` "
                    "instead.", "removed", "4.0")) == {
        "django.db.models.sql.query.Query.where_class", "ForeignObject.get_extra_restriction.where_class",
        "ForeignObjectRel.get_extra_restriction.where_class"}


def test_a_long_list_is_read_whole():
    """JAX 0.4.24 removed twenty names from jax.core in one item."""
    found = read("From {mod}`jax.core`: `TracerArrayConversionError`, `TracerIntegerConversionError`, "
                 "`UnexpectedTracerError`, `as_hashable_function`, `collections`, `dtypes`, `lu`, `map`, `namedtuple`, "
                 "`partial`, `pp`, `ref`, `safe_zip`, `safe_map`, `source_info_util`, `total_ordering`, "
                 "`traceback_util`, `tuple_delete`, `tuple_insert`, and `zip`.\x1fA number of previously deprecated "
                 "functions have been removed, following a standard 3+ month deprecation cycle (see "
                 "{ref}`api-compatibility`). This includes:", None, "0.4.24")
    assert len(found) == 20 and set(found.values()) == {("removed", "medium")}
    assert "jax.core.zip" in found


def test_a_word_after_a_name_belongs_to_its_sentence():
    """SciPy 1.11: "Sparse matrix types are not affected" after the list keeps
    the methods a mention; Twisted 23.10: two dotted modules, deprecated."""
    found = read("Several methods were deprecated for sparse arrays: ``asfptype``, ``getrow``, ``getcol``, "
                 "``get_shape``, ``getmaxprint``, ``set_shape``, ``getnnz``, and ``getformat``. Additionally, the "
                 "``.A`` and ``.H`` attributes were deprecated. Sparse matrix types are not affected.",
                 "deprecated", "1.11.0")
    assert {found[m][1] for m in ("asfptype", "getrow", "getnnz", "getformat")} == {"low"}
    assert found["A"][1] != "low" and found["H"][1] != "low"
    assert read("twisted.dom.microdom and twisted.web.domhelpers are now deprecated. (#3651)", "removed",
                "23.10.0") == {"twisted.dom.microdom": ("deprecated", "high"),
                               "twisted.web.domhelpers": ("deprecated", "high")}


def test_a_parameter_named_in_a_heading():
    """matplotlib 3.5: "*canvas* parameter to ``MultiCursor``" over an
    underline, then "... is deprecated"."""
    text = ("Deprecations\n------------\n\n*canvas* parameter to ``MultiCursor``\n"
            "~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~\n\n... is deprecated. It has been unused for a while already.\n")
    assert [(e.kind, e.api) for e in parse_changelog_text(text, "3.5.0")] == [("deprecated", "MultiCursor.canvas")]


def test_a_list_the_paragraph_above_speaks_of():
    """pandas 2.2: "These methods are:" points back at "Deprecated the
    automatic downcasting ... in a number of methods." Read as a heading,
    it cut the list off from that paragraph, and ``fillna``, ``ffill`` and
    the rest all read as deprecated; their downcasting is."""
    text = ("Deprecations\n~~~~~~~~~~~~\n\nDeprecated automatic downcasting\n"
            "^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\n\n"
            "Deprecated the automatic downcasting of object dtype results in a number of\n"
            "methods. These would silently change the dtype in a hard to predict manner since the\n"
            "behavior was value dependent. Additionally, pandas is moving away from silent dtype\n"
            "changes (:issue:`54710`, :issue:`54261`).\n\nThese methods are:\n\n"
            "- :meth:`Series.replace` and :meth:`DataFrame.replace`\n"
            "- :meth:`DataFrame.fillna`, :meth:`Series.fillna`\n"
            "- :meth:`DataFrame.ffill`, :meth:`Series.ffill`\n"
            "- :meth:`DataFrame.clip`, :meth:`Series.clip`\n\n"
            "Explicitly call :meth:`DataFrame.infer_objects` to replicate the current behavior in the future.\n")
    found = {e.api: (e.kind, e.confidence) for e in parse_changelog_text(text, "2.2.0")
             if e.api.split(".")[-1] in ("replace", "fillna", "ffill", "clip")}
    assert len(found) == 8 and set(found.values()) == {("deprecated", "low")}
    # what the paragraph says about them is what the reader sees
    assert all("downcasting" in e.description for e in parse_changelog_text(text, "2.2.0")
               if e.api == "DataFrame.fillna")


def test_a_list_of_what_the_paragraph_above_changed():
    """NumPy 1.21: "Four methods of the `ndarray.ctypes` object have been
    deprecated ..." then "The methods in question are:"; and the same shape
    for a removal. The listed names are what changed."""
    text = ("Four ``ndarray.ctypes`` methods have been deprecated\n"
            "----------------------------------------------------\n"
            "Four methods of the `ndarray.ctypes` object have been deprecated,\n"
            "as they are (undocumentated) implementation artifacts of their respective\n"
            "properties.\n\nThe methods in question are:\n\n"
            "* ``_ctypes.get_data`` (use ``_ctypes.data`` instead)\n"
            "* ``_ctypes.get_shape`` (use ``_ctypes.shape`` instead)\n")
    found = {e.api: (e.kind, e.confidence, e.replacement) for e in parse_changelog_text(text, "1.21.0")}
    assert found["_ctypes.get_data"] == ("deprecated", "high", "_ctypes.data")
    assert found["_ctypes.get_shape"] == ("deprecated", "high", "_ctypes.shape")
    text = ("Removals\n--------\n\nSeveral functions deprecated in 1.0 have been removed.\n\n"
            "These functions are:\n\n- ``foo.alpha``\n- ``foo.beta``\n")
    found = {e.api: (e.kind, e.confidence) for e in parse_changelog_text(text, "2.0.0") if e.api != "unknown"}
    assert found == dict.fromkeys(("foo.alpha", "foo.beta"), ("removed", "high"))


def test_a_table_cell_that_wraps():
    """Pillow 10.3: the replacement of ``ImageCms.versions()`` wraps over three
    lines; its continuations are not rows of their own."""
    text = ("Deprecations\n============\n\n"
            "============================================  ====================================================\n"
            "Deprecated                                    Use instead\n"
            "============================================  ====================================================\n"
            "``ImageCms.DESCRIPTION``                      No replacement\n"
            "``ImageCms.versions()``                       :py:func:`PIL.features.version_module` with\n"
            '                                              ``feature="littlecms2"``, :py:data:`sys.version` or\n'
            "                                              :py:data:`sys.version_info`, and ``PIL.__version__``\n"
            "============================================  ====================================================\n")
    entries = parse_changelog_text(text, "10.3.0")
    assert [(e.kind, e.api) for e in entries] == [("deprecated", "ImageCms.DESCRIPTION"),
                                                  ("deprecated", "ImageCms.versions")]
    assert "sys.version_info" in entries[1].description


# ── matching code (keyword values, positions, objects) ───────────────────────

def test_only_calls_that_pass_the_value_the_note_names():
    """``axis=1`` is deprecated in ewm, ``axis=0`` isn't; ``npartitions="auto"``
    is, a number isn't. A variable may hold the value."""
    ewm = _classify_item("Deprecated ``axis=1`` in :meth:`DataFrame.ewm`, :meth:`DataFrame.rolling`, "
                         ":meth:`DataFrame.expanding`, transpose before calling the method instead "
                         "(:issue:`51778`)", "deprecated", "2.1.0")[0]
    assert match_usage_to_change(call("pandas.DataFrame.ewm", "df.ewm(com=0.5, axis=1)", ["com", "axis"]), ewm,
                                 "pandas")
    assert match_usage_to_change(call("pandas.DataFrame.ewm", "df.ewm(com=0.5, axis=0)", ["com", "axis"]), ewm,
                                 "pandas") is None
    auto = _classify_item('Deprecate ``npartitions="auto"`` for ``set_index`` & ``sort_values`` (:pr:`10750`) '
                          "`Miles`_", "deprecated", "2024.1.0")[0]
    for code, flagged in (("ddf.set_index('x', npartitions='auto')", True), ("ddf.set_index('x', npartitions=4)", False),
                          ("ddf.set_index('x', npartitions=n)", True)):
        found = match_usage_to_change(call("dask.dataframe.from_pandas.set_index", code, ["npartitions"], 1), auto,
                                      "dask")
        assert (found is not None) is flagged, code


def test_only_calls_that_pass_a_value_of_the_type_left_out():
    """pandas 2.2: "Deprecated allowing non-integer ``periods``": periods=8 is fine."""
    (date_range, *_) = _classify_item(
        "Deprecated allowing non-integer ``periods`` argument in :func:`date_range`, :func:`timedelta_range`, "
        ":func:`period_range`, and :func:`interval_range` (:issue:`56036`)", "deprecated", "2.2.0")
    assert match_usage_to_change(call("pandas.date_range", "pd.date_range('2020', periods=8)", ["periods"], 1),
                                 date_range, "pandas") is None
    assert match_usage_to_change(call("pandas.date_range", "pd.date_range('2020', periods=2.5)", ["periods"], 1),
                                 date_range, "pandas").severity == "warning"


def test_arguments_still_allowed_by_position():
    """pandas 2.0 lets ``io`` and ``sheet_name`` be passed by position;
    matplotlib 3.8 keeps ``renderer`` positional."""
    (excel,) = _classify_item("Disallow passing non-keyword arguments to :func:`read_excel` except ``io`` and "
                              "``sheet_name`` (:issue:`34418`)", "removed", "2.0.0")
    assert match_usage_to_change(call("pandas.read_excel", "pd.read_excel(f, 'Sheet1')", positional=2), excel,
                                 "pandas") is None
    assert match_usage_to_change(call("pandas.read_excel", "pd.read_excel(f, 'Sheet1', 0)", positional=3), excel,
                                 "pandas").severity == "breaking"
    (tight,) = _classify_item("Arguments other than ``renderer`` to ``get_tightbbox`` are keyword-only arguments. "
                              "This is for consistency and that different classes have different additional "
                              "arguments.", "deprecated", "3.8.0")
    assert set(read(tight.description, "deprecated", "3.8.0")) == {"get_tightbbox"}
    assert match_usage_to_change(call("matplotlib.pyplot.gca.get_tightbbox", "ax.get_tightbbox(r)", positional=1),
                                 tight, "matplotlib") is None
    assert match_usage_to_change(call("matplotlib.pyplot.gca.get_tightbbox", "ax.get_tightbbox(r, None)",
                                      positional=2), tight, "matplotlib")


def test_positional_arguments_belong_to_the_last_call():
    """pandas 2.0: in ``pd.read_csv(f).query(q).pivot_table('a', 'b')`` the two
    positional arguments are pivot_table's."""
    (csv,) = _classify_item("Disallow passing non-keyword arguments to :func:`read_csv` except "
                            "``filepath_or_buffer`` (:issue:`41485`)", "removed", "2.0.0")
    assert match_usage_to_change(call("pandas.read_csv.query.pivot_table",
                                      "pd.read_csv(f).query(q).pivot_table('a', 'b')", positional=2), csv,
                                 "pandas") is None
    assert match_usage_to_change(call("pandas.read_csv", "pd.read_csv(f, ';')", positional=2), csv, "pandas")


def held(chain: str, by: str) -> Usage:
    return Usage("app.py", 2, chain, chain, "attribute_access", held=by)


def test_what_an_object_holds_is_not_what_made_it():
    """pdsh: ``mnist = fetch_mldata(...)`` reports fetch_mldata on that line;
    ``mnist.data`` and ``cmap.N`` later use what came back."""
    gone = _entry("removed", "datasets.fetch_mldata", "0.22", "``datasets.fetch_mldata`` is removed.")
    assert match_usage_to_change(call("sklearn.datasets.fetch_mldata"), gone, "sklearn").severity == "breaking"
    assert match_usage_to_change(held("sklearn.datasets.fetch_mldata.data", "sklearn.datasets.fetch_mldata"), gone,
                                 "sklearn") is None
    assert match_usage_to_change(attr("sklearn.datasets.fetch_mldata.data"), gone, "sklearn")  # nothing held
    cmap = _entry("deprecated", "matplotlib.cm.get_cmap", "3.6.0", "``matplotlib.cm.get_cmap``; use ...")
    assert match_usage_to_change(call("matplotlib.pyplot.cm.get_cmap"), cmap, "matplotlib").severity == "deprecated"
    assert match_usage_to_change(held("matplotlib.pyplot.cm.get_cmap.N", "matplotlib.pyplot.cm.get_cmap"), cmap,
                                 "matplotlib") is None
    # a change to a member of the object still matches: s = requests.Session(); s.get(...)
    member = _entry("removed", "Session.get_adapter", "3.0", "``Session.get_adapter`` is removed.")
    assert match_usage_to_change(held("requests.Session.get_adapter", "requests.Session"), member, "requests")
