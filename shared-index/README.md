The release notes [pyupcheck](https://github.com/Astronomox/pyupcheck-Astronomox) reads to find a package's breaking changes, fetched every six hours for popular packages: GitHub releases, changelog files, docs release notes and migration guides. There is one file for each package, and a `.project.json.gz` file with its release list from PyPI (each release's date and whether it was yanked), which a check uses instead of PyPI's full document for a day after it was read. For `--deep`, the `.surfaces.json.xz` files hold the API surfaces it compares: what each package's code defines at both ends of the upgrades whose notes the index reads.

**How pyupcheck uses it.** For each dependency in the index, pyupcheck downloads that package's file. This takes a request or two instead of dozens, and none of the 60 API requests an hour that GitHub allows without a token. pyupcheck checks each file against the SHA-256 in `manifest.json.gz`. It takes only release-notes entries for the package's own project and repository. It dates each entry to when it was fetched, so an entry fetched before a newer release came out is fetched again. `--deep` takes a package's surfaces file instead of downloading the package at each version it compares, when the file has them. A check gives the same results with the index as without it.

**Turning it off.** Set `PYUPCHECK_INDEX=off`, or use `--no-cache`. To read your own index, set `PYUPCHECK_INDEX` to its https address. You can build one, for example for your company's packages, with `python -m depshift.shared_index build packages.txt out/`.

**Packages.** The list is [shared-index/packages.txt](https://github.com/Astronomox/pyupcheck-Astronomox/blob/main/shared-index/packages.txt). Open a pull request to add a package, or [an issue](https://github.com/Astronomox/pyupcheck-Astronomox/issues) to have yours left out.

**Licence.** The index's selection and arrangement are licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) by Oriola Abdullahi Adeola. The release notes it copies still belong to their authors and stay under their projects' licences.

This pre-release holds data only. pyupcheck's releases are the `v*` tags.
