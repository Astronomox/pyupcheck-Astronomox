# CLAUDE.md

Memory for Claude Code sessions on pyupcheck. Read all of it before starting.
When something here turns out wrong, or you learn something the next session
needs, update this file in the same pull request. This repository is public:
nothing personal goes in here.

## The project

- **pyupcheck** shows which lines of a project's code a dependency upgrade
  breaks, and rewrites the ones it safely can. It is published on PyPI as
  `pyupcheck`. The package is `depshift` (its internal name), and the entry
  point is `depshift.cli:main`, a click group. It supports Python 3.10 to 3.14.
- **Where it lives:**
  - Repository: `Astronomox/pyupcheck-Astronomox` (public, MIT).
  - Website: https://pyupcheck.vercel.app/. Vercel serves `index.html` from
    `main`. `pages.yml` runs only by hand, because GitHub Pages is off.
  - GitHub Action: `action.yml` at the root, listed on the Marketplace as
    "pyupcheck review" (https://github.com/marketplace/actions/pyupcheck-review,
    category Code quality).
  - VS Code extension: `editors/vscode`. CI builds it as a `.vsix` artifact; it
    is not on the VS Code Marketplace.
- **Maintainer:** Oriola Abdullahi Adeola. Use the full name wherever a person
  is named: author fields, docs, the banner and credits. "Astronomox" is only an
  identifier (GitHub owner, repository, publisher). `tests/test_credits.py`
  checks this.
- **Licences:** the code is MIT. The shared index's selection and arrangement
  are CC BY 4.0, while the release notes in it keep their own licences.
- **Code layout:** see "How the code is laid out" in `CONTRIBUTING.md`.
  - `cli.py` holds the commands and decides nothing a test would want to
    check. `project.py` and the analysis modules decide, and never print.
  - `output.py` renders, `changelog.py` fetches release notes, and
    `release_notes.py` parses them, with no network or cache.
  - `apisurface.py` and `precise.py` are deep mode.
  - `rewrite.py` makes migrate's edits, `shared_index.py` handles the index,
    and `http.py` is the only way out to the network.

## Setup and checks

In a fresh container:

```bash
python -m venv .venv && .venv/bin/pip install -e ".[ai,ui]" pytest pytest-cov pyte pyflakes ruff==0.17.6 mypy==2.4.1
```

Without the `ai` and `ui` extras and `pyte`, some tests are skipped instead of
run. All of these must pass, and CI runs the same:

```bash
.venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=depshift --cov-report= --cov-fail-under=89
.venv/bin/ruff check depshift tests examples scripts
.venv/bin/mypy depshift
.venv/bin/python -m pyflakes depshift/
```

The suite has 1,214 tests, takes 35 to 50 s and covers about 92% of lines and
branches. `make bench` runs the accuracy benchmark, which needs the network.

## Rules for code and tests

- **Tests never touch the network, the real cache, or this machine's installed
  packages.** `tests/conftest.py` blocks HTTP and points the cache at a
  temporary directory. Fake PyPI, release notes and API diffs with `monkeypatch`,
  and never call `monkeypatch.undo()`.
- **Untrusted text:** anything printed that pyupcheck doesn't control goes
  through `output.esc` or `safe.plain`. Markdown goes through `safe.md_code` or
  `safe.md_text`.
- **Layout:** every table must fit 40 to 160 columns. Add new commands to
  `tests/test_layout.py`.
- **Release-note parsing:** when a package's notes are misread, add a trimmed
  real excerpt to `tests/fixtures/release_notes/` with a test.
- **Unchecked results:** a result marked `"unchecked": True` is never reported
  as safe, and `should_fail` ignores it.
  - `checked_nothing(results)` in `project.py` is true when every result is
    unchecked and nothing was found. `check`, `check-all` (since 0.30.0) and
    `review` (since 0.31.0) then exit 2 through `cli._fail_if_nothing_checked`,
    after writing their reports, whatever `--fail-on` says.
  - A check that raises becomes an unchecked result (`cli._crashed`), never a
    traceback.
- **Exit codes:**
  - 0: no problem found.
  - 1: the `--fail-on` condition was met, or `migrate` left changes to make by
    hand.
  - 2: an error, or nothing could be checked.
- **Caches:** the cache is one SQLite database with a connection pool.
  - Parsed release notes (texts of 1,000 characters or more) are kept as
    `parsed:<sha256>`, keyed by `_parser_id`, a hash of `release_notes.py`.
  - A project's GitHub-release changes are kept as `releases:<sha256>`, keyed by
    `_releases_reader_id` (hashes of `release_notes.py` and `changelog.py`),
    the package, and each release's tag, name and text.
  - Editing either module retires its entries by itself.
  - The shared index never carries the kinds `pypi-feed`, `parsed` or
    `releases` (`tests/test_shared_index.py`).
