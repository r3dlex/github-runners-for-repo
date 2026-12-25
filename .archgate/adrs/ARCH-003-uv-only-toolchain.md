---
id: ARCH-003
title: uv is the only Python toolchain
domain: toolchain
rules: true
files: ["pyproject.toml", "uv.lock", "tools/**", ".github/workflows/*.yml", ".github/workflows/*.yaml", ".archgate/adrs/ARCH-003-*"]
---

# ARCH-003 — uv is the only Python toolchain

## Context

The project used Poetry for dependency management and a custom
`tools/pipeline_runner/` to mirror the GH Actions stages locally. Both
add maintenance burden and create drift between local CI and the
GitHub Actions workflows.

`uv` (>=0.5) replaces both. It is the lockfile manager, the venv
provider, and the runner of project scripts. `uv.lock` is the single
lockfile. `tools/pipeline_runner/` is deleted.

## Decision

1. **No Poetry.** `[tool.poetry.*]` blocks in `pyproject.toml` are
   removed; the project uses PEP 621 `[project]` instead.
2. **No `poetry.lock`.** It is deleted from the repo and from CI.
3. **No `tools/pipeline_runner/` and no workflow `pip install`.**
   `tools/pipeline_runner/` is deleted. Python CI workflows use
   `astral-sh/setup-uv@v4` + `uv sync --frozen` + `uv run` (or
   stdlib-only `python`/`python3` for zero-dependency probes such as
   `tools/check_pr_link.py` and `tools/ci_queue_probe.py`), never
   `pip install` or `python -m pip`.
4. **`uv.lock` is tracked.** Same reproducibility rule as `poetry.lock`
   was.

The companion rule (`no-poetry-references`) greps scoped tracked files
for `poetry` (excluding `.archgate/`) and scans
`.github/workflows/*.{yml,yaml}` for `pip install` / `-m pip` so ad-hoc
`pip` invocations cannot bypass `uv.lock` or fail on PEP 668
externally-managed runners (#72).

## Do's and Don'ts

**Do:**

- Use `uv sync` for local setup and `uv run <cmd>` for project
  scripts.
- Use `uv tool install <tool>` for one-off CLIs (archgate, pre-commit,
  gitleaks).
- Commit `uv.lock` after a `uv lock` resolution.

**Don't:**

- Don't add `poetry` or `pipenv` to the dev environment.
- Don't invoke `pip install` or `python -m pip` in `.github/workflows/*.yml`
  — install dependencies via `uv sync --frozen` or keep workflow helper
  scripts stdlib-only.
- Don't check in a `requirements.txt` — `uv.lock` is the source of
  truth.

## Implementation Pattern

Good example — `pyproject.toml` PEP 621 + PEP 735 form:

```toml
[project]
name = "github-runners-for-repo"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "requests>=2.32,<3",
    "python-dotenv>=1.1,<2",
]

[dependency-groups]
dev = [
    "pytest>=9.0.3,<10",
    "pytest-cov>=6.0,<7",
    "ruff>=0.12,<1",
]
```

Bad example — Poetry block reintroduced:

```toml
[tool.poetry]
name = "github-runners-for-repo"
```

## Consequences

**Positive:** the project has one toolchain, one lockfile, and no
custom CI mirror. `uv run` is the only command an agent needs to
know.

**Negative:** contributors with Poetry in their muscle memory have to
adapt. Mitigated by `AGENTS.md`'s `## Development Workflow` section
which uses `uv` commands only.

**Risks:** the migration can break a developer's local environment
if `uv` is not on PATH. Mitigated by the install instructions in
`AGENTS.md` and the bootstrap step in the `archgate` GH Actions job.

## Compliance and Enforcement

**Automated:**

- `.archgate/adrs/ARCH-003-uv-only-toolchain.rules.ts` — greps scoped
  tracked files for `poetry` and scans `.github/workflows/*.{yml,yaml}`
  for `pip install` / `-m pip`.
- `tests/test_check_pr_link.py` — verifies `tools/check_pr_link.py`
  runs under `python -S` (stdlib-only) and `pr-issue-link.yml` contains
  no `pip install` or `-m pip`.

**Manual:**

- A reviewer rejects a PR that adds `poetry` or `pipenv` references.

## References

- `.omc/plans/ralplan-python-modernize-shiftleft.md` §3 (Phase B)
- AC-7 (the "no Poetry anywhere" check)
- AGENTS.md (the `uv`-only Development Workflow)
