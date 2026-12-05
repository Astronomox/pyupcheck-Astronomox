"""Objects a project makes with a package and uses elsewhere: through
objects that hand out another package's names (Flask-SQLAlchemy's ``db``,
Flask-Marshmallow's ``ma``), through the project's own factory functions
(``app = create_app()``), through modules bound to a name (``ext.db``) and
imports inside functions; and a name stops being the object where Python
says it does (rebound, shadowed by a parameter, a class attribute, a loop)."""

import sys
import textwrap
from pathlib import Path

import pytest

from depshift import scanner
from depshift.scanner import project_objects, scan_directory, scan_file


def project(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"))
    return root


def used(root: Path, package: str, file: str) -> set[tuple[int, str]]:
    """(line, api) of each use of ``package`` in ``file``, imports left out.
    ``db.session.execute()`` is a use of Session.execute and of Session."""
    return {(u.line, u.attr_chain) for u in scan_directory(str(root), package)
            if u.usage_type != "import" and Path(u.file).relative_to(root).as_posix() == file}


FLASK_SQLALCHEMY = """
    from flask_sqlalchemy import SQLAlchemy
    db = SQLAlchemy()
"""


# ── objects handing out another package's names ──────────────────────────────

def test_flask_sqlalchemy_db_hands_out_sqlalchemy_and_its_orm(tmp_path):
    root = project(tmp_path, {"ext.py": FLASK_SQLALCHEMY, "models.py": """
        from ext import db
        class User(db.Model):
            id = db.Column(db.Integer, primary_key=True)
            posts = db.relationship("Post", backref=db.backref("user"))
        db.session.execute(db.select(User))
        db.event.listens_for(User, "init")
        db.paginate(db.select(User))
    """})
    assert used(root, "sqlalchemy", "models.py") == {
        (3, "sqlalchemy.Column"), (3, "sqlalchemy.Integer"),
        (4, "sqlalchemy.orm.relationship"), (4, "sqlalchemy.orm.backref"),
        (5, "sqlalchemy.orm.Session.execute"), (5, "sqlalchemy.orm.Session"), (5, "sqlalchemy.select"),
        (6, "sqlalchemy.event.listens_for"), (6, "sqlalchemy.event"),
        (7, "sqlalchemy.select"),  # db.paginate and db.Model are flask_sqlalchemy's own
    }
    assert {(2, "flask_sqlalchemy.SQLAlchemy.Model"), (7, "flask_sqlalchemy.SQLAlchemy.paginate")} \
        <= used(root, "flask_sqlalchemy", "models.py")


def test_flask_sqlalchemy_3_extension_module_makes_the_same_object(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_sqlalchemy.extension import SQLAlchemy
        db = SQLAlchemy()
        x = db.Column(db.String)
    """})
    assert used(root, "sqlalchemy", "app.py") == {(3, "sqlalchemy.Column"), (3, "sqlalchemy.String")}


def test_flask_marshmallow_ma_hands_out_marshmallow_fields_and_schemas(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_marshmallow import Marshmallow
        ma = Marshmallow()
        class UserSchema(ma.Schema):
            name = ma.String(required=True)
            url = ma.URLFor("user", values={"id": "<id>"})
            links = ma.Hyperlinks({})
        class Auto(ma.SQLAlchemyAutoSchema):
            id = ma.auto_field()
    """})
    assert used(root, "marshmallow", "app.py") == {(3, "marshmallow.Schema"), (4, "marshmallow.fields.String")}
    assert used(root, "marshmallow_sqlalchemy", "app.py") == {
        (7, "marshmallow_sqlalchemy.SQLAlchemyAutoSchema"), (8, "marshmallow_sqlalchemy.auto_field")}


def test_a_proxy_made_inside_a_function_or_named_in_an_annotation(tmp_path):
    root = project(tmp_path, {"app.py": """
        import flask_sqlalchemy as fsa
        def make(app):
            db = fsa.SQLAlchemy(app)
            return db.Column(db.Text)
        def init(db: "fsa.SQLAlchemy"):
            db.create_all()
            return db.Text
    """})
    assert used(root, "sqlalchemy", "app.py") == {(4, "sqlalchemy.Column"), (4, "sqlalchemy.Text"),
                                                   (7, "sqlalchemy.Text")}


# ── the project's own factories ───────────────────────────────────────────────

