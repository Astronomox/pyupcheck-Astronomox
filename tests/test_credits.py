"""The author is named in full, the same way, everywhere a name is given."""

import json
import re
from pathlib import Path

from depshift.welcome import AUTHOR

ROOT = Path(__file__).resolve().parent.parent


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_the_author_is_named_in_full_everywhere():
    for licence in ("LICENSE", "editors/vscode/LICENSE"):
        assert re.search(rf"^Copyright \(c\) \d{{4}}(-\d{{4}})? {re.escape(AUTHOR)}$", _read(licence), re.M), licence
    assert re.search(rf"^author: {re.escape(AUTHOR)}$", _read("action.yml"), re.M)
    assert f'authors = [{{name = "{AUTHOR}"}}]' in _read("pyproject.toml")
    assert json.loads(_read("editors/vscode/package.json"))["author"]["name"] == AUTHOR


def test_the_shared_index_credits_the_author():
    from depshift import shared_index
    assert shared_index.CREDIT == AUTHOR and AUTHOR in shared_index.NOTICE
    for name in ("README.md", "shared-index/README.md"):
        assert f"[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) by {AUTHOR}" in _read(name), name
