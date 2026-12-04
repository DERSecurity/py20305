# Contributing

Contributions are welcome — bug reports, interop findings from real utility
servers, connectors, and documentation.

[AGENTS.md](AGENTS.md) has the rules a change is held to, for people and for coding
agents alike: what decides correctness, what may not be committed, and which
documentation moves with the code. This page covers setup and how changes land.

## Before you write code

**For a bug**, open an issue with enough to reproduce it: the server
implementation you were talking to, the resource or event involved, and the XML
if you have it. Interop bugs are the most valuable reports this project gets
and the hardest to reconstruct after the fact.

**For a feature or a behavior change**, open an issue first. This is a protocol
implementation, so the useful question is usually not "should we do this" but
"what does the standard say" — and that discussion is cheaper before the code
than after.

**For a connector**, note that only SunSpec Modbus ships in-tree. A connector
for your own device usually belongs in your project, using `CustomDeviceConfig`
or a `factory_resolver`; see the
[connector guide](https://dersecurity.github.io/py20305/connectors/).
Open an issue if you think one belongs here.

## Development setup

```bash
git clone https://github.com/DERSecurity/py20305
cd py20305
uv sync --extra dev                                 # installs the versions uv.lock pins
source .venv/bin/activate                           # Windows: .venv\Scripts\activate
```

`uv.lock` pins the versions CI tests against. It also pins the tools that
build and check the distributions (the `build` and `release` dependency groups)
and the dependencies the container images install, all with their hashes. It is
not part of the package: `pip install py20305` still resolves the ranges in
`pyproject.toml`. After changing a dependency in `pyproject.toml`, run
`uv lock` and commit both files together; CI fails with `--locked` when they
disagree. Dependabot proposes the lock updates for new upstream releases every
week. A weekly workflow, `Latest dependencies`, installs the newest versions
the ranges allow and runs the unit suite, so an upstream release that breaks
consumers is found without waiting for the lock to catch up. That workflow is
the one install that is deliberately not pinned.

Then:

```bash
pytest tests -q
ruff check src tests examples scripts fuzz
mypy src/py20305
python scripts/build_changelog.py --check
mkdocs serve
```

CI runs all of these on Python 3.11, 3.12, 3.13 and 3.15 on Linux, plus a Windows
and a macOS job on 3.12. It also builds the package and checks the XSDs are inside the wheel.

## What a good change looks like

**Tests that could fail.** A test that passes against the broken code tests
nothing. The check that catches this: revert your fix, confirm the test fails,
restore it. Assertions shaped like the fixture rather than the behavior are the
usual way this goes wrong.

**Comments that say why.** What the code does is visible; why it does that
rather than the obvious thing is not. Where the standard forced your hand, cite
the clause — `IEEE 2030.5-2018 §8.9.3.4 rule (r)` tells the next reader far
more than a restatement of the line below it.

**Behavior documented where a user will find it.** A change an operator can see
belongs in `docs/`, in the same pull request.

**Type annotations on public API.** `mypy` runs with `disallow_untyped_defs` on
`src/`. Tests are exempt.

## How changes land

Every change to `main` arrives through a pull request -- including the
maintainers' own. Direct pushes, force pushes and branch deletion are blocked
by a repository ruleset, with no bypass for anyone. A pull request merges when
CI is green: lint, the test matrix, the package build and the container image.

A changelog entry is a file in `changelog.d/`, not an edit to `CHANGELOG.md`.
Name it `<pull-request>.<category>.md` and write the entry body into it;
`changelog.d/README.md` has the rules and the reason, which is that two pull
requests editing the same `[Unreleased]` heading conflict on every pair.

Releases follow the same road: a pull request folds the fragments in with
`python scripts/build_changelog.py --release X.Y.Z`, bumps the version, runs
`uv lock` (the lock records the package's own version, so CI's `--locked`
install fails until it is refreshed), and deletes the fragments it consumed in
that same commit. Once it merges, pushing the `vX.Y.Z` tag builds, checks and
publishes the release.

## Conventions

- Line length 100, enforced by `ruff`.
- American English in code, comments, and documentation.
- Commit messages: a short imperative subject, then prose explaining why the
  change is right. No trailers.

## Reporting a security issue

Please do not open a public issue for a vulnerability. See
[SECURITY.md](SECURITY.md).