def test_an_object_made_by_a_function_of_the_same_module(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_sqlalchemy import SQLAlchemy
        def make_db():
            return SQLAlchemy()
        db = make_db()
        class User(db.Model):
            id = db.Column(db.Integer)
    """})
    assert used(root, "sqlalchemy", "app.py") == {(6, "sqlalchemy.Column"), (6, "sqlalchemy.Integer")}
    assert (5, "flask_sqlalchemy.SQLAlchemy.Model") in used(root, "flask_sqlalchemy", "app.py")


@pytest.mark.parametrize("models", [
    "from app.factory import make_db\ndb = make_db()\n",
    "import app.factory as factory\ndb = factory.make_db()\n",
    "from app import factory\ndb = factory.make_db()\n",
    "from . import factory\ndb = factory.make_db()\n",
    "import app.factory\ndb = app.factory.make_db()\n",
])
def test_an_object_made_by_a_function_of_another_module(tmp_path, models):
    root = project(tmp_path, {"app/__init__.py": "", "app/factory.py": """
        from flask_sqlalchemy import SQLAlchemy
        def make_db():
            db = SQLAlchemy()
            return db
    """, "app/models.py": models + "x = db.Column\ny = db.Model\ndef f():\n    return db.Model\n"})
    assert project_objects(str(root))["app.models"]["db"] == "flask_sqlalchemy.SQLAlchemy"
    assert used(root, "sqlalchemy", "app/models.py") == {(3, "sqlalchemy.Column")}
    assert used(root, "flask_sqlalchemy", "app/models.py") == {
        (3, "flask_sqlalchemy.SQLAlchemy.Column"), (4, "flask_sqlalchemy.SQLAlchemy.Model"),
        (6, "flask_sqlalchemy.SQLAlchemy.Model")}


def test_the_app_factory_in_wsgi_and_in_a_test_fixture(tmp_path):
    """Flask's own tutorial: create_app() makes the app, wsgi.py runs it and
    conftest.py builds one per test, inside a fixture."""
    root = project(tmp_path, {"flaskr/__init__.py": """
        from flask import Flask
        def create_app(test_config=None):
            app = Flask(__name__, instance_relative_config=True)
            app.config.from_mapping(SECRET_KEY="dev")
            return app
    """, "wsgi.py": """
        from flaskr import create_app
        app = create_app()
        app.run()
    """, "tests/conftest.py": """
        import pytest
        from flaskr import create_app
        @pytest.fixture
        def client():
            app = create_app({"TESTING": True})
            with app.app_context():
                pass
            return app.test_client()
    """})
    assert used(root, "flask", "wsgi.py") == {(3, "flask.Flask.run")}
    assert used(root, "flask", "tests/conftest.py") == {(6, "flask.Flask.app_context"),
                                                        (8, "flask.Flask.test_client")}


def test_factories_that_call_factories_and_say_what_they_return(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/base.py": """
        import requests
        def build():
            return requests.Session()
        def configured() -> "requests.Session":
            return make_it_somehow()
    """, "app/client.py": """
        from app.base import build, configured
        def session():
            return build()
        a = session()
        b = configured()
        a.get("u")
        b.post("u")
    """})
    assert used(root, "requests", "app/client.py") == {(6, "requests.Session.get"),
                                                       (7, "requests.Session.post")}


def test_a_factory_that_imports_what_it_makes(tmp_path):
    root = project(tmp_path, {"app/__init__.py": """
        def create_app():
            import app.views
            from flask import Flask
            return Flask(__name__)
    """, "app/views.py": "", "run.py": "from app import create_app\ncreate_app().run()\n"})
    assert used(root, "flask", "run.py") == {(2, "flask.Flask.run")}


def test_enums_made_by_a_project_function_saleor(tmp_path):
    """saleor's to_enum(): typed as returning graphene.Enum, assigned to
    names annotated Final[graphene.Enum], and marked after."""
    root = project(tmp_path, {"core/__init__.py": "", "core/enums.py": """
        import graphene
        def to_enum(enum_cls, *, type_name=None) -> graphene.Enum:
            return graphene.Enum(type_name, [])
        class ErrorCode:
            pass
        ErrorCodeEnum: Final[graphene.Enum] = graphene.Enum.from_enum(ErrorCode)
        ErrorCodeEnum.doc_category = "orders"
    """, "account.py": """
        from typing import Final
        import graphene
        from core.enums import ErrorCodeEnum, to_enum
        AddressTypeEnum: Final[graphene.Enum] = to_enum(object)
        x = AddressTypeEnum.BILLING.value
        y = ErrorCodeEnum.REQUIRED
    """})
    assert (7, "graphene.Enum.doc_category") in used(root, "graphene", "core/enums.py")
    assert {(5, "graphene.Enum.BILLING.value"), (6, "graphene.Enum.REQUIRED")} <= used(root, "graphene",
                                                                                      "account.py")


def test_a_celery_app_reached_through_its_module_saleor(tmp_path):
    root = project(tmp_path, {"saleor/__init__.py": "", "saleor/celeryconf.py": """
        from celery import Celery
        app = Celery("saleor")
    """, "saleor/app/__init__.py": "", "saleor/app/tasks.py": """
        from .. import celeryconf
        @celeryconf.app.task
        def deliver():
            pass
    """})
    assert used(root, "celery", "saleor/app/tasks.py") == {(2, "celery.Celery.task")}


def test_a_decorator_is_not_read_in_its_function_body_saleor(tmp_path):
    """The task's body binds ``app`` to something else; ``@app.task`` is
    still the Celery app's."""
    root = project(tmp_path, {"celeryconf.py": """
        from celery import Celery
        app = Celery("saleor")
    """, "tasks.py": """
        from celeryconf import app
        @app.task(bind=True)
        def fetch(self, app_id):
            app = App.objects.get(id=app_id)
            return app.name
    """})
    assert used(root, "celery", "tasks.py") == {(2, "celery.Celery.task")}


# ── modules bound to a name ───────────────────────────────────────────────────

@pytest.mark.parametrize("importer, prefix", [
    ("import app.extensions as ext", "ext.db"),
    ("import app.extensions", "app.extensions.db"),
    ("from app import extensions", "extensions.db"),
    ("from . import extensions", "extensions.db"),
])
def test_an_object_reached_through_a_module_bound_to_a_name(tmp_path, importer, prefix):
    root = project(tmp_path, {"app/__init__.py": "", "app/extensions.py": FLASK_SQLALCHEMY,
                              "app/models.py": f"{importer}\nx = {prefix}.Column({prefix}.Integer)\n"})
    assert used(root, "sqlalchemy", "app/models.py") == {(2, "sqlalchemy.Column"), (2, "sqlalchemy.Integer")}


def test_a_module_name_bound_anew_is_not_that_module(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/extensions.py": FLASK_SQLALCHEMY,
                              "app/models.py": """
        import app.extensions as ext
        ext = None
        x = ext.db.Column
        def f(ext):
            return ext.db.Column
    """})
    assert used(root, "sqlalchemy", "app/models.py") == set()


# ── imports inside functions ──────────────────────────────────────────────────

