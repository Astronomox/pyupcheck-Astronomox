"""Tests never touch the network: any real HTTP request fails loudly."""

import pytest


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def blocked(url, *a, **k):
        raise NetworkBlocked(f"test tried to fetch {url}")
    import depshift.http
    monkeypatch.setattr(depshift.http, "http_get", blocked)
    import depshift.apisurface
    import depshift.changelog
    monkeypatch.setattr(depshift.changelog, "http_get", blocked)
    monkeypatch.setattr(depshift.apisurface, "http_get", blocked)
    # the URL policy resolves host names: answer "public" without DNS
    monkeypatch.setattr(depshift.http, "_resolves_internal", lambda host: False)
    # never use the developer's own GitHub CLI token, or carry state between tests
    monkeypatch.setattr(depshift.changelog, "_found_token", [None])
    monkeypatch.setattr(depshift.changelog, "_api_exhausted", [])
    monkeypatch.setattr(depshift.changelog, "_api_remaining", [None])
    monkeypatch.setattr(depshift.changelog, "_files_memo", {})
    monkeypatch.setattr(depshift.changelog, "_fresh_after", {})
    monkeypatch.setattr(depshift.changelog, "_NOTHING_THERE", (404, 400, 403))
    monkeypatch.delenv("GH_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _private_cache(monkeypatch, tmp_path):
    """Never read or write the real ~/.cache/pyupcheck from tests."""
    import depshift.cache
    monkeypatch.setattr(depshift.cache, "CACHE_DIR", tmp_path / "pyupcheck-cache")
    monkeypatch.setattr(depshift.cache, "_disabled", False)
    monkeypatch.setattr(depshift.cache, "_rebuilt", False)
    monkeypatch.setattr(depshift.cache, "_recorded", None)
    monkeypatch.setattr(depshift.cache, "_ttl_scale", 1.0)


@pytest.fixture(autouse=True)
def _no_shared_index(monkeypatch):
    """Checks in tests never read the shared index (its own tests turn it on)."""
    import depshift.shared_index as shared
    monkeypatch.setattr(shared, "_off", True)
    monkeypatch.setattr(shared, "_manifest", None)
    monkeypatch.setattr(shared, "_taken", set())
    monkeypatch.setattr(shared, "_added", [0, 0])
    monkeypatch.setattr(shared, "_surface_files", {})
    monkeypatch.setattr(shared, "_surface_locks", {})
    monkeypatch.setattr(shared, "_surfaces_taken", [0])
    monkeypatch.setattr(shared, "_projects_tried", set())


@pytest.fixture(autouse=True)
def _no_installed_copies(monkeypatch):
    """Deep mode never reads this machine's installed packages in tests
    (their own tests point it at folders they make)."""
    import depshift.apisurface as api
    monkeypatch.setattr(api, "_this_python", False)
    monkeypatch.setattr(api, "_projects", [])
    monkeypatch.setattr(api, "_site_dirs", None)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)


@pytest.fixture(autouse=True)
def _fresh_scans():
    """Scans remembered by one test are never reused by another."""
    from depshift import scanner
    scanner.clear_memo()
    yield
    scanner.clear_memo()
