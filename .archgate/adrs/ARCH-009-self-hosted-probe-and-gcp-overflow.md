---
id: ARCH-009
title: Self-hosted overflow probe, 15-minute heartbeat dispatch, GCP last-resort overflow
domain: governance
rules: true
files: [".github/workflows/*.yml", "tools/ci_overflow_rescue.py", "tools/ci_overflow_verdict.py", "tools/check_runner_tooling.py", "scripts/dispatch-runner-health.sh", "tests/test_workflow_overflow.py"]
---

# ARCH-009 — Self-hosted overflow probe and ordered last-resort lanes

## Context

ARCH-006 spent GitHub-hosted minutes on every workflow run: a hosted
`overflow-probe` watched the fleet, and each required check booted a hosted
runner just to skip. On 28 Dec 2026 that pattern billed hosted minutes even
when the fleet served every leg. The org had 289 of 3,000 included minutes
left. GitHub's `schedule` event also created only a few `runner-health` runs
per day despite a 15-minute cron.

Runner order remains: self-hosted fleet, GitHub-hosted, Cloud Run
(`gcp-x64-run`), then e2-micro (`gcp-x64-vm`).

## Decision

1. The overflow probe runs on `[self-hosted, Linux]`. A hosted rescue on
   `ubuntu-24.04` starts in parallel and decides overflow only when the fleet
   probe does not start within the 60 s grace.
2. The required check is skipped only when a probe literally said `false`.
   A skipped required check counts as successful, and that is safe only
   because the probe observed the fleet's watched step succeed. Any other
   answer runs the overflow work.
3. Overflow work prefers `ubuntu-24.04`, then `[self-hosted, Linux, X64, gcp-x64-run]`,
   then `[self-hosted, Linux, X64, gcp-x64-vm]`. GCP labels stay opt-in; they
   are never added to the generic primary.
4. `runner-health.yml` stays self-hosted. A host timer may `workflow_dispatch`
   it every 15 minutes without hosted minutes. The GitHub cron remains
   best-effort.
5. The linux-x64 heartbeat flags missing pnpm 12.29.0, biome, tsrs, trivy,
   Deno, Python `jsonschema`, and the presence (never values) of
   `SUPERMAN_DENO_BIN` and `SUPERMAN_APP_KEY_PATH`.

## Consequences

A healthy fleet no longer boots hosted overflow-work or skip-start required
checks. The hosted rescue still starts, and stands down in seconds when the
fleet probe starts. ci-images builds stay hosted by design.

## References

- ARCH-006 (hybrid lanes)
- Issue #94
- `r3dlex/gcp-control` precedence (fleet, hosted, Cloud Run, e2-micro)