def test_an_object_imported_inside_a_function(tmp_path):
    """The usual way round a circular import."""
    root = project(tmp_path, {"app/__init__.py": "", "app/extensions.py": FLASK_SQLALCHEMY,
                              "app/views.py": """
        def save(user):
            from .extensions import db
            db.session.add(user)
        def other(user):
            db.session.add(user)
    """})
    assert used(root, "sqlalchemy", "app/views.py") == {(3, "sqlalchemy.orm.Session.add"),
                                                        (3, "sqlalchemy.orm.Session")}


def test_a_factory_imported_inside_a_function(tmp_path):
    root = project(tmp_path, {"app/__init__.py": """
        from flask import Flask
        def create_app():
            return Flask(__name__)
    """, "manage.py": """
        def main():
            from app import create_app
            app = create_app()
            app.run()
    """})
    assert used(root, "flask", "manage.py") == {(4, "flask.Flask.run")}


# ── where a name stops being the object ───────────────────────────────────────

def test_a_rebound_name_is_not_the_object(tmp_path):
    root = project(tmp_path, {"a.py": FLASK_SQLALCHEMY, "b.py": """
        from a import db
        db = None
        x = db.Column
    """, "c.py": """
        from a import db
        def db():
            pass
        x = db.Column
    """})
    assert "db" not in project_objects(str(root)).get("b", {})
    assert used(root, "sqlalchemy", "b.py") == set()
    assert used(root, "sqlalchemy", "c.py") == set()


def test_a_pytest_fixture_named_like_the_object(tmp_path):
    root = project(tmp_path, {"a.py": FLASK_SQLALCHEMY, "conftest.py": """
        import pytest
        from a import db as _db
        @pytest.fixture
        def db():
            _db.create_all()
            yield _db
        def test_it(db):
            db.session.add(1)
    """})
    assert used(root, "sqlalchemy", "conftest.py") == set()
    assert used(root, "flask_sqlalchemy", "conftest.py") == {(5, "flask_sqlalchemy.SQLAlchemy.create_all")}


def test_parameters_lambdas_loops_and_handlers_have_names_of_their_own(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_sqlalchemy import SQLAlchemy
        db = SQLAlchemy()
        def f(db):
            return db.Column
        def g(*db):
            return db.Column
        h = lambda db: db.Column
        def k(items):
            for db in items:
                db.Column
        def m():
            try:
                pass
            except Exception as db:
                db.Column
        def n():
            import os as db
            return db.Column
        kept = db.Column
    """})
    assert used(root, "sqlalchemy", "app.py") == {(19, "sqlalchemy.Column")}


def test_comprehension_variables_are_their_own(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        s = requests.Session()
        a = [s.get(u) for s in pool]
        b = {s: s.get for s in pool}
        c = [s.get(u) for u in urls]
        d = s.get
        e = {s.upper() for s in names}
        f = sum(len(s.strip()) for s in names)
    """})
    assert used(root, "requests", "app.py") == {(2, "requests.Session"), (5, "requests.Session.get"),
                                                (6, "requests.Session.get")}


def test_a_class_attribute_does_not_hide_the_module_object(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_sqlalchemy import SQLAlchemy
        db = SQLAlchemy()
        class Config:
            db = None
            inside = db.Column
            def method(self):
                return db.Column
        after = db.Column
    """})
    assert used(root, "sqlalchemy", "app.py") == {(7, "sqlalchemy.Column"), (8, "sqlalchemy.Column")}
    assert (8, "flask_sqlalchemy.SQLAlchemy.Column") in used(root, "flask_sqlalchemy", "app.py")


def test_decorators_and_defaults_see_the_names_around_the_function(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask import Flask
        app = Flask(__name__)
        @app.route("/")
        def index(app=app.config):
            return app
    """})
    assert used(root, "flask", "app.py") == {(2, "flask.Flask"), (3, "flask.Flask.route"),
                                             (4, "flask.Flask.config")}


def test_annotations_say_what_a_name_holds_not_what_a_list_holds(tmp_path):
    root = project(tmp_path, {"app.py": """
        from typing import Optional, Union
        import requests
        def f(a: Optional[requests.Session], b: "requests.Session | None",
              c: Union[None, requests.Session], d: list[requests.Session], e: type[requests.Session]):
            a.get(1)
            b.get(2)
            c.get(3)
            d.append(4)
            e.request
    """})
    assert used(root, "requests", "app.py") == {
        (3, "requests.Session"), (4, "requests.Session"),
        (5, "requests.Session.get"), (6, "requests.Session.get"), (7, "requests.Session.get"),
        (9, "requests.Session.request")}


# ── skipping files that can't use the package stays exact ─────────────────────

def test_skipping_finds_exactly_what_parsing_everything_finds(tmp_path, monkeypatch):
    """Every way in above, where the module never names the package itself."""
    root = project(tmp_path, {"app/__init__.py": "", "app/extensions.py": FLASK_SQLALCHEMY, "app/factory.py": """
        from flask import Flask
        def create_app():
            return Flask(__name__)
    """, "app/local.py": """
        import flask_sqlalchemy
        def make():
            db = flask_sqlalchemy.SQLAlchemy()
            return db.Column
    """, "app/inside.py": """
        def save(user):
            from app.extensions import db
            db.session.add(user)
    """, "app/fixture.py": """
        from app.factory import create_app
        def client():
            return create_app().test_client()
    """, "app/alias.py": """
        import app.extensions as ext
        x = ext.db.Column
    """, "app/nothing.py": "x = 1\n"})
    packages = ("sqlalchemy", "flask", "flask_sqlalchemy")
    skipping = {p: sorted((u.file, u.line, u.attr_chain) for u in scan_directory(str(root), p)) for p in packages}
    monkeypatch.setattr(scanner, "_may_use", lambda source, names, *reached: bool(names))
    scanner.clear_memo()
    parsing = {p: sorted((u.file, u.line, u.attr_chain) for u in scan_directory(str(root), p)) for p in packages}
    assert skipping == parsing
    assert {Path(f).name for f, _, _ in skipping["sqlalchemy"]} == {"local.py", "inside.py", "alias.py"}
    assert {Path(f).name for f, _, _ in skipping["flask"]} == {"factory.py", "fixture.py"}