- **Concurrency:** `--jobs` defaults to 16 for check-all, review, outdated, fix,
  watch and ui. Each host gets at most 8 requests at a time, with one retry
  after a 429.
- **Environment variables:**
  - `PYUPCHECK_INDEX`: `off`, or the https address of another index.
  - `PYUPCHECK_CACHE_DIR`: where the cache lives.
  - `PYUPCHECK_NO_GH_AUTH=1`: don't borrow the gh CLI's token.
  - `PYUPCHECK_NO_ANIMATION=1`: print the banner once.
  - `_PYUPCHECK_COMPLETE`: click's shell completion (`cli.py` prints the scripts).
- **Action description:** `description` in `action.yml` must stay under 125
  characters, or the Marketplace refuses the Action (`tests/test_docs_pins.py`).
- **Downloaded packages and data are untrusted:** never import or run them.
  Scripts that read them run with `python -I`, outside the download's
  directory. Install only wheels (`--only-binary=:all:`).

## Writing rules (docs, changelog, commits, pull requests)

- Never invent or overstate. Every number in the README, changelog or website
  is measured, and says where it was measured. Times come from a cloud machine;
  a home connection is slower. Re-measure before changing a number.
- Never put model IDs in commits, pull requests, code or docs. End commits and
  pull requests with the attribution lines the session supplies.
- Never put the maintainer's email, local paths, private project names or other
  personal details in public files, or in requests to outside services.
- **README links:** they must be absolute. PyPI shows the README without the
  repository, so relative links break there
  (`test_the_readmes_links_work_on_pypi_too`).
- **Pull request descriptions** follow `.github/PULL_REQUEST_TEMPLATE.md`:
  - What this changes.
  - Type of change.
  - Testing: `pytest tests/ -v`, then its output.
  - The checklist.
- **Changelog:** a change users notice gets an entry in `CHANGELOG.md`: a bold
  first sentence, then what changed and why.

## Git and GitHub

- Work on the branch the session is given, never on `main`. Never force-push
  or rewrite pushed history; a pre-push hook refuses it.
- **Merging:** squash-merge through the REST API once CI is green:
  `gh api -X PUT repos/Astronomox/pyupcheck-Astronomox/pulls/N/merge -f merge_method=squash -f sha=<head sha> -f commit_title="<title> (#N)" -F commit_message=@<file>`.
- **After a squash merge**, keep the branch usable without force-pushing:
  1. Check that `git rev-parse 'HEAD^{tree}'` equals
     `git rev-parse 'origin/main^{tree}'`.
  2. Run `git merge -s ours origin/main` with a "Merge main (…, squashed) into
     the branch" message.
  3. Push.
- **CI on a pull request:** about 10 checks.
  - Always: lint, test on 3.10 to 3.14, test-minimal, security (bandit and
    pip-audit), vscode-extension, and Vercel's preview comment.
  - Pull requests that change dependency files also run `pyupcheck` and
    `review`, for 12.
  - Poll `repos/Astronomox/pyupcheck-Astronomox/commits/<sha>/check-runs?filter=latest`
    until every check completes; don't wait for a fixed count.
  - `security` sometimes fails on a pip-audit read timeout from pypi.org. That
    isn't a finding: rerun the job with
    `gh api -X POST repos/Astronomox/pyupcheck-Astronomox/actions/jobs/<id>/rerun`.
- **Scheduled workflows** (UTC):
  - `index.yml` builds the shared index at 01:37, 07:37, 13:37 and 19:37, for
    the packages in `shared-index/packages.txt`, as assets of the `index`
    pre-release.
  - `benchmark.yml` runs weekly, Mondays at 04:17.
  - `coverage.yml` runs monthly, over the top 1,000 PyPI packages.
  - `pyupcheck.yml` runs weekly, and when dependency files change.
  - `pr-review.yml` runs the Action on pull requests that change dependencies.
- **Dependabot:** its pull requests are merged like any other, once green; a
  closed one's commit can be cherry-picked. `.github/dependabot.yml` names no
  labels, because the label it used to name didn't exist.

## Releasing

1. **Bump the version:** `python bump.py X.Y.Z` changes `pyproject.toml` and
   `depshift/__init__.py`, and turns `## [Unreleased]` into the dated section.
   Without it, edit both files and write `## [X.Y.Z] - YYYY-MM-DD` in
   `CHANGELOG.md`.
2. **Update the README:** add a row to the Progress table, and update the test
   count ("There are N tests").
3. **Action pins:** `Astronomox/pyupcheck-Astronomox@vX.Y.Z` in `README.md` and
   `index.html` must name the current or the previous release
   (`tests/test_docs_pins.py`). Keep the previous one until the new tag exists,
   then move the pins up in a follow-up pull request.
