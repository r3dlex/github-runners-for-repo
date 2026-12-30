---
id: ARCH-006
title: Hybrid lanes — a required check is served by the fleet or overflowed to hosted
domain: governance
rules: true
files: [".github/workflows/*.yml", ".github/actions/**", "tools/ci_queue_probe.py", "tools/ci_overflow_verdict.py", "tests/test_workflow_overflow.py", "tests/test_ci_queue_probe.py"]
---

# ARCH-006 — Hybrid lanes: self-hosted preferred, hosted minutes as timed overflow

## Context

GitHub's scheduler picks at random among the runners that match a job's
`runs-on` labels; there is no "prefer self-hosted" switch, and a queued job
is not bounded by `timeout-minutes` (that clock starts when the job
*starts*). Issue #47 recorded the result: the X64 fleet received no CI at
all, the heavy canonical legs bounced between the fleet and GitHub-hosted,
and a busy or suspended fleet queued jobs indefinitely while the included
hosted minutes went unused.

Two designs were considered:

- **Option 1 (rejected, PR #39):** a hosted *selector* job reads the org
  runner inventory before each lane and picks `runs-on` in advance. It
  needs a PAT with org-wide runner read scope (`GITHUB_TOKEN` cannot list
  org runners), decides from a snapshot (a queue that forms afterwards
  still wedges the lane), and routes but does not rerun a leg that the
  fleet *failed*.
- **Option 2 (chosen):** run the self-hosted leg and a tiny fleet probe
  **in parallel**; the probe watches the real queue through the run's own
  jobs API with `actions: read` only. The required check runs on the fleet
  and reports the verdict. Overflow work runs only when the fleet did not
  prove the leg in time.

## Decision

Every Linux CI workflow (all but the `runner-health.yml` heartbeat) runs
three lanes per leg:

1. **PRIMARY** `_<name>-self-hosted` on `[self-hosted, Linux]`, the whole
   Linux fleet, with `continue-on-error: true`. Nothing may trust its job
   result (no `outputs:`); the probe reads *step* conclusions instead.
2. **PROBE** `_<name>-overflow-probe` on `[self-hosted, Linux]` runs
   `tools/ci_queue_probe.py` (stdlib-only), never carries
   `continue-on-error`, and always exits 0. There is no hosted rescue.
3. **CANONICAL** required check — unchanged display name — runs
   `if: ${{ !cancelled() }}` on `[self-hosted, Linux]` and reports
   `tools/ci_overflow_verdict.py`. It does not need the probe. It reads
   the primary's last step as the served marker and fails closed if
   neither the fleet nor an overflow lane serves the leg. Overflow work
   is skipped when the probe said `false`.

The repeated probe and verdict steps are implemented by the local composite
actions `.github/actions/ci-queue-probe` and
`.github/actions/ci-overflow-verdict` (issue #97). Each calling workflow keeps
its checkout, job-level lane contract, required-check name, outputs, and
workflow-specific primary work steps. This is local deduplication only; it
does not create a cross-repo reusable workflow or change routing.

Per leg the probe writes `overflow_<key>=false` **only** when the primary's
last step concluded `success`; it writes `true` when the leg was still
queued, still unseen, or the API still unreachable when the 900 s grace ran
out, when the watched step failed or was skipped or the leg finished
without it, or when a started leg outlived its 30 m watcher budget.

**A green required check therefore means: the fleet served the leg, or an
overflow lane ran the same work and passed.** It never means "nothing ran":
the polarity is fail-closed — overflow work runs UNLESS the probe literally
said `false`, and the required check fails when neither the fleet nor an
overflow lane passed.

## Do's and Don'ts

**Do:**

- Keep the three invariants: the inverted `!= 'false'` conditions,
  `!cancelled()` (not `success()`) on the canonical, and the probe always
  exiting 0.
- Keep `--step` pointed at the primary's LAST step, and keep that step
  last (named or not) — a step after it is invisible to the probe.
- Keep the probe's `--leg` keys, its declared `outputs:` and the keys the
  canonical reads as the same set.
- Use distinct artifact names when both lanes upload: `build.yml` uploads
  `dist-fleet` on the primary and `dist` (with `overwrite: true`) on the
  canonical, because artifact names are unique per run and a takeover
  leaves the primary queued, not cancelled.

**Don't:**

- Don't `needs` the primary from the canonical — a queued primary would
  wedge the required check.
- Don't add an overflow lane to `runner-health.yml`: a hosted leg would
  report "served" for a tier that has no runner.
- Don't trust `ubuntu-latest` as a hosted-only label — fleet runners carry
  it; use `ubuntu-24.04`.

## Implementation Pattern

Good — the required check always runs on the fleet, and overflow work is
gated on the inverted condition:

```yaml
  _lint-hosted:
    needs: _lint-overflow-probe
    if: ${{ !cancelled() && needs._lint-overflow-probe.outputs.overflow_lint != 'false' }}
    runs-on: ubuntu-24.04

  lint:
    needs: [_lint-overflow-probe, _lint-hosted, _lint-overflow-gcp-watch, _lint-overflow-gcp-vm-watch]
    if: ${{ !cancelled() }}
    runs-on: [self-hosted, Linux]
```

Bad — a `success()` gate would skip the required check when the probe
dies, and a skipped required check counts as successful:

```yaml
  lint:
    needs: _lint-overflow-probe
    if: success()          # a dead probe skips the required check
```

## Consequences

**Positive:** the whole fleet drains the queue on both architectures; a
wedged or suspended fleet costs at most the 900 s grace before hosted takes
over; a leg the fleet *failed* is rerun on overflow instead of turning the
PR red; a healthy fleet path boots zero GitHub-hosted jobs; and the
required-check names — the branch-protection contract — do not change.

**Negative:**

- *Duplicate execution is certain after a takeover, not possible.* GitHub
  offers no per-job cancel here, so the queued primary still runs when a
  runner frees: overflow **adds** fleet load. It never hides a failure —
  the probe answers only "did the fleet serve the leg in time".
- *Each workflow has one probe, and that probe waits on `r3dlex-control`.*
  The wait does not occupy a Linux build slot. A repo-scoped control
  runner with labels exactly `self-hosted, r3dlex-control` is supported.
  The live runner is `r3dlex-control-1` (repo runner id 33). One control
  runner serializes the probes; that is acceptable because the probes do
  not hold build slots. A full pull-request push starts one probe per
  workflow plus the primaries. The 900 s grace exists so a late primary
  can still finish on the fleet.
- *The required check is a short job.* It needs the primary and the
  overflow jobs, starts only after they finish, and reads the verdict
  once. It does not poll on a build slot. If the probe cannot start, the
  check stays pending rather than passing.
- A pull request starts a primary, a probe, hosted overflow, two GCP
  overflow jobs, and two GCP watch jobs per workflow, plus three test
  legs. The probe and canonical verdict implementations are shared through
  local composite actions; primary workloads and job-level lane contracts
  remain explicit in each calling workflow.

**Risks:** a pickup slower than the grace takes a healthy leg over
(observable in the probe's log as `overflow_<key>=true` on a leg that then
succeeds on the fleet — raise `--grace` if it recurs); a fleet-side failure
*after* the watched step is masked (keep the watched step last).

## Compliance and Enforcement

**Automated:**

- `.archgate/adrs/ARCH-006-hybrid-lane-overflow.rules.ts` —
  `hybrid-lane-polarity` checks every CI workflow, on the parsed YAML:
  the lanes exist, the probe runs on `r3dlex-control` and is never absorbed, the primary
  is `[self-hosted, Linux]` + `continue-on-error` with no `outputs`, the
  canonical needs the primary and the overflow jobs, is never skipped, and
  reads the verdict once; the heartbeat has no hosted lane.
- `tests/test_workflow_overflow.py` — the same invariants as text, plus
  the required display names against the documented branch-protection
  context list (`docs/branch-protection.md`).
- `tests/test_ci_queue_probe.py` — the probe's decision table, including
  "only an observed `success` produces `false`".

**Manual:**

- The grace (900 s, `CI_OVERFLOW_GRACE_SECONDS`) and watcher budget (30 m) are reviewed against the
  fleet's measured pickup latency; `docs/branch-protection.md` keeps the
  required contexts this ADR freezes.

## References

- Issue #47 (the gap), PR #49 (the implementation), PR #39 (the rejected
  selector design)
- `AGENTS.md`, "Hybrid lanes"; `specs/PIPELINES.md`, "Hybrid lanes"
- `tools/ci_queue_probe.py` (module docstring: the full decision table)
- ARCH-002 (the required contexts the canonical names must keep)