def test_a_single_file_finds_a_proxy_it_makes(tmp_path):
    path = tmp_path / "app.py"
    path.write_text("from flask_sqlalchemy import SQLAlchemy\ndb = SQLAlchemy()\nx = db.Column\n")
    assert [u.attr_chain for u in scan_file(str(path), "sqlalchemy")] == ["sqlalchemy.Column"]


def test_a_parameter_named_like_a_module_alias_shadows_it(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/extensions.py": FLASK_SQLALCHEMY,
                              "app/models.py": """
        import app.extensions as ext
        x = ext.db.Column
        def f(ext):
            return ext.db.Column
    """})
    assert used(root, "sqlalchemy", "app/models.py") == {(2, "sqlalchemy.Column")}


def test_a_call_is_told_from_a_definition():
    calls = scanner._calls
    assert calls("x = make_db()\n", {"make_db"})
    assert calls("x = ext.make_db (\n)\n", {"make_db"})
    assert calls("x = (make_db  # the factory\n    ())\n", {"make_db"})
    assert calls("x = make_db \\\n()\n", {"make_db"})
    assert not calls("def make_db():\n    pass\n", {"make_db"})
    assert not calls("async def make_db(app):\n    pass\n", {"make_db"})
    assert not calls("from app import make_db\nf = make_db\nremake_db()\n", {"make_db"})


def test_a_module_that_never_calls_a_factory_is_skipped():
    functions = {"create_app": "flask.Flask"}
    assert not scanner._may_use("from app import create_app\n__all__ = ['create_app']\n", ["flask"], None, functions)
    assert scanner._may_use("from app import create_app\nc = create_app().test_client()\n", ["flask"], None,
                            functions)
    imported = {(2, 4, "create_app"): (True, "flask.Flask")}
    assert not scanner._may_use("def f():\n    from app import create_app\n", ["flask"], None, None, imported)
    assert scanner._may_use("def f():\n    from app import create_app\n    create_app()\n", ["flask"], None,
                            None, imported)


def test_a_module_that_never_names_an_object_it_reaches_is_skipped():
    """saleor: a migration's ``import saleor.core`` binds ``saleor``, so it
    reaches every object under it, saleor.graphql.api.schema too; only a
    module naming ``schema`` can use that (``schema_editor`` is another name)."""
    reached = {"saleor.graphql.api.schema": "graphene.Schema"}
    migration = "import saleor.core\ndef forwards(apps, schema_editor):\n    schema_editor.execute('')\n"
    assert not scanner._may_use(migration, ["graphene"], reached)
    assert scanner._may_use("import saleor.core\nt = saleor.graphql.api.schema.get_type('X')\n", ["graphene"],
                            reached)
    assert scanner._may_use("from .ext import *\nx = db.Column\n", ["sqlalchemy"], {"db": "flask_sqlalchemy.SQLAlchemy"})
    # ｓｃｈｅｍａ is schema to Python
    assert scanner._may_use("import saleor.core\nt = saleor.graphql.api.ｓｃｈｅｍａ\n", ["graphene"], reached)


def test_skipping_modules_that_never_name_a_reached_object_stays_exact(tmp_path, monkeypatch):
    root = project(tmp_path, {"app/__init__.py": "", "app/core.py": "x = 1\n", "app/api.py": """
        import graphene
        schema = graphene.Schema(query=None)
    """, "app/migration.py": """
        import app.core
        def forwards(apps, schema_editor):
            schema_editor.execute("")
    """, "app/user.py": """
        import app.core
        t = app.api.schema.get_type("Query")
    """})
    assert used(root, "graphene", "app/user.py") == {(2, "graphene.Schema.get_type")}
    skipping = sorted((u.file, u.line, u.attr_chain) for u in scan_directory(str(root), "graphene"))
    monkeypatch.setattr(scanner, "_may_use", lambda source, names, *reached: bool(names))
    scanner.clear_memo()
    assert sorted((u.file, u.line, u.attr_chain) for u in scan_directory(str(root), "graphene")) == skipping


def test_an_annotation_names_the_class_unless_another_package_made_it(tmp_path):
    """saleor: ``task_logger: logging.Logger = get_task_logger(__name__)`` is
    celery's object to a scan for celery; ``x: Any`` says nothing."""
    root = project(tmp_path, {"app.py": """
        import logging
        from typing import Any
        import requests
        from celery.utils.log import get_task_logger
        from sqlalchemy import create_engine
        from sqlalchemy.engine import Engine
        task_logger: logging.Logger = get_task_logger(__name__)
        session: Any = requests.Session()
        engine: Engine = create_engine("sqlite://")
    """, "use.py": """
        from app import engine, session, task_logger
        task_logger.info("x")
        session.get("u")
        engine.dispose()
    """})
    objects = project_objects(str(root))["use"]
    assert objects == {"task_logger": "celery.utils.log.get_task_logger", "session": "requests.Session",
                       "engine": "sqlalchemy.engine.Engine"}
    assert used(root, "celery", "use.py") == {(2, "celery.utils.log.get_task_logger.info")}
    assert used(root, "requests", "use.py") == {(3, "requests.Session.get")}
    assert used(root, "sqlalchemy", "use.py") == {(4, "sqlalchemy.engine.Engine.dispose")}


