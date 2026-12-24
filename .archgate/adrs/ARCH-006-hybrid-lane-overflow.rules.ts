/// <reference path="../rules.d.ts" />

// ARCH-006 — the three-lane contract of every CI workflow, checked on the
// parsed YAML. archgate evaluates static files only; the live polarity (a
// dead probe still producing a green-but-honest check) is proven by
// tests/test_workflow_overflow.py and tests/test_ci_queue_probe.py, which
// this rule mirrors rather than replaces.

const CI_WORKFLOWS = [
  "archgate",
  "build",
  "coverage",
  "deptry-pip-audit",
  "lint",
  "pr-issue-link",
  "secrets-scan",
  "test",
  "ty",
];

const HOSTED_ONLY = "ubuntu-24.04";
const PRIMARY_LABELS = ["self-hosted", "Linux"];
const NEVER_SKIPPED = "${{ !cancelled() }}";

type Mapping = { [key: string]: YamlValue };

function mapping(value: YamlValue | undefined): Mapping | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Mapping)
    : null;
}

function text(value: YamlValue | undefined): string | null {
  return typeof value === "string" ? value : null;
}

function stepsOf(job: Mapping): Mapping[] {
  const steps = job.steps;
  return Array.isArray(steps) ? steps.map(mapping).filter((step): step is Mapping => step !== null) : [];
}

