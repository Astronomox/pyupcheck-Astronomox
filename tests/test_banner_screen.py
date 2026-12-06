"""Live output as a terminal shows it: each command runs in a pseudo-terminal
and its output is replayed through a terminal emulator (pyte), frame after
frame and across resizes. Each frame must fully replace the last: in
0.22.1-0.23.0 trimming trailing spaces left earlier frames' text on screen
(doubled taglines, "Recent releasesupgrade will break...").

The tests wait for what they need to see (a number of redraws after the
screen reached a state), never for a fixed time, so a slow machine only
makes them slower; each wait gives up after a generous timeout and fails
with the screen it got."""

import os
import sys
import time

import pytest

pyte = pytest.importorskip("pyte")
pytestmark = pytest.mark.skipif(not hasattr(os, "openpty") or sys.platform == "win32",
                                reason="needs a Unix pseudo-terminal")

TIMEOUT = 30.0  # seconds for any one wait; normally well under one
HOME = b"\x1b[H"  # rich's full-screen display starts every frame with this

DATA = ('{"latest": "9.9.0", "releases": [' +
        ", ".join(f'{{"version": "9.{i}.0", "date": "2026-11-2{i}"}}' for i in range(9, 3, -1)) + "]}")
# the banner, with PyPI's answer arriving after a moment (as it does: the
# layout gains the release list mid-animation) and nothing fetched for real
BANNER = f"""
import json, os, sys, time
from depshift import welcome, output
# what the banner sees, for the failure message
with open(os.environ["SCREEN_REPORT"], "w") as f:
    f.write(f"rich={{output.console.size}} env={{ {{k: v for k, v in os.environ.items() if k in ('COLUMNS', 'LINES', 'TERM')}} }} "
            f"live={{welcome._can_go_live(output.console)}}")
def fetch():
    time.sleep(0.6)
    return json.loads('{DATA}')
welcome._fetch_pypi_data = fetch
welcome.show_banner(output.console)
"""

# check-all with its live progress bar, on a project whose checks are faked
# (and slowed down a little, so the bar is drawn and redrawn)
CHECK_ALL = """
import os, tempfile, time
from depshift import cli
project = tempfile.mkdtemp()
with open(os.path.join(project, "requirements.txt"), "w") as f:
    f.write("".join(f"pkg{i}==1.0\\n" for i in range(12)))
def fake(dep, locks, directory, cfg, token=None, deep=False, since=None):
    time.sleep(0.15)
    return {"package": dep.name, "current_version": "1.0", "target_version": "2.0", "risks": [],
            "breaking_count": 0, "deprecated_count": 0, "safe_count": 3, "warnings": []}
cli.check_dependency = fake
with open(os.environ["SCREEN_REPORT"], "w") as f:
    f.write("ok")
cli.main(["check-all", "-d", project, "-j", "2"], standalone_mode=False)
"""