def test_a_factory_made_proxy_inside_a_function(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/factory.py": """
        from flask_sqlalchemy import SQLAlchemy
        def make_db():
            return SQLAlchemy()
    """, "app/models.py": """
        from app.factory import make_db
        def build():
            db = make_db()
            return db.Column(db.Integer)
    """})
    assert used(root, "sqlalchemy", "app/models.py") == {(4, "sqlalchemy.Column"), (4, "sqlalchemy.Integer")}


def test_a_walrus_binds_what_it_assigns_saleor(tmp_path):
    """``if error := check_for_duplicates(...): error.code = ...``"""
    root = project(tmp_path, {"validators.py": """
        from django.core.exceptions import ValidationError
        def check_for_duplicates(data) -> ValidationError | None:
            return None
    """, "mutation.py": """
        from validators import check_for_duplicates
        def clean(data):
            if error := check_for_duplicates(data):
                error.code = "duplicated"
    """})
    assert used(root, "django", "mutation.py") == {(4, "django.core.exceptions.ValidationError.code")}


def test_del_and_augmented_assignment_rebind(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def f():
            s = requests.Session()
            s.get(1)
            del s
            s.get(2)
        def g():
            s = requests.Session()
            s += 1
            s.get(3)
    """})
    assert used(root, "requests", "app.py") == {(3, "requests.Session"), (4, "requests.Session.get"),
                                                (8, "requests.Session")}


def test_with_as_binds_a_proxy(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_sqlalchemy import SQLAlchemy
        def f(app):
            with SQLAlchemy(app) as db:
                return db.Column
    """})
    assert used(root, "sqlalchemy", "app.py") == {(4, "sqlalchemy.Column")}


def test_a_factory_of_the_same_module_called_inside_a_function(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask import Flask
        from flask_sqlalchemy import SQLAlchemy
        def create_app():
            return Flask(__name__)
        def make_db():
            return SQLAlchemy()
        def test_index():
            app = create_app()
            app.test_client()
            db = make_db()
            return db.Column
    """})
    assert used(root, "flask", "app.py") == {(4, "flask.Flask"), (9, "flask.Flask.test_client")}
    assert used(root, "sqlalchemy", "app.py") == {(11, "sqlalchemy.Column")}


FACTORIES = """
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy
    def create_app():
        return Flask(__name__)
    def make_db():
        return SQLAlchemy()
"""


@pytest.mark.parametrize("importer, prefix", [
    ("import app.factory as factory", "factory."),
    ("import app.factory", "app.factory."),
    ("from app import factory", "factory."),
    ("from . import factory", "factory."),
])
def test_a_factory_reached_through_its_module_inside_a_function(tmp_path, importer, prefix):
    tests = (f"{importer}\ndef test_index():\n    flask_app = {prefix}create_app()\n    flask_app.test_client()\n"
             f"    db = {prefix}make_db()\n    return db.Column\n")
    root = project(tmp_path, {"app/__init__.py": "", "app/factory.py": FACTORIES, "app/tests.py": tests})
    assert used(root, "flask", "app/tests.py") == {(4, "flask.Flask.test_client")}
    assert used(root, "sqlalchemy", "app/tests.py") == {(6, "sqlalchemy.Column")}


def test_typing_annotations_say_nothing_about_what_a_name_holds(tmp_path):
    """Scanning typing_extensions itself: a name annotated ``Any`` or
    ``Self`` is not one of its objects, so what is read off it is not its API."""
    root = project(tmp_path, {"app.py": """
        import typing_extensions as te
        def load() -> te.Any:
            return {}
        def f(item: te.Self):
            data = load()
            data.keys()
            item.save()
            local: te.Any = data
            local.get(1)
        x: te.Any = load()
        x.items()
    """})
    assert used(root, "typing_extensions", "app.py") == {
        (2, "typing_extensions.Any"), (4, "typing_extensions.Self"), (8, "typing_extensions.Any"),
        (10, "typing_extensions.Any")}


def test_a_factory_returns_what_its_first_telling_return_gives(tmp_path):
    """``return None`` and a module-level name holding nothing say nothing;
    the same function is read the same way from its own module and another,
    and what a call of it returns is read straight off the call."""
    root = project(tmp_path, {"app/__init__.py": "", "app/factory.py": """
        from flask_sqlalchemy import SQLAlchemy
        _db = None
        def get_db(app=None):
            if app is None:
                return None
            if _db is not None:
                return _db
            return SQLAlchemy(app)
        def here():
            return get_db().Column, get_db().session.add
    """, "app/models.py": """
        from app.factory import get_db
        def f():
            db = get_db()
            return db.Column, get_db().session.add
    """})
    assert used(root, "sqlalchemy", "app/factory.py") == {
        (10, "sqlalchemy.Column"), (10, "sqlalchemy.orm.Session.add"), (10, "sqlalchemy.orm.Session")}
    assert used(root, "sqlalchemy", "app/models.py") == {
        (4, "sqlalchemy.Column"), (4, "sqlalchemy.orm.Session.add"), (4, "sqlalchemy.orm.Session")}


# ── each way Python binds a name ─────────────────────────────────────────────

def test_unpacking_rebinds_each_name(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def f(items):
            s = requests.Session()
            t = requests.Session()
            s, other = items
            first, *t = items
            s.get(1)
            t.get(2)
    """})
    assert used(root, "requests", "app.py") == {(3, "requests.Session"), (4, "requests.Session")}


def test_keyword_only_and_positional_only_parameters_shadow(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        s = requests.Session()
        def f(s, /):
            s.get(1)
        def g(*, s):
            s.get(2)
        s.get(3)
    """})
    assert used(root, "requests", "app.py") == {(2, "requests.Session"), (7, "requests.Session.get")}