4. **Merge:** open the pull request, wait for green CI, then squash-merge.
5. **Dispatch the release:**
   `gh api -X POST repos/Astronomox/pyupcheck-Astronomox/actions/workflows/release.yml/dispatches -f ref=main`.
   Cloud sessions can't push tags; the workflow creates the tag along with the
   GitHub Release, whose notes are that version's changelog section.
6. **Wait for approval:** `build` runs, then `publish` waits until the
   maintainer approves the `pypi` environment. Never approve it for them. Ask
   in one plain sentence: "Do you approve publishing pyupcheck X.Y.Z to PyPI?"
7. **Verify once it's approved:**
   - every job of the run succeeded;
   - `releases/tags/vX.Y.Z` has the wheel and the sdist;
   - https://pypi.org/pypi/pyupcheck/json shows the version;
   - in a fresh venv in a temporary directory,
     `pip install --only-binary=:all: pyupcheck==X.Y.Z` installs and
     `pyupcheck --version` reports it;
   - the website shows the new pins.
8. **Marketplace:** no API can publish an Action to the Marketplace. After each
   release, the maintainer edits the GitHub release in the browser:
   - tick "Publish this release to the GitHub Marketplace";
   - set the Primary category to Code quality;
   - set the Release label to Latest;
   - click Update release.

   Give them a prompt to paste into Claude in Chrome.

Use a minor version for new behaviour (including new exit codes), and a patch
for fixes and docs.

## What a cloud session can't do (seen in December 2026)

- GitHub GraphQL and gh porcelain (`gh pr`, `gh release`, `gh repo view`) are
  refused. Use `gh api` REST.
- The proxy refuses:
  - repository settings (description, topics, social preview);
  - creating, editing or deleting releases;
  - pushing tags;
  - the Pages API;
  - github.com/marketplace pages;
  - every repository but this one.

  The maintainer does those in the browser.
- A cloud session can't reach the maintainer's computer or browser unless they
  share a Remote Control folder. Never act on their machine without their
  explicit permission. Claude in Chrome on their laptop can't be reached from a
  cloud session, so write them a prompt to paste instead.
- **Offline testing:** pypi.org bypasses the HTTPS proxy (`NO_PROXY`), so
  setting `HTTPS_PROXY` doesn't simulate being offline. Instead, run the CLI
  through a script that replaces `httpx.HTTPTransport.handle_request` with one
  raising `httpx.ConnectError`. Set `PYUPCHECK_INDEX=off`,
  `PYUPCHECK_NO_GH_AUTH=1`, and `PYUPCHECK_CACHE_DIR` to an empty directory.
- The scratchpad and `~/.claude` disappear with the container. Commit what is
  worth keeping.

## Working with the maintainer

- **Standing permission:** open pull requests, merge on green CI, bump versions
  and dispatch the release and index workflows. The maintainer approves the
  PyPI deployment themselves.
- **Be brief and quick:** lead with the result, don't narrate or recap, and
  don't spend tool calls or tokens without need, because they watch their
  weekly limit.
- **Finish what you start:** fix everything found, with no omissions, and
  don't go in circles.
- **Feedback means feedback:** when they ask for feedback (on another project,
  for example), don't edit files.
- **Asking for approval:** end with the question in its own paragraph, naming
  the action in plain words.
- **Be plain about problems:** say when tests failed or a step wasn't checked.

## State on 2026-12-23

- **Release:** 0.31.1 is the latest on PyPI, on GitHub and on the Marketplace.
  - 0.31.0: `review` and the Action exit 2 when no changed dependency could be
    checked, and a crashed check is reported instead of ending the run.
  - 0.31.1: the Action's description was shortened for the Marketplace.
- **GitHub page:** the About description, topics, social preview (`social.png`,
  2400×1260) and Marketplace listing are all set.
- **Launch:** the maintainer posts, and the drafts are theirs. Show HN on
  Tuesday 5 January 2027, r/Python on 6 January, X and LinkedIn on 7 January.
  The baseline before launch was 3 stars and 411 PyPI downloads in a week.
- **Known gaps:**
  - The VS Code extension runs `check-all --fail-on never` and reads its output
    whatever the exit code, so it shows a clean result when nothing could be
    checked. It is also not on the VS Code Marketplace.
  - `explain` hasn't been tried against the live Claude API.
  - The README's Roadmap lists the rest.
- **Accuracy** (README, "Accuracy"): `benchmarks/` holds 56 real upgrades, with
  107 breaking lines and 9 negative controls that have nothing to find.
  - `--deep` catches 100% of breaking lines with no false alarms.
  - The API diff alone catches 98.1%, and release notes alone 86.9%.
  - `migrate` gets 8 of 8 rewrite cases exactly right.
