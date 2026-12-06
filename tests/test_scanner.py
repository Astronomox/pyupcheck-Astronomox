"""Tests for the AST-based code scanner."""

import contextlib
import os
import tempfile
import textwrap

from depshift.scanner import scan_directory, scan_file


def write_temp(code: str, suffix=".py") -> str:
    f = tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False)
    f.write(textwrap.dedent(code))
    f.close()
    return f.name


def cleanup(*paths):
    for p in paths:
        with contextlib.suppress(Exception):
            os.unlink(p)


# ── basic imports ────────────────────────────────────────────────────────────

def test_detects_simple_import():
    path = write_temp("import requests\n")
    try:
        usages = scan_file(path, "requests")
        apis = [u.attr_chain for u in usages]
        assert "requests" in apis
    finally:
        cleanup(path)


def test_detects_from_import():
    path = write_temp("from requests import get\n")
    try:
        usages = scan_file(path, "requests")
        apis = [u.attr_chain for u in usages]
        assert "requests.get" in apis
    finally:
        cleanup(path)


def test_detects_aliased_import():
    path = write_temp("import requests as req\nreq.get('http://example.com')\n")
    try:
        usages = scan_file(path, "requests")
        apis = [u.attr_chain for u in usages]
        assert any("requests" in a for a in apis)
    finally:
        cleanup(path)


# ── function calls ───────────────────────────────────────────────────────────

def test_detects_function_call():
    path = write_temp("import requests\nrequests.get('http://example.com')\n")
    try:
        usages = scan_file(path, "requests")
        calls = [u for u in usages if u.usage_type == "function_call"]
        assert any(u.attr_chain == "requests.get" for u in calls)
    finally:
        cleanup(path)


def test_captures_kwargs():
    path = write_temp("import requests\nrequests.get('http://x.com', verify=False, timeout=5)\n")
    try:
        usages = scan_file(path, "requests")
        call = next(u for u in usages if u.usage_type == "function_call" and "get" in u.attr_chain)
        assert call.kwargs is not None
        assert "verify" in call.kwargs
        assert "timeout" in call.kwargs
    finally:
        cleanup(path)


def test_detects_nested_attr_chain():
    path = write_temp("import requests\nfrom requests.packages import urllib3\n")
    try:
        usages = scan_file(path, "requests")
        apis = [u.attr_chain for u in usages]
        assert any("requests" in a for a in apis)
    finally:
        cleanup(path)


# ── dynamic imports ──────────────────────────────────────────────────────────

def test_detects_importlib_import_module():
    path = write_temp("import importlib\nmod = importlib.import_module('flask')\n")
    try:
        usages = scan_file(path, "flask")
        assert any(u.usage_type == "dynamic_import" for u in usages)
    finally:
        cleanup(path)


def test_detects_dunder_import():
    path = write_temp("mod = __import__('flask')\n")
    try:
        usages = scan_file(path, "flask")
        assert any(u.usage_type == "dynamic_import" for u in usages)
    finally:
        cleanup(path)


# ── exclusions ───────────────────────────────────────────────────────────────

def test_no_false_positives_other_package():
    path = write_temp("import flask\nflask.Flask(__name__)\n")
    try:
        usages = scan_file(path, "requests")
        assert len(usages) == 0
    finally:
        cleanup(path)


def test_syntax_error_returns_empty():
    path = write_temp("def broken(\n")
    try:
        usages = scan_file(path, "requests")
        assert usages == []
    finally:
        cleanup(path)


# ── directory scan ───────────────────────────────────────────────────────────

def test_scan_directory():
    with tempfile.TemporaryDirectory() as d:
        f1 = os.path.join(d, "a.py")
        f2 = os.path.join(d, "b.py")
        with open(f1, "w") as f:
            f.write("import requests\n")
        with open(f2, "w") as f:
            f.write("import flask\n")
        usages = scan_directory(d, "requests")
        assert any("requests" in u.attr_chain for u in usages)
        assert all("flask" not in u.attr_chain for u in usages)


def test_scan_directory_excludes_venv():
    with tempfile.TemporaryDirectory() as d:
        venv_dir = os.path.join(d, ".venv")
        os.makedirs(venv_dir)
        with open(os.path.join(venv_dir, "site.py"), "w") as f:
            f.write("import requests\n")
        usages = scan_directory(d, "requests")
        assert len(usages) == 0


