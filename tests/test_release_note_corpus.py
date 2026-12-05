"""Release-note readings checked against 138 real upgrades (Django, Flask,
NumPy, pandas, SQLAlchemy, matplotlib, JAX, pydantic, pytest, scikit-learn
and others), each note compared with what the project actually did. Every
case below is a note, or the shape of one, that was read wrong before:
an API reported removed that wasn't, a removal missed, a parameter turned
into the owner of its own function."""

import time

from depshift.analyzer import match_usage_to_change
from depshift.changelog import (
    _SWEEP,
    ChangeEntry,
    _classify_item,
    _members_of,
    _promote_named_removals,
    _promote_scheduled_removals,
    _promote_swept_deprecations,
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