export default {
  rules: {
    "hybrid-lane-polarity": {
      description:
        "Every CI workflow keeps the three-lane contract: a hosted-only probe that is never absorbed, a self-hosted primary nobody trusts, and a canonical required check gated on != 'false' that is never skipped (per ARCH-006)",
      severity: "error",
      async check(ctx) {
        for (const base of CI_WORKFLOWS) {
          const path = `.github/workflows/${base}.yml`;
          const fail = (message: string, fix: string) =>
            ctx.report.violation({
              message: `ARCH-006 ${path}: ${message}`,
              file: path,
              fix,
            });
          let jobs: Record<string, Mapping>;
          try {
            const { content } = await ctx.readYAML(path);
            const raw = mapping(content)?.jobs;
            jobs = mapping(raw) ?? {};
          } catch {
            fail("the workflow could not be read or parsed", "Fix the YAML; the lanes cannot be checked otherwise.");
            continue;
          }

          const probeId = `_${base}-overflow-probe`;
          const primaryId = `_${base}-self-hosted`;
          const probe = jobs[probeId];
          const primary = jobs[primaryId];
          const canonical = jobs[base];
          if (!probe || !primary || !canonical) {
            fail(
              `a lane is missing (probe ${probe ? "ok" : "MISSING"}, primary ${primary ? "ok" : "MISSING"}, canonical ${canonical ? "ok" : "MISSING"})`,
              `Restore the three lanes: ${primaryId}, ${probeId} and ${base}.`,
            );
            continue;
          }

          // The probe is hosted-only and must never be absorbed or skipped:
          // its only dependent is the required check.
          if (probe["runs-on"] !== HOSTED_ONLY) {
            fail(`the probe runs on ${JSON.stringify(probe["runs-on"])}`, `Set the probe's runs-on to ${HOSTED_ONLY}.`);
          }
          if (probe["continue-on-error"]) {
            fail("the probe is absorbed by continue-on-error", "Remove continue-on-error from the probe.");
          }
          if (probe["timeout-minutes"] === undefined) {
            fail("the probe has no timeout-minutes", "Bound the probe with timeout-minutes (35 covers a served primary's 30m plus the grace).");
          }
          const probeStep = stepsOf(probe).find((step) => step.id === "queue");
          const probeCommand = text(probeStep?.run) ?? "";
          if (!probeStep || !probeCommand.includes("tools/ci_queue_probe.py")) {
            fail("no step with id: queue runs tools/ci_queue_probe.py", "The probe decision must come from a step with id: queue that runs tools/ci_queue_probe.py.");
          }
          const legKeys = [...probeCommand.matchAll(/--leg "([^="]+)=/g)].map((match) => match[1]);
          const declared = Object.keys(mapping(probe.outputs) ?? {});
          const expected = legKeys.map((key) => `overflow_${key}`).sort();
          if (legKeys.length === 0) {
            fail("the probe watches no --leg", "Pass at least one --leg \"KEY=DISPLAY NAME\" to the probe.");
          } else if (new Set(legKeys).size !== legKeys.length) {
            fail(`--leg KEY repeats: ${legKeys.join(", ")}`, "Every --leg KEY must be unique; decisions are keyed by it.");
          } else if (JSON.stringify(declared.sort()) !== JSON.stringify(expected)) {
            fail(
              `the probe decides ${JSON.stringify(expected)} but declares ${JSON.stringify(declared)}`,
              "Map every overflow_<KEY> as a job output: `overflow_<KEY>: ${{ steps.queue.outputs.overflow_<KEY> }}`.",
            );
          }

          // The primary is the preferred lane, and nothing may trust its
          // job result.
          const primaryRunsOn = primary["runs-on"];
          const primaryLabels = Array.isArray(primaryRunsOn) ? primaryRunsOn : [primaryRunsOn];
          if (JSON.stringify(primaryLabels) !== JSON.stringify(PRIMARY_LABELS)) {
            fail(
              `the primary runs on ${JSON.stringify(primaryRunsOn)}`,
              `Set the primary's runs-on to [${PRIMARY_LABELS.join(", ")}].`,
            );
          }
          if (primary["continue-on-error"] !== true) {
            fail("the primary is not continue-on-error: true", "A fleet failure must not fail the run: set continue-on-error: true.");
          }
          if (primary.outputs !== undefined) {
            fail("the primary publishes outputs", "Nothing may trust the primary's job result; remove its outputs.");
          }
          const primarySteps = stepsOf(primary);
          const watched = probeCommand.match(/--step "([^"]+)"/)?.[1];
          const lastStepName = text(primarySteps[primarySteps.length - 1]?.name);
          if (watched === undefined || watched !== lastStepName) {
            fail(
              `the probe watches ${JSON.stringify(watched ?? null)} but the primary's last step is ${JSON.stringify(lastStepName)}`,
              "Point --step at the primary's LAST step and keep it last: a step after it is invisible to the probe.",
            );
          }

          // The canonical is the required check: it depends on the probe
          // alone, is never skipped, and gates its work on the inverted
          // condition so an unknown answer costs a hosted rerun.
          const needs = canonical.needs;
          const needsIds = Array.isArray(needs) ? needs : [needs];
          if (needsIds.length !== 1 || needsIds[0] !== probeId) {
            fail(`the canonical needs ${JSON.stringify(needs ?? null)}`, `The canonical must need only ${probeId}: a needs on the primary lets a queued primary wedge the required check.`);
          }
          if (canonical.if !== NEVER_SKIPPED) {
            fail(`the canonical's job-level if is ${JSON.stringify(text(canonical.if))}`, `Set the canonical's if to ${NEVER_SKIPPED}: a dead probe must still let the required check run.`);
          }
          if (canonical["runs-on"] !== HOSTED_ONLY) {
            fail(`the canonical runs on ${JSON.stringify(canonical["runs-on"])}`, `The canonical must stay hosted-only: set runs-on to ${HOSTED_ONLY}.`);
          }
          if (canonical["continue-on-error"]) {
            fail("the canonical is absorbed by continue-on-error", "The required check must be able to fail.");
          }
          const consumed = new Set<string>();
          let gated = 0;
          for (const step of stepsOf(canonical).slice(1)) {
            const condition = text(step.if);
            if (condition === null || !condition.includes("!= 'false'")) {
              fail(
                `canonical step ${JSON.stringify(text(step.name) ?? text(step.uses) ?? text(step.run)?.slice(0, 40) ?? "(unnamed)")} has no inverted condition`,
                "Gate every canonical step after Route on `needs.<probe>.outputs.overflow_<KEY> != 'false'`.",
              );
              continue;
            }
            gated += 1;
            for (const match of condition.matchAll(/outputs\.(overflow_[A-Za-z0-9_-]+)/g)) {
              consumed.add(match[1]);
            }
          }
          if (gated === 0) {
            fail("the canonical gates no work step", "Gate every canonical work step on the inverted probe condition.");
          }
          if (mapping(canonical.strategy)?.matrix === undefined) {
            const consumedKeys = [...consumed].sort();
            if (JSON.stringify(consumedKeys) !== JSON.stringify(expected)) {
              fail(
                `the canonical reads ${JSON.stringify(consumedKeys)} but the probe decides ${JSON.stringify(expected)}`,
                "Every key the canonical reads must be one the probe decides; an unmatched key resolves empty and reruns the work hosted.",
              );
            }
          }
        }

        // The fleet heartbeat must never overflow onto hosted machines: a
        // hosted leg would report "served" for a tier that has no runner.
        const heartbeat = await ctx
          .readYAML(".github/workflows/runner-health.yml")
          .then((result) => mapping(result.content)?.jobs)
          .catch(() => null);
        if (heartbeat) {
          for (const [id, job] of Object.entries(mapping(heartbeat) ?? {})) {
            if (id.includes("overflow-probe") || job["runs-on"] === HOSTED_ONLY) {
              ctx.report.violation({
                message: `ARCH-006 .github/workflows/runner-health.yml: job ${id} is a hosted overflow lane`,
                file: ".github/workflows/runner-health.yml",
                fix: "Keep the heartbeat self-hosted only; it must observe the fleet, not stand in for it.",
              });
            }
          }
        }
      },
    },
  },
} satisfies RuleSet;
