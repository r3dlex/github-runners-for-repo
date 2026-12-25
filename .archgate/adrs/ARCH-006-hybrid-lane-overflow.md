---
id: ARCH-006
title: Hybrid lanes — a required check is served by the fleet or overflowed to hosted
domain: governance
rules: true
files: [".github/workflows/*.yml", "tools/ci_queue_probe.py", "tests/test_workflow_overflow.py", "tests/test_ci_queue_probe.py"]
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
- **Option 2 (chosen):** run the self-hosted leg and a tiny hosted probe
  **in parallel**; the probe watches the real queue through the run's own
  jobs API with `actions: read` only, and the hosted canonical — the
  required check — runs the work unless the fleet proved the leg in time.

## Decision

Every Linux CI workflow (all but the `runner-health.yml` heartbeat) runs
three lanes per leg:

1. **PRIMARY** `_<name>-self-hosted` on `[self-hosted, Linux]`, the whole
   Linux fleet, with `continue-on-error: true`. Nothing may trust its job
   result (no `outputs:`); the probe reads *step* conclusions instead.
2. **PROBE** `_<name>-overflow-probe` on `ubuntu-24.04` — a label no
   self-hosted runner in this org carries, so it can never bounce back
   onto the fleet — runs `tools/ci_queue_probe.py` (stdlib-only), never
   carries `continue-on-error`, and always exits 0.
3. **CANONICAL** `<name>` — unchanged job id and display name, so the
   branch-protection required contexts do not move — `needs` *only* the
   probe, runs `if: ${{ !cancelled() }}` on `ubuntu-24.04`, and gates
   every work step on `needs._<name>-overflow-probe.outputs.overflow_<key> != 'false'`.

Per leg the probe writes `overflow_<key>=false` **only** when the primary's
last step concluded `success`; it writes `true` when the leg was still
queued, still unseen, or the API still unreachable when the 60 s grace ran
out, when the watched step failed or was skipped or the leg finished
without it, or when a started leg outlived its 30 m watcher budget.

**A green required check therefore means: the fleet served the leg, or the
hosted canonical ran the same work.** It never means "nothing ran": the
condition polarity is fail-closed — work runs UNLESS the probe literally
said `false`, so a missing, stale or garbage probe output costs a hosted
rerun and nothing else.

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

Good — the canonical gates each work step on the inverted condition:

```yaml
  lint:
    needs: _lint-overflow-probe
    if: ${{ !cancelled() }}
    runs-on: ubuntu-24.04
    steps:
      - name: Route
        run: echo "overflow=${{ needs._lint-overflow-probe.outputs.overflow_lint }}"
      - if: needs._lint-overflow-probe.outputs.overflow_lint != 'false'
        uses: actions/checkout@v4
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
wedged or suspended fleet costs at most the 60 s grace before hosted takes
over; a leg the fleet *failed* is rerun hosted instead of turning the PR
red; and the required-check names — the branch-protection contract — do
not change.

**Negative:**

- *Duplicate execution is certain after a takeover, not possible.* GitHub
  offers no per-job cancel here, so the queued primary still runs when a
  runner frees: overflow **adds** fleet load. It never hides a failure —
  the probe answers only "did the fleet serve the leg in time".
- *Hosted minutes are spent on every push, even when the fleet serves
  everything.* The probe watches for the primary's full runtime (≈3 min
  for `test`), and each of the 11 canonical jobs boots a hosted runner just
  to evaluate `Route`: ≈9 hosted wall-clock minutes, ≈23 billable minutes
  per push with zero hosted work. Free on this public repository; in a
  private one it counts against the included minutes (≈130 fully-served
  pushes on #38's 3000 min/month).
- *Hosted is a hard dependency.* No fleet runner carries `ubuntu-24.04`,
  so if hosted cannot start (a spending-limit failure), every required
  check goes red with a healthy fleet. That is the right trade for this
  public repository; adopting the pattern elsewhere (#38, #21) must make
  it consciously.
- 18 extra job definitions (20 job check-runs) per pull request (a probe
  and a primary per workflow, with `test.yml`'s primary expanding to 3
  matrix legs), and the pattern is per-repository YAML with no reusable
  component yet.

**Risks:** a pickup slower than the grace takes a healthy leg over
(observable in the probe's log as `overflow_<key>=true` on a leg that then
succeeds on the fleet — raise `--grace` if it recurs); a fleet-side failure
*after* the watched step is masked (keep the watched step last).

## Compliance and Enforcement

**Automated:**

- `.archgate/adrs/ARCH-006-hybrid-lane-overflow.rules.ts` —
  `hybrid-lane-polarity` checks every CI workflow, on the parsed YAML:
  the lanes exist, the probe is hosted-only and never absorbed, the primary
  is `[self-hosted, Linux]` + `continue-on-error` with no `outputs`, the
  canonical needs only the probe, is never skipped, and gates every work
  step on the inverted condition with keys the probe actually decides; the
  heartbeat has no hosted lane.
- `tests/test_workflow_overflow.py` — the same invariants as text, plus
  the required display names against the documented branch-protection
  context list (`docs/branch-protection.md`).
- `tests/test_ci_queue_probe.py` — the probe's decision table, including
  "only an observed `success` produces `false`".

**Manual:**

- The grace (60 s) and watcher budget (30 m) are reviewed against the
  fleet's measured pickup latency; `docs/branch-protection.md` keeps the
  required contexts this ADR freezes.

## References

- Issue #47 (the gap), PR #49 (the implementation), PR #39 (the rejected
  selector design)
- `AGENTS.md`, "Hybrid lanes"; `specs/PIPELINES.md`, "Hybrid lanes"
- `tools/ci_queue_probe.py` (module docstring: the full decision table)
- ARCH-002 (the required contexts the canonical names must keep)