def test_a_class_or_function_defined_in_a_function_rebinds_its_name(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def f():
            s = requests.Session()
            class s:
                pass
            s.get(1)
            t = requests.Session()
            def t():
                pass
            t.get(2)
    """})
    assert used(root, "requests", "app.py") == {(3, "requests.Session"), (7, "requests.Session")}


def test_class_decorators_are_read(tmp_path):
    root = project(tmp_path, {"models.py": """
        import attr
        @attr.s(frozen=True)
        class Point:
            x = attr.ib()
    """})
    assert used(root, "attr", "models.py") == {(2, "attr.s"), (4, "attr.ib")}


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameters are Python 3.12 syntax")
def test_type_parameter_bounds_are_read(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def fetch[S: requests.Session](session: S) -> S:
            return session
        class Pool[S: requests.Session]:
            pass
    """})
    assert used(root, "requests", "app.py") == {(2, "requests.Session"), (4, "requests.Session")}


def test_a_relative_import_of_a_module_named_like_the_package(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/requests.py": "def get():\n    pass\n",
                              "app/views.py": """
        from .requests import *
        from .requests import get
        get()
    """})
    assert [u for u in scan_directory(str(root), "requests") if u.file.endswith("views.py")] == []


def test_annotated_metadata_is_not_the_type(tmp_path):
    root = project(tmp_path, {"api.py": """
        from typing import Annotated
        import fastapi
        def endpoint(token: Annotated[str, fastapi.Header]):
            return token.upper()
    """})
    assert used(root, "fastapi", "api.py") == {(3, "fastapi.Header")}


def test_a_maker_reached_through_a_module_imported_from_its_package(tmp_path):
    root = project(tmp_path, {"app.py": """
        from flask_sqlalchemy import extension
        def f(app):
            db = extension.SQLAlchemy(app)
            return db.Column
    """})
    assert used(root, "sqlalchemy", "app.py") == {(4, "sqlalchemy.Column")}


def test_a_submodule_wins_over_a_package_attribute_of_its_name(tmp_path):
    """``import app.ext`` makes ``app.ext`` the submodule, whatever
    app/__init__.py bound to ``ext``."""
    root = project(tmp_path, {"app/__init__.py": """
        from flask_sqlalchemy import SQLAlchemy
        ext = SQLAlchemy()
    """, "app/ext.py": FLASK_SQLALCHEMY, "views.py": """
        import app.ext
        x = app.ext.db.Column
    """})
    assert used(root, "sqlalchemy", "views.py") == {(2, "sqlalchemy.Column")}


# ── what a module leaves in a name, for the modules importing it ─────────────

def test_a_declaration_without_a_value_binds_nothing(tmp_path):
    root = project(tmp_path, {"ext.py": """
        from typing import Any
        from flask_sqlalchemy import SQLAlchemy
        db = SQLAlchemy()
        db: Any
    """, "models.py": """
        from ext import db
        x = db.Column
    """})
    assert used(root, "sqlalchemy", "models.py") == {(2, "sqlalchemy.Column")}


def test_an_object_a_module_makes_with_its_own_factory_used_elsewhere(tmp_path):
    root = project(tmp_path, {"ext.py": """
        from flask_sqlalchemy import SQLAlchemy
        def make_db():
            return SQLAlchemy()
        db = make_db()
    """, "models.py": """
        from ext import db
        x = db.Column
    """})
    assert used(root, "sqlalchemy", "models.py") == {(2, "sqlalchemy.Column")}


def test_the_last_definition_of_a_factory_is_the_one_called(tmp_path):
    root = project(tmp_path, {"ext.py": """
        from flask_sqlalchemy import SQLAlchemy
        def make_db():
            return None
        def make_db():
            return SQLAlchemy()
        db = make_db()
    """, "models.py": """
        from ext import db
        x = db.Column
    """})
    assert used(root, "sqlalchemy", "models.py") == {(2, "sqlalchemy.Column")}


def test_a_module_object_rebound_by_unpacking_an_import_or_del(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/other.py": "db = None\n", "app/ext.py": """
        from flask_sqlalchemy import SQLAlchemy
        db = SQLAlchemy()
        cache = SQLAlchemy()
        pool = SQLAlchemy()
        store = SQLAlchemy()
        db, other = None, 1
        del cache
        from .other import db as pool
        import json as store
    """, "models.py": """
        from app.ext import db, cache, pool, store
        x = db.Column, cache.Column, pool.Column, store.Column
    """})
    assert project_objects(str(root)).get("app.ext", {}) == {}
    assert used(root, "sqlalchemy", "models.py") == set()


def test_a_function_returning_a_module_object(tmp_path):
    root = project(tmp_path, {"ext.py": """
        from flask_sqlalchemy import SQLAlchemy
        db = SQLAlchemy()
        def get_db():
            return db
    """, "models.py": """
        from ext import get_db
        def f():
            return get_db().Column
    """})
    assert used(root, "sqlalchemy", "models.py") == {(3, "sqlalchemy.Column")}


def test_awaited_factories(tmp_path):
    root = project(tmp_path, {"db.py": """
        import asyncpg
        from flask_sqlalchemy import SQLAlchemy
        async def connect(dsn):
            return await asyncpg.connect(dsn)
        async def make_db():
            return SQLAlchemy()
    """, "app.py": """
        from db import connect, make_db
        async def main():
            conn = await connect("postgresql://")
            await conn.fetch("select 1")
            db = await make_db()
            return db.Column
    """})
    assert used(root, "asyncpg", "app.py") == {(4, "asyncpg.connect.fetch")}
    assert used(root, "sqlalchemy", "app.py") == {(6, "sqlalchemy.Column")}


def test_a_function_returns_its_own_returns_not_those_inside_it(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def decorator(f):
            def inner():
                return requests.Session()
            return inner
        wrapped = decorator(print)
        wrapped.get(1)
        def g():
            w = decorator(print)
            w.get(2)
    """})
    assert used(root, "requests", "app.py") == {(4, "requests.Session")}


