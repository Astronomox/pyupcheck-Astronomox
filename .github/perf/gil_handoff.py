"""Temporary: how long a thread waits to run Python again after a blocking
call while another thread runs pure Python. On Windows, with the default
timer and with a 1 ms one (timeBeginPeriod)."""
import ctypes
import sys
import threading
import time


def resolution():
    if sys.platform != "win32":
        return None
    lo, hi, now = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_ulong()
    ctypes.WinDLL("ntdll").NtQueryTimerResolution(ctypes.byref(lo), ctypes.byref(hi), ctypes.byref(now))
    return f"coarsest {lo.value / 1e4:.2f} ms, finest {hi.value / 1e4:.2f} ms, now {now.value / 1e4:.2f} ms"


def handoff(n=300):
    stop = []

    def spin():
        x = 0
        while not stop:
            x += 1

    t = threading.Thread(target=spin)
    t.start()
    waits = []
    for _ in range(n):
        t0 = time.perf_counter()
        time.sleep(0)  # lets go of the interpreter; back when it is handed over
        waits.append(time.perf_counter() - t0)
    stop.append(1)
    t.join()
    waits.sort()
    return f"median {waits[n // 2] * 1e3:.1f} ms, p90 {waits[n * 9 // 10] * 1e3:.1f} ms"


print("TIMER", resolution(), flush=True)
print("HANDOFF with a busy thread:", handoff(), flush=True)
if sys.platform == "win32":
    ctypes.WinDLL("winmm").timeBeginPeriod(1)
    print("TIMER after timeBeginPeriod(1):", resolution(), flush=True)
    print("HANDOFF with a busy thread, 1 ms timer:", handoff(), flush=True)