# ── import names that differ from the distribution ───────────────────────────

def test_scan_multiple_import_names():
    path = write_temp("import attr\nimport attrs\nattr.s()\nattrs.define()\n")
    try:
        apis = {u.attr_chain for u in scan_file(path, ["attr", "attrs"])}
        assert {"attr.s", "attrs.define"} <= apis
    finally:
        cleanup(path)


def test_dotted_import_binds_top_name():
    path = write_temp("import yaml.constructor\nyaml.safe_load('a: 1')\n")
    try:
        apis = [u.attr_chain for u in scan_file(path, "yaml")]
        assert "yaml.safe_load" in apis
    finally:
        cleanup(path)


def test_namespace_package_import():
    path = write_temp("import google.protobuf.message\n"
                      "from google.protobuf import json_format\n"
                      "json_format.MessageToDict(x)\n")
    try:
        apis = [u.attr_chain for u in scan_file(path, "google.protobuf")]
        assert "google.protobuf.message" in apis
        assert "google.protobuf.json_format.MessageToDict" in apis
    finally:
        cleanup(path)


def test_relative_import_ignored():
    path = write_temp("from .yaml import load\n")
    try:
        assert scan_file(path, "yaml") == []
    finally:
        cleanup(path)


def test_star_import_recorded():
    path = write_temp("from yaml import *\n")
    try:
        assert [u.attr_chain for u in scan_file(path, "yaml")] == ["yaml"]
    finally:
        cleanup(path)


def test_getattr_with_literal_name(tmp_path):
    from depshift.scanner import scan_file
    f = tmp_path / "a.py"
    f.write_text("import numpy as np\nfrom numpy import linalg\n"
                 "a = getattr(np, 'float_')\nb = getattr(np, 'float_', 0)\n"
                 "c = getattr(linalg, 'norm')\nd = getattr(np, x)\ne = getattr(obj, 'float_')\n")
    dyn = [(u.line, u.attr_chain) for u in scan_file(str(f), "numpy") if u.usage_type == "dynamic_attribute"]
    assert dyn == [(3, "numpy.float_"), (5, "numpy.linalg.norm")]


def test_records_the_object_a_usage_goes_through():
    """``mnist.data`` goes through what fetch_mldata returned, ``s.get``
    through a Session the code made; the making lines hold nothing."""
    path = write_temp("""
        from sklearn.datasets import fetch_mldata
        import requests

        mnist = fetch_mldata('MNIST original')
        print(mnist.data)
        s = requests.Session()
        s.get('https://example.com')
    """)
    try:
        sk = {(u.attr_chain, u.usage_type): u.held for u in scan_file(path, "sklearn")}
        assert sk[("sklearn.datasets.fetch_mldata", "function_call")] is None
        assert sk[("sklearn.datasets.fetch_mldata.data", "attribute_access")] == "sklearn.datasets.fetch_mldata"
        rq = {(u.attr_chain, u.usage_type): u.held for u in scan_file(path, "requests")}
        assert rq[("requests.Session", "function_call")] is None
        assert rq[("requests.Session.get", "function_call")] == "requests.Session"
    finally:
        cleanup(path)


def test_what_the_line_does_next_with_an_object():
    """``then``: "." when the line goes on to a member (a usage of its own),
    "[]" when it indexes the object, None for anything else, and None when
    the line does more than one of these with it."""
    path = write_temp("""
        import numpy as np
        from numpy import r_
        np.linalg.norm([1])
        np.linalg[0]
        print(np.linalg)
        r_[1, 2]
        np.linalg.norm([1]); print(np.linalg)
        np.random.RandomState(0).rand(3)
        np.random.RandomState(0)[0]
    """)
    try:
        then = {(u.line, u.attr_chain): u.then for u in scan_file(path, "numpy")}
        assert then[(9, "numpy.random.RandomState")] == "."  # what it returned goes on to rand
        assert then[(10, "numpy.random.RandomState")] is None  # what indexing returns isn't followed
        assert then[(4, "numpy.linalg")] == "."
        assert then[(4, "numpy.linalg.norm")] is None
        assert then[(5, "numpy.linalg")] == "[]"
        assert then[(6, "numpy.linalg")] is None
        assert then[(7, "numpy.r_")] == "[]"
        assert then[(8, "numpy.linalg")] is None
    finally:
        cleanup(path)
