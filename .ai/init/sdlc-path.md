# SDLC Path — github-runners-for-repo

**Profile**: brownfield tooling
**Date**: 2026-10-18

This brownfield repo runs **autobahn** directly — no hosted issue tracker, no hosted wiki, no language-pack configuration.

## Work intake
- Through **PR description only** (no Jira / Linear / GitHub Project board).
- Every PR body must contain `Closes #N` / `Fixes #N` (enforced by archgate ADR-001 and CI workflow `pr-issue-link`).
- Work tracking artifacts under `.omc/{drafts,plans,research,specs,wiki}/` are tracked (AC-19; local `.omc/wiki/` output is ignored via `.omc/.gitignore`), while transient operational state under `.omc/{state,sessions,handoffs}/`, `.omc/project-memory.json`, and `.omc/template-version.json` is gitignored.

## Toolchain
- Python 3.11+; `uv` is the only Python toolchain (ADR-003).
- `pytest` for tests; coverage floor 95% (ADR-004).
- `ruff check` + `ruff format` for lint/format.
- `ty` for type checking.
- `deptry` + `pip-audit` for dependency hygiene.
- archgate for ADR compliance.

## CI / verification
- GitHub Actions: 12 workflows (10 CI + 1 scheduled `runner-health` heartbeat + 1 manual `ci-base-job-smoke` pilot), enforcing 8 required logical gates across 10 required status-check contexts (`test` reports `test (3.11)`, `test (3.12)`, `test (3.13)`) + 1 optional (`secrets-scan`).
- Pre-commit mirrors the 6 fast hooks locally (`lint`, `test`, `build`, `archgate`, `pr-issue-link`, `ty`); pre-push adds `coverage` + `deptry-pip-audit`.
- All 10 required status-check contexts must pass before merge.

## Merge policy
- 1 approving review.
- Admin is NOT exempt from review (single-owner repo, ADR-002).
- Single-owner merge deadlock: temp-relax `enforce_admins` -> admin `--squash` merge -> restore. This is the documented workaround, not a bypass.

## Lifecycle (4 phases)

1. **Bootstrap** — capture `.ai/init/*` + `.ai/matrix.json`. (Done at init.)
2. **Spec & Plan** — write the spec, sequence the plan. PR description is the durable plan for reviewers; `.omc/plans/` holds the AI-side plan.
3. **Implement** — smallest viable diff. Mirror CI locally. Keep coverage >=95%.
4. **Verify & Ship** — run all 8 logical gates (10 required status-check contexts) on the PR, ensure green, merge through the deadlock workaround if blocked.