def test_both_readings_of_a_function_agree(tmp_path):
    """A function with several telling returns is read the same way from its
    own module and from another: by the first, in source order."""
    root = project(tmp_path, {"client.py": """
        import requests
        def client(retry):
            if retry:
                return requests.Session()
            return requests.get("https://example.org")
        def here():
            client(True).mount("x", None)
            pick(True).mount("x", None)
        def pick(retry):
            if retry:
                return requests.Session()
            else:
                return requests.get("https://example.org")
    """, "app.py": """
        from client import client, pick
        def there():
            client(True).mount("x", None)
            pick(True).mount("x", None)
    """})
    assert {(7, "requests.Session.mount"), (8, "requests.Session.mount")} <= used(root, "requests", "client.py")
    assert used(root, "requests", "app.py") == {(3, "requests.Session.mount"), (4, "requests.Session.mount")}


HELPERS = """
    import requests
    def session():
        s = requests.Session()
        s.headers["a"] = "b"
        return s
    def configured():
        s = requests.Session()
        class Config:
            s = None
        return s
    class Client:
        def session(self):
            s = requests.Session()
            s.headers["a"] = "b"
            return s
        def configured(self):
            s = requests.Session()
            class Config:
                s = None
            return s
        def run(self):
            self.session().mount("x", None)
            self.configured().mount("x", None)
    def here():
        session().mount("x", None)
        configured().mount("x", None)
"""
HELPERS_MOUNTED = {(22, "requests.Session.mount"), (23, "requests.Session.mount"),
                   (25, "requests.Session.mount"), (26, "requests.Session.mount")}


def test_a_function_returning_its_own_name_returns_what_the_name_holds(tmp_path):
    """``s = requests.Session(); ...; return s``, read from the function's
    own module, a method's and another module; ``s.headers[...] = ...``
    leaves s as it was, and a class defined in the function keeps its names
    to itself. Methods are read by the module alone, as is a file scanned
    by itself."""
    root = project(tmp_path, {"helpers.py": HELPERS, "app.py": """
        from helpers import session, configured
        session().mount("x", None)
        configured().mount("x", None)
    """})
    assert used(root, "requests", "helpers.py") >= HELPERS_MOUNTED
    assert used(root, "requests", "app.py") == {(2, "requests.Session.mount"), (3, "requests.Session.mount")}
    alone = {(u.line, u.attr_chain) for u in scan_file(str(root / "helpers.py"), "requests")}
    assert alone >= HELPERS_MOUNTED


def test_a_name_unpacked_from_a_call_is_not_what_the_call_made(tmp_path):
    """``fig, ax = plt.subplots(); return fig``: fig is one of the things
    subplots returns, not subplots' result, from either reading."""
    root = project(tmp_path, {"plots.py": """
        import matplotlib.pyplot as plt
        def figure():
            fig, ax = plt.subplots()
            return fig
        def here():
            figure().savefig("a.png")
    """, "report.py": """
        from plots import figure
        figure().savefig("b.png")
    """})
    assert used(root, "matplotlib", "plots.py") == {(3, "matplotlib.pyplot.subplots")}
    assert used(root, "matplotlib", "report.py") == set()


def test_a_nested_class_keeps_its_attributes_to_itself(tmp_path):
    """``self.engine`` set in a nested class's method is that class's, not
    the outer class's."""
    root = project(tmp_path, {"app.py": """
        from sqlalchemy import create_engine
        class Outer:
            class Inner:
                def __init__(self):
                    self.engine = create_engine("sqlite://")
                def run(self):
                    return self.engine.connect()
            def run(self):
                return self.engine.connect()
    """})
    assert used(root, "sqlalchemy", "app.py") == {(5, "sqlalchemy.create_engine"),
                                                  (7, "sqlalchemy.create_engine.connect")}


