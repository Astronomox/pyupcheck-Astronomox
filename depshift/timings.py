"""Where a run's time goes, for ``--timings``: starting up, each stage of the
checks (how long it ran, and its time summed over the dependencies checked
in parallel), the network by site, and the local cache.

Recording is always on and costs next to nothing (a few counters per
request, stage and cache read); ``--timings`` only prints it. The report
goes to stderr, so a JSON report on stdout stays as it is.
"""

from __future__ import annotations

import platform
import sys
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from urllib.parse import urlsplit

import depshift

_lock = threading.Lock()
# name -> [seconds summed, times, running now, running since, seconds running]
_stages: dict[str, list[float]] = defaultdict(lambda: [0.0, 0, 0, 0.0, 0.0])
# per site: requests, bytes sent, bytes unpacked, seconds, failed, slowest, waited
_sites: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0.0, 0, 0.0, 0.0])
_cache = {"reads": 0, "hits": 0, "writes": 0, "seconds": 0.0}
_command_started: list[float] = []

# what each stage is, as the report names it, in the order it lists them
STAGES = {
    "scan": "reading your code",
    "versions": "finding versions",
    "notes": "release notes (fetch and parse)",
    "deep": "deep: reading both APIs and comparing",
    "match": "matching your code to the changes",
}


def command_started() -> None:
    """Mark where the command itself begins (after imports and setup)."""
    if not _command_started:
        _command_started.append(time.perf_counter())


@contextmanager
def stage(name: str):
    """Time a stage of one dependency's check. Summed over the dependencies
    checked in parallel, a stage's time counts their waits for each other
    too, so how long any of them was in it is kept as well."""
    t = time.perf_counter()
    with _lock:
        s = _stages[name]
        if not s[2]:
            s[3] = t  # the first in: the stage runs from now
        s[2] += 1
    try:
        yield
    finally:
        end = time.perf_counter()
        with _lock:
            s = _stages[name]
            s[0] += end - t
            s[1] += 1
            s[2] -= 1
            if not s[2]:
                s[4] += end - s[3]


def request(url: str, status: int | str, wire: int, body: int, seconds: float, waited: float) -> None:
    """One HTTP request: bytes as sent (compressed) and unpacked, its time,
    and how long it waited for a free connection to its site first."""
    with _lock:
        site = _sites[urlsplit(url).netloc]
        site[0] += 1
        site[1] += wire
        site[2] += body
        site[3] += seconds
        site[4] += not (isinstance(status, int) and status < 400)
        site[5] = max(site[5], seconds)
        site[6] += waited


def cache_read(seconds: float, hit: bool) -> None:
    with _lock:
        _cache["reads"] += 1
        _cache["hits"] += hit
        _cache["seconds"] += seconds


def cache_write(seconds: float) -> None:
    with _lock:
        _cache["writes"] += 1
        _cache["seconds"] += seconds


def _mb(n: float) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 50_000 else f"{n / 1e3:.0f} KB"


def report(total: float | None = None) -> str:
    """The timings as plain text (ASCII, for any console)."""
    now = time.perf_counter()
    begun = _command_started[0] if _command_started else now
    startup = begun - depshift.STARTED
    total = (now - depshift.STARTED) if total is None else total
    with _lock:
        stages = {k: (v[0], v[1], v[4] + (now - v[3] if v[2] else 0.0)) for k, v in _stages.items()}
        sites = {k: tuple(v) for k, v in _sites.items()}
        cache = dict(_cache)
    lines = [f"Timings: {total:.1f} s in all (pyupcheck {depshift.__version__}, Python "
             f"{platform.python_version()}, {platform.system() or sys.platform})",
             f"  starting up (imports)          {startup:6.2f} s"]
    if stages:
        lines.append("  stages: how long each ran, and its time summed over the dependencies")
        lines.append("  checked in parallel (which counts their waits for each other too):")
        lines.append(f"    {'':<38} {'ran for':>8}  {'summed':>9}")
        for key, label in STAGES.items():
            if key in stages:
                seconds, count, ran = stages[key]
                lines.append(f"    {label:<38} {ran:6.2f} s  {seconds:7.2f} s  ({int(count)}x)")
    if sites:
        n = sum(v[0] for v in sites.values())
        waited = sum(v[6] for v in sites.values())
        lines.append(f"  network: {n} requests, {_mb(sum(v[1] for v in sites.values()))} transferred "
                     f"({_mb(sum(v[2] for v in sites.values()))} unpacked), "
                     f"{sum(v[3] for v in sites.values()):.1f} s summed"
                     + (f", {waited:.1f} s waiting for a connection" if waited >= 0.05 else ""))
        for host, (count, w, _body, secs, failed, slowest, _wait) in sorted(sites.items(), key=lambda kv: -kv[1][3]):
            extra = f", {failed} failed or not found" if failed else ""
            lines.append(f"    {host:<34} {count:4} requests  {_mb(w):>8}  {secs:6.1f} s  "
                         f"(slowest {slowest:.1f} s{extra})")
    else:
        lines.append("  network: no requests (everything came from the cache)")
    lines.append(f"  cache: {cache['reads']} reads ({cache['hits']} found), {cache['writes']} writes, "
                 f"{cache['seconds']:.2f} s summed")
    return "\n".join(lines)


def reset() -> None:
    """Forget what was recorded (tests)."""
    with _lock:
        _stages.clear()
        _sites.clear()
        _cache.update(reads=0, hits=0, writes=0, seconds=0.0)
        _command_started.clear()
