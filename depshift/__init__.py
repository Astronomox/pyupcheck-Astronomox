"""depshift - Check if upgrading a Python dependency will break your code."""

import time as _time

STARTED = _time.perf_counter()  # for --timings: imports and setup count from here

__version__ = "0.30.0"