def test_a_function_reads_its_own_names_not_those_of_functions_inside_it(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def outer():
            def inner():
                s = requests.Session()
                return s.get
            return s
        def f():
            outer().get(1)
    """})
    assert used(root, "requests", "app.py") == {(4, "requests.Session"), (5, "requests.Session.get")}


def test_what_a_function_returns_follows_its_own_names(tmp_path):
    """Its assignments in source order, the last leaving the name; a name it
    binds any other way (a parameter, a loop) is its own too, not the
    module's; ``global`` makes it the module's. Read alike from its own
    module and another."""
    root = project(tmp_path, {"ext.py": """
        import requests
        from flask_sqlalchemy import SQLAlchemy
        db = SQLAlchemy()
        def lazy():
            client = None
            if True:
                client = requests.Session()
            return client
        def wrapped():
            client = requests.Session()
            client = wrap(client)
            return client
        def param(db):
            return db
        def looped(dbs):
            for db in dbs:
                return db
        def declared():
            global db
            return db
        def reset(retry):
            if retry:
                client = requests.Session()
            client = wrap(client)
            return client
        def here():
            lazy().get(3)
            wrapped().get(4)
            reset(True).get(5)
    """, "app.py": """
        from ext import lazy, wrapped, param, looped, declared, reset
        def f():
            lazy().get(1)
            wrapped().get(2)
            param(None).Column
            looped([]).Column
            declared().Column
            reset(True).get(6)
    """})
    assert used(root, "requests", "ext.py") == {(7, "requests.Session"), (10, "requests.Session"),
                                                (23, "requests.Session"), (27, "requests.Session.get")}
    assert used(root, "requests", "app.py") == {(3, "requests.Session.get")}
    assert used(root, "sqlalchemy", "app.py") == {(7, "sqlalchemy.Column")}


@pytest.mark.parametrize("body", [
    "def get(db, /):\n    return db\n",
    "def get(db):\n    return db\n",
    "def get(*, db):\n    return db\n",
    "def get(*db):\n    return db\n",
    "def get(**db):\n    return db\n",
    "def get():\n    db = None\n    return db\n",
    "def get():\n    db, x = 1, 2\n    return db\n",
    "def get():\n    db: int = 1\n    return db\n",
    "def get():\n    db += 1\n    return db\n",
    "def get():\n    del db\n    return db\n",
    "def get():\n    if (db := None):\n        pass\n    return db\n",
    "def get():\n    x = [(db := y) for y in ()]\n    return db\n",
    "def get():\n    x = [y for y in () if (db := y)]\n    return db\n",
    "def get():\n    x = [y for y in (db := [])]\n    return db\n",
    "def get():\n    db = SQLAlchemy()\n    db = None\n    return db\n",
    "def get():\n    for db in []:\n        return db\n",
    "def get():\n    with open('x') as db:\n        return db\n",
    "def get():\n    import json as db\n    return db\n",
    "def get():\n    from json import loads as db\n    return db\n",
    "def get():\n    def db():\n        pass\n    return db\n",
    "def get():\n    class db:\n        pass\n    return db\n",
    "def get():\n    try:\n        pass\n    except Exception as db:\n        return db\n",
    "def get(x):\n    match x:\n        case {'k': db}:\n            return db\n",
    "def get(x):\n    match x:\n        case [*db]:\n            return db\n",
    "def get(x):\n    match x:\n        case {**db}:\n            return db\n",
])
def test_a_name_a_function_binds_is_its_own(tmp_path, body):
    root = project(tmp_path, {"ext.py": "from flask_sqlalchemy import SQLAlchemy\ndb = SQLAlchemy()\n" + body,
                              "models.py": "from ext import get\nx = get().Column\n"})
    assert used(root, "sqlalchemy", "models.py") == set()


@pytest.mark.parametrize("body", [
    "def get():\n    return db\n",
    "def get():\n    global db\n    return db\n",
    "def get():\n    global db\n    for db in [db]:\n        pass\n    return db\n",
    "def get():\n    x = [db for db in ()]\n    return db\n",
    "def get():\n    f = lambda: (db := 1)\n    return db\n",
])
def test_a_name_a_function_only_reads_is_the_modules(tmp_path, body):
    root = project(tmp_path, {"ext.py": "from flask_sqlalchemy import SQLAlchemy\ndb = SQLAlchemy()\n" + body,
                              "models.py": "from ext import get\nx = get().Column\n"})
    assert used(root, "sqlalchemy", "models.py") == {(2, "sqlalchemy.Column")}


def test_a_factory_making_two_packages_objects_is_read_per_package_saleor(tmp_path):
    """saleor's create_connection_slice: one branch returns what graphql_relay's
    connection_from_list_slice makes, the other an annotated graphene
    Connection. Scanned for graphene, the result is graphene's; scanned for
    graphql_relay, graphql_relay's, as for an annotation X | Y; and alike
    from the factory's own module."""
    root = project(tmp_path, {"connection.py": """
        from graphene.relay import Connection
        from graphql_relay import connection_from_list_slice
        def from_queryset(qs) -> Connection:
            ...
        def from_list(items):
            return connection_from_list_slice(items)
        def create_slice(iterable):
            if isinstance(iterable, list):
                return from_list(iterable)
            slice = from_queryset(iterable)
            return slice
        def here(items):
            return create_slice(items).edges
    """, "types.py": """
        from connection import create_slice
        def resolve(items):
            slice = create_slice(items)
            return slice.edges
    """})
    assert used(root, "graphene", "types.py") == {(4, "graphene.relay.Connection.edges")}
    assert used(root, "graphql_relay", "types.py") == {(4, "graphql_relay.connection_from_list_slice.edges")}
    assert (13, "graphene.relay.Connection.edges") in used(root, "graphene", "connection.py")
    assert (13, "graphql_relay.connection_from_list_slice.edges") in used(root, "graphql_relay", "connection.py")


def test_a_bare_call_is_never_a_method_of_the_same_name_saleor(tmp_path):
    """saleor's Query.resolve_pages calls resolve_pages, the function it
    imports: what the method returns says nothing about that call."""
    root = project(tmp_path, {"resolvers.py": """
        def resolve_pages(info):
            return ChannelQsContext()
    """, "schema.py": """
        import requests
        from resolvers import resolve_pages
        class Query:
            def resolve_pages(self, info):
                def _resolve():
                    qs = resolve_pages(info)
                    return qs.qs
                return requests.Session()
            def other(self):
                return self.resolve_pages(None).get(1)
    """})
    assert used(root, "requests", "schema.py") == {(8, "requests.Session"), (10, "requests.Session.get")}


def test_else_blocks_and_bare_handlers_are_read(tmp_path):
    root = project(tmp_path, {"app.py": """
        import requests
        def f(urls):
            s = requests.Session()
            for u in urls:
                pass
            else:
                s.get(1)
            try:
                pass
            except:
                s.get(2)
    """})
    assert used(root, "requests", "app.py") == {(3, "requests.Session"), (7, "requests.Session.get"),
                                                (11, "requests.Session.get")}


def test_class_keywords_are_read(tmp_path):
    root = project(tmp_path, {"models.py": """
        import sqlalchemy.orm
        class Base(metaclass=sqlalchemy.orm.DeclarativeMeta):
            pass
    """})
    assert used(root, "sqlalchemy", "models.py") == {(2, "sqlalchemy.orm"), (2, "sqlalchemy.orm.DeclarativeMeta")}


def test_an_instance_reached_through_a_module_is_forgotten_with_the_module(tmp_path):
    root = project(tmp_path, {"app/__init__.py": "", "app/clients.py": """
        import requests
        session = requests.Session()
    """, "app/views.py": """
        import app.clients as clients
        def f(clients):
            return clients.session.get(1)
        def g():
            return clients.session.get(2)
    """})
    assert used(root, "requests", "app/views.py") == {(5, "requests.Session.get")}
