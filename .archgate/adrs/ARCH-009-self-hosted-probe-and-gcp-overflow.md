---
id: ARCH-009
title: Self-hosted overflow probe, 15-minute heartbeat dispatch, GCP last-resort overflow
domain: governance
rules: true
files: [".github/workflows/*.yml", "tools/ci_queue_probe.py", "tools/ci_overflow_verdict.py", "tools/check_runner_tooling.py", "scripts/dispatch-runner-health.sh", "tests/test_workflow_overflow.py"]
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

1. The overflow probe and the GCP watch jobs run on
   `[self-hosted, r3dlex-control]`. That label is served only by runners
   that do not carry `Linux`, so the wait never occupies a build slot.
   A repo-scoped runner with those two labels is supported. The live
   runner is `r3dlex-control-1` (repo runner id 33). One control runner
   serializes the probes, which is acceptable because they do not hold
   build slots.
   There is no hosted rescue. If the probe cannot start, the required
   check stays pending and visible. It does not pass.
2. The required check always runs (`if: ${{ !cancelled() }}`) on
   `[self-hosted, Linux]`. It needs the primary and the overflow jobs, not
   the probe, and it reads the result once after those jobs finish. It
   fails when the fleet leg failed and no overflow rerun passed. Overflow
   work is skipped when the probe said `false`.
3. Overflow work prefers `ubuntu-24.04`, then `[self-hosted, Linux, X64, gcp-x64-run]`,
   then `[self-hosted, Linux, X64, gcp-x64-vm]`. GCP labels stay opt-in; they
   are never added to the generic primary. A GCP job that has not started
   within 600s fails the required check. `r3dlex-org` on idle x64-5..8 is an
   explicit host-side label change, not a default provision label.
4. `runner-health.yml` stays self-hosted. A host timer may `workflow_dispatch`
   it every 15 minutes without hosted minutes. The GitHub cron remains
   best-effort.
5. The linux-x64 heartbeat flags missing pnpm 12.29.0, biome, tsrs, trivy,
   Deno, `superman`, Python `jsonschema`, and the presence (never values) of
   `SUPERMAN_DENO_BIN`. Runners and CI jobs carry no GitHub App private key
   (`SUPERMAN_APP_KEY_PATH`); a legacy definition emits a value-free warning
   until Superman ticket 185 rollout removes it.

## Consequences

A healthy fleet path boots zero GitHub-hosted jobs. ci-images builds stay
hosted by design.

## References

- ARCH-006 (hybrid lanes)
- Issue #94
- `r3dlex/gcp-control` precedence (fleet, hosted, Cloud Run, e2-micro)