class Terminal:
    """A program running in a pseudo-terminal, its output fed to an emulator."""

    def __init__(self, code: str, rows: int, cols: int):
        import fcntl
        import pty
        import struct
        import tempfile
        import termios

        self.report = tempfile.NamedTemporaryFile("r", suffix=".txt", delete=False).name
        self.raw = b""
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # the child: only the program
            # the whole environment, given explicitly. Clearing COLUMNS/LINES in
            # os.environ isn't enough: GNU readline (pytest imports it) sets them
            # with C setenv(), which os.environ never sees, so an exec without an
            # explicit environment passes LINES=24 COLUMNS=80 on, and rich then
            # prefers them over the terminal's real size
            env = {k: v for k, v in os.environ.items()
                   if k not in ("CI", "PYUPCHECK_NO_ANIMATION", "NO_COLOR", "COLUMNS", "LINES")}
            env.update(TERM="xterm-256color", SCREEN_REPORT=self.report)
            # the window size is set before the program starts: no race with the parent
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.execve(sys.executable, [sys.executable, "-c", code], env)
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.alive = True

    def lines(self) -> list[str]:
        return [line.rstrip() for line in self.screen.display]

    def dump(self) -> str:
        try:
            with open(self.report) as f:
                seen = f.read()
        except OSError:
            seen = "?"
        return "\n".join(self.lines()) + f"\n\nprogram saw: {seen}"

    def pump(self, timeout: float = 0.05) -> bool:
        """Read what the program has written; False once it has exited."""
        import select
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return True
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        if not data:
            self.alive = False
            return False
        self.raw += data
        self.stream.feed(data)
        return True

    def wait(self, condition, then_frames: int = 0, what: str = "") -> None:
        """Read until ``condition(lines)`` holds, then until ``then_frames``
        more frames have been drawn; fail with the screen after TIMEOUT."""
        end = time.monotonic() + TIMEOUT
        while not condition(self.lines()):
            if not self.pump() or time.monotonic() > end:
                pytest.fail(f"never saw {what}:\n{self.dump()}")
        target = self.raw.count(HOME) + then_frames
        while self.raw.count(HOME) < target:
            if not self.pump() or time.monotonic() > end:
                pytest.fail(f"no more frames after {what}:\n{self.dump()}")

    def wait_for_exit(self) -> None:
        end = time.monotonic() + TIMEOUT
        while self.pump():
            if time.monotonic() > end:
                pytest.fail(f"still running:\n{self.dump()}")

    def resize(self, rows: int, cols: int) -> None:
        import fcntl
        import signal
        import struct
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen.resize(rows, cols)
        os.kill(self.pid, signal.SIGWINCH)

    def close(self) -> None:
        import signal
        try:
            os.write(self.fd, b"q")
            time.sleep(0.1)
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass
        os.close(self.fd)


def releases_drawn(lines):
    return any("Recent releases" in ln for ln in lines) and any("press any key" in ln for ln in lines)


def assert_one_clean_frame(term):
    lines, text = term.lines(), term.dump()
    assert text.count("Know if a dependency upgrade") == 1, text
    assert [ln.strip() for ln in lines if "Recent releases" in ln] == ["Recent releases"], text
    for line in lines:  # every release row ends with its date or its tags, nothing after
        if "●" in line:
            assert line.rstrip().endswith(("installed", "latest", "2026-11-24", "2026-11-25", "2026-11-26",
                                           "2026-11-27", "2026-11-28", "2026-11-29")), text


@pytest.mark.parametrize("rows, cols", [(45, 150), (40, 110), (30, 80)])
def test_each_frame_replaces_the_last(rows, cols):
    term = Terminal(BANNER, rows, cols)
    try:
        # the release list arrives mid-animation and moves the layout: wait for
        # it, then for more redraws, which must leave nothing of earlier frames
        term.wait(releases_drawn, then_frames=8, what="the release list")
        assert_one_clean_frame(term)
    finally:
        term.close()


def test_resizing_leaves_nothing_behind():
    term = Terminal(BANNER, 45, 150)
    try:
        term.wait(releases_drawn, then_frames=4, what="the release list")
        term.resize(28, 90)
        term.wait(lambda lines: any("press any key" in ln for ln in lines), then_frames=6, what="the 90x28 frame")
        term.resize(45, 150)
        term.wait(releases_drawn, then_frames=6, what="the release list after growing back")
        assert_one_clean_frame(term)
        lines = term.lines()
        # one logo, not two: five block rows and one shadow row, each drawn once
        assert len([ln for ln in lines if "██" in ln]) == 5, term.dump()
        assert len([ln for ln in lines if "╚═╝" in ln and "██" not in ln]) == 1, term.dump()
    finally:
        term.close()


def test_check_all_progress_leaves_nothing_behind():
    """The progress bar redraws in place too, then disappears: the finished
    screen holds the results and nothing of the bar."""
    term = Terminal(CHECK_ALL, 40, 100)
    try:
        term.wait_for_exit()
        text = term.dump()
        assert "Checking dependencies" not in text and "━" not in text, text
        assert sum(1 for ln in term.lines() if ln.strip().startswith("pkg")) == 12, text
        assert "12 safe" in text, text
    finally:
        term.close()
