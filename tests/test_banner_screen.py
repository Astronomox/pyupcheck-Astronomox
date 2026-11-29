"""The full-screen banner as a terminal shows it: run in a pseudo-terminal,
its output replayed through a terminal emulator (pyte), frame after frame
and across resizes. Each frame must fully replace the last: in 0.22.1-0.23.0
trimming trailing spaces left earlier frames' text on screen (doubled
taglines, "Recent releasesupgrade will break...")."""

import os
import sys
import time

import pytest

pyte = pytest.importorskip("pyte")
pytestmark = pytest.mark.skipif(not hasattr(os, "openpty") or sys.platform == "win32",
                                reason="needs a Unix pseudo-terminal")

DATA = ('{"latest": "9.9.0", "releases": [' +
        ", ".join(f'{{"version": "9.{i}.0", "date": "2026-11-2{i}"}}' for i in range(9, 3, -1)) + "]}")
# the banner, with PyPI's answer arriving after a moment (as it does: the
# layout gains the release list mid-animation) and nothing fetched for real
CHILD = f"""
import json, os, sys, time
from depshift import welcome, output
# what the banner sees: written for the test's failure message
try:
    tty = os.get_terminal_size(1)
except OSError as e:
    tty = repr(e)
with open(os.environ["BANNER_REPORT"], "w") as f:
    sizes = {{}}
    for fd_ in (0, 1, 2):
        try:
            sizes[fd_] = tuple(os.get_terminal_size(fd_))
        except OSError as e:
            sizes[fd_] = type(e).__name__
    f.write(f"isatty={{sys.stdout.isatty()}} tty={{tty}} fds={{sizes}} rich={{output.console.size}} "
            f"rich_fixed={{(output.console._width, output.console._height)}} "
            f"env={{ {{k: v for k, v in os.environ.items() if k in ('COLUMNS', 'LINES', 'TERM', 'CI', 'GITHUB_ACTIONS')}} }} "
            f"live={{welcome._can_go_live(output.console)}}")
def fetch():
    time.sleep(0.6)
    return json.loads('{DATA}')
welcome._fetch_pypi_data = fetch
welcome.show_banner(output.console)
"""


REPORT: dict = {}


def run_banner(sizes):
    """Run the banner, resizing through ``sizes`` [(rows, cols, seconds)];
    return the screen's lines at the end."""
    import fcntl
    import pty
    import select
    import signal
    import struct
    import tempfile
    import termios
    rows, cols, _ = sizes[0]
    report = tempfile.NamedTemporaryFile("r", suffix=".txt", delete=False)
    os.environ["BANNER_REPORT"] = report.name
    pid, fd = pty.fork()
    if pid == 0:  # the child: the banner, nothing else
        # the banner's whole environment, given explicitly: GitHub's runners
        # export COLUMNS=80 LINES=24, which rich prefers over the terminal's
        # size, so the size must come from the terminal, as in real use
        env = {k: v for k, v in os.environ.items()
               if k not in ("CI", "PYUPCHECK_NO_ANIMATION", "NO_COLOR", "COLUMNS", "LINES")}
        env["TERM"] = "xterm-256color"
        # the window size is set before the banner starts: no race with the parent
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.execve(sys.executable, [sys.executable, "-c", CHILD], env)
    screen = pyte.Screen(cols, rows)
    stream = pyte.ByteStream(screen)
    try:
        for i, (rows, cols, seconds) in enumerate(sizes):
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            if i:
                screen.resize(rows, cols)
                os.kill(pid, signal.SIGWINCH)
            end = time.time() + seconds
            while time.time() < end:
                ready, _, _ = select.select([fd], [], [], 0.05)
                if ready:
                    try:
                        stream.feed(os.read(fd, 65536))
                    except OSError:
                        break
        time.sleep(0.05)
        REPORT["child"] = open(report.name).read()
        return [line.rstrip() for line in screen.display]
    finally:
        try:
            os.write(fd, b"q")
            time.sleep(0.3)
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        os.waitpid(pid, 0)
        os.close(fd)


def assert_one_clean_frame(lines):
    text = "\n".join(lines) + "\n\nbanner saw: " + REPORT.get("child", "?")
    assert text.count("Know if a dependency upgrade") == 1, text
    assert [ln.strip() for ln in lines if "Recent releases" in ln] == ["Recent releases"], text
    assert "press any key to exit" in text
    for line in lines:  # every release row ends with its date or its tags, nothing after
        if "●" in line:
            assert line.rstrip().endswith(("installed", "latest", "2026-11-24", "2026-11-25", "2026-11-26",
                                           "2026-11-27", "2026-11-28", "2026-11-29")), line


@pytest.mark.parametrize("rows, cols", [(45, 150), (40, 110), (30, 80)])
def test_each_frame_replaces_the_last(rows, cols):
    assert_one_clean_frame(run_banner([(rows, cols, 2.0)]))


def test_resizing_leaves_nothing_behind():
    lines = run_banner([(45, 150, 1.5), (28, 90, 1.0), (45, 150, 1.5)])
    assert_one_clean_frame(lines)
    # one logo, not two: five block rows and one shadow row, each drawn once
    assert len([ln for ln in lines if "██" in ln]) == 5
    assert len([ln for ln in lines if "╚═╝" in ln and "██" not in ln]) == 1
