"""The GitHub Action example in the README and on the website installs the
version it names, so it must name a release that exists and isn't stale: the
current one, or the one before it while a release is prepared (a release's tag
is created only once it is on PyPI)."""

import re
from pathlib import Path

from packaging.version import Version

from depshift import __version__

ROOT = Path(__file__).resolve().parent.parent
PIN = re.compile(r"Astronomox/pyupcheck-Astronomox@v(\d+\.\d+\.\d+)")


def test_the_action_example_names_a_current_release():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    released = {Version(v) for v in re.findall(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.M)}
    current = Version(__version__)
    assert current in released, "CHANGELOG.md has no entry for the current version"
    previous = max(v for v in released if v < current)
    for name in ("README.md", "index.html"):
        pins = PIN.findall((ROOT / name).read_text(encoding="utf-8"))
        assert pins, f"{name} has no action example"
        for pin in pins:
            assert Version(pin) in (current, previous), f"{name} pins v{pin}: use v{previous} or v{current}"


def test_the_readmes_links_work_on_pypi_too():
    # PyPI shows the README without the repository around it: a relative path
    # leads nowhere there, so its screenshots didn't show
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.findall(r'(?:src="|href="|\]\()((?!https?:|#|mailto:)[^")\s]+)', readme) == []


def test_the_actions_description_fits_the_marketplace():
    # GitHub won't publish an Action to its Marketplace with a description of
    # 125 characters or more
    action = (ROOT / "action.yml").read_text(encoding="utf-8")
    folded = re.search(r"^description: >-\n((?:  .*\n)+)", action, re.M).group(1)
    assert len(" ".join(line.strip() for line in folded.splitlines())) < 125
