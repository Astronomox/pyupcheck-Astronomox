"""--timings: what is recorded (stages, requests by site, cache) and how the
report reads; it goes to stderr, so a JSON report on stdout stays clean."""

import json

import httpx
import pytest
from click.testing import CliRunner

from depshift import cache, cli, http, timings


@pytest.fixture(autouse=True)
def _fresh():
    timings.reset()
    yield
    timings.reset()


def _runner():
    try:
        return CliRunner(mix_stderr=False)  # click < 8.2 mixes them unless told not to
    except TypeError:
        return CliRunner()  # click 8.2+: always separate


def test_report_names_stages_sites_and_the_cache():
    timings.command_started()
    with timings.stage("notes"):
        pass
    with timings.stage("notes"):
        pass
    with timings.stage("scan"):
        pass
    timings.request("https://pypi.org/pypi/flask/json", 200, 300_000, 2_000_000, 0.5, 0.0)
    timings.request("https://pypi.org/pypi/flask/3.0.0/json", 200, 2_000, 9_000, 0.25, 0.1)
    timings.request("https://raw.githubusercontent.com/o/r/HEAD/CHANGES.md", 404, 100, 100, 1.5, 0.0)
    timings.request("https://github.com/x", "ConnectError", 0, 0, 0.1, 0.0)
    timings.cache_read(0.01, True)
    timings.cache_read(0.01, False)
    timings.cache_write(0.02)
    text = timings.report(total=3.0)
    text.encode("ascii")  # any console can print it
    lines = text.splitlines()
    assert lines[0].startswith("Timings: 3.0 s in all (pyupcheck ")
    assert "starting up (imports)" in lines[1]
    # stages in their fixed order, with how often each ran
    scan = next(i for i, ln in enumerate(lines) if "reading your code" in ln)
    notes = next(i for i, ln in enumerate(lines) if "release notes (fetch and parse)" in ln)
    assert scan < notes and "(2x)" in lines[notes] and "(1x)" in lines[scan]
    assert not any("deep:" in ln for ln in lines)  # a stage that never ran isn't listed
    net = next(ln for ln in lines if ln.startswith("  network:"))
    assert "4 requests, 0.3 MB transferred (2.0 MB unpacked), 2.4 s summed, 0.1 s waiting" in net
    sites = [ln.split()[0] for ln in lines if ln.startswith("    ") and "requests" in ln]
    assert sites == ["raw.githubusercontent.com", "pypi.org", "github.com"]  # slowest first
    raw = next(ln for ln in lines if "raw.githubusercontent.com" in ln)
    assert "1 failed or not found" in raw and "slowest 1.5 s" in raw
    assert "failed" not in next(ln for ln in lines if ln.lstrip().startswith("pypi.org"))
    assert "1 failed or not found" in next(ln for ln in lines if ln.lstrip().startswith("github.com"))
    assert lines[-1] == "  cache: 2 reads (1 found), 1 writes, 0.04 s summed"


def test_a_stage_says_how_long_it_ran_and_its_time_summed(monkeypatch):
    """Two dependencies in a stage at once: it ran 4 s, their times sum to 6 s."""
    from types import SimpleNamespace
    clock = [100.0]
    monkeypatch.setattr(timings, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    first, second = timings.stage("notes"), timings.stage("notes")
    first.__enter__()
    clock[0] = 101.0
    second.__enter__()
    clock[0] = 103.0
    first.__exit__(None, None, None)
    clock[0] = 104.0
    second.__exit__(None, None, None)
    clock[0] = 110.0
    with timings.stage("scan"):  # a stage still running is counted up to now
        clock[0] = 110.5
        text = timings.report(total=11.0)
    notes = next(ln for ln in text.splitlines() if "release notes" in ln)
    assert notes.endswith("4.00 s     6.00 s  (2x)")
    scan = next(ln for ln in text.splitlines() if "reading your code" in ln)
    assert scan.endswith("0.50 s     0.00 s  (0x)")


def test_a_run_served_from_the_cache_says_so():
    text = timings.report()
    assert "network: no requests (everything came from the cache)" in text
    assert "stages" not in text


def _mock_client(monkeypatch, handler):
    c = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True,
                     event_hooks={"request": [http._on_request]})
    monkeypatch.setattr(http, "_client", c)


def test_requests_are_recorded_by_site_with_bytes_and_failures(monkeypatch):
    def handler(request):
        if request.url.path == "/missing":
            return httpx.Response(404, content=b"nope")
        if request.url.path == "/down":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, content=b"x" * 5000)
    _mock_client(monkeypatch, handler)
    assert len(http._http_get("https://docs.example.com/a").content) == 5000
    assert http._http_get("https://docs.example.com/missing").status_code == 404
    with pytest.raises(httpx.ConnectError):
        http._http_get("https://other.example.com/down")
    with pytest.raises(http.TooLarge):
        http._http_get("https://docs.example.com/a", max_bytes=10)
    site = timings._sites["docs.example.com"]
    assert site[0] == 3 and site[2] >= 5004 and site[4] == 1  # the 404 failed; the cut-off 200 answered
    other = timings._sites["other.example.com"]
    assert other[0] == 1 and other[4] == 1 and other[1] == 0


def test_cache_reads_and_writes_are_counted():
    cache.cache_set("k", {"a": 1})
    assert cache.cache_get("k") == {"a": 1}
    assert cache.cache_get("missing") is None
    assert (timings._cache["reads"], timings._cache["hits"], timings._cache["writes"]) == (2, 1, 1)


def _fake_check(dep, locks, directory, cfg, token=None, deep=False, since=None):
    with timings.stage("notes"):
        pass
    return {"package": dep.name, "current_version": dep.pinned_version, "target_version": "9.0", "risks": [],
            "breaking_count": 0, "deprecated_count": 0, "safe_count": 2, "warnings": []}


def test_timings_go_to_stderr_and_leave_json_alone(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("flask==2.2.5\nrequests==2.31.0\n")
    monkeypatch.setattr(cli, "check_dependency", _fake_check)
    r = _runner().invoke(cli.main, ["check-all", "-d", str(tmp_path), "-f", "json", "--timings"])
    data = json.loads(r.stdout)  # nothing but the report on stdout
    assert {x["package"] for x in data["results"]} == {"flask", "requests"}
    assert r.stderr.startswith("Timings:") and "release notes (fetch and parse)" in r.stderr
    assert "(2x)" in r.stderr
    r = _runner().invoke(cli.main, ["check-all", "-d", str(tmp_path), "-f", "json"])
    assert "Timings:" not in r.stderr  # only when asked


def test_timings_print_even_when_the_package_isnt_found(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "run_check", lambda *a, **k: None)
    r = _runner().invoke(cli.main, ["check", "no-such-package", "-d", str(tmp_path), "--timings"])
    assert r.exit_code == 2 and "Timings:" in r.stderr
