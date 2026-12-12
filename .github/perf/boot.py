"""Temporary: run pyupcheck from CODE with the cache lock and the interpreter
lock instrumented. usage: boot.py CODE [pyupcheck args...]"""
import atexit
import os
import sys
import threading
import time

code = sys.argv[1]
sys.path.insert(0, code)
import depshift.cache as c  # noqa: E402

if os.environ.get("PROBE"):
    class Probe:
        def __init__(self):
            self.lock = threading.Lock()
            self.wait = self.hold = 0.0
            self.n = self.long = 0
            self.t = 0.0

        def acquire(self, blocking=True, timeout=-1):
            t = time.perf_counter()
            ok = self.lock.acquire(blocking, timeout)
            if ok:
                self.t = time.perf_counter()
                self.wait += self.t - t
                self.n += 1
            return ok

        def release(self):
            held = time.perf_counter() - self.t
            self.hold += held
            self.long += held > 0.004
            self.lock.release()

        __enter__ = acquire

        def __exit__(self, *exc):
            self.release()

    probe = c._lock = Probe()
    if hasattr(c, "_returned"):  # its wait-condition must use the same lock
        c._returned = threading.Condition(probe.lock)
    late = []

    def ticker():
        while True:
            t = time.perf_counter()
            time.sleep(0.001)
            late.append(time.perf_counter() - t - 0.001)

    threading.Thread(target=ticker, daemon=True).start()

    def report():
        late.sort()
        n = len(late) or 1
        print(f"PROBE cache lock: {probe.n} holds, held {probe.hold:.2f} s ({probe.long} over 4 ms), "
              f"waited {probe.wait:.2f} s | 1 ms sleeps woke late by median {late[n // 2] * 1e3:.1f} ms, "
              f"p90 {late[n * 9 // 10] * 1e3:.1f} ms, max {late[-1] * 1e3:.0f} ms", file=sys.stderr)

    atexit.register(report)

if os.environ.get("HIRES") and sys.platform == "win32":
    import ctypes
    ctypes.WinDLL("winmm").timeBeginPeriod(1)  # waits wake within 1 ms, not 15.6

sys.argv = ["pyupcheck", *sys.argv[2:]]
from depshift.cli import main  # noqa: E402

main()
