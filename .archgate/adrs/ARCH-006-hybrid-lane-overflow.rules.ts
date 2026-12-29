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
const HOSTED_ALIAS = "ubuntu-latest";
const PRIMARY_LABELS = ["self-hosted", "Linux"];
const NEVER_SKIPPED = "${{ !cancelled() }}";
const MIN_PROBE_TIMEOUT_MINUTES = 40;

type Mapping = { [key: string]: YamlValue };

function mapping(value: YamlValue | undefined): Mapping | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Mapping)
    : null;
}

function text(value: YamlValue | undefined): string | null {
  return typeof value === "string" ? value : null;
}

function escapeRegex(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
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
          let workflowRoot: Mapping | null = null;
          let jobs: Record<string, Mapping>;
          try {
            const { content } = await ctx.readYAML(path);
            workflowRoot = mapping(content);
            const raw = workflowRoot?.jobs;
            jobs = (mapping(raw) ?? {}) as Record<string, Mapping>;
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

          // The probe runs on the fleet so a healthy pool decides overflow
          // without hosted minutes. A hosted rescue stands in when the probe
          // cannot start. The probe must never be absorbed.
          const probeRunsOn = probe["runs-on"];
          const probeLabels = Array.isArray(probeRunsOn) ? probeRunsOn : [probeRunsOn];
          if (JSON.stringify(probeLabels) !== JSON.stringify(PRIMARY_LABELS)) {
            fail(
              `the probe runs on ${JSON.stringify(probeRunsOn)}`,
              `Set the probe's runs-on to [${PRIMARY_LABELS.join(", ")}].`,
            );
          }
          const rescue = jobs[`_${base}-overflow-rescue`];
          if (!rescue || rescue["runs-on"] !== HOSTED_ONLY) {
            fail(
              "the hosted overflow rescue is missing or not hosted-only",
              `Add _${base}-overflow-rescue on ${HOSTED_ONLY} so a starved fleet probe cannot wedge the required check.`,
            );
          }
          if (probe["continue-on-error"]) {
            fail("the probe is absorbed by continue-on-error", "Remove continue-on-error from the probe.");
          }
          const probeTimeout = probe["timeout-minutes"];
          if (
            typeof probeTimeout !== "number" ||
            !Number.isFinite(probeTimeout) ||
            probeTimeout < MIN_PROBE_TIMEOUT_MINUTES
          ) {
            fail(
              `the probe timeout-minutes is ${JSON.stringify(probeTimeout ?? null)} (must be >= ${MIN_PROBE_TIMEOUT_MINUTES})`,
              `Bound the probe with timeout-minutes: ${MIN_PROBE_TIMEOUT_MINUTES} (covers a served primary's 30m plus grace, retries, and polling).`,
            );
          }
          const probePerms = mapping(probe.permissions) ?? mapping(workflowRoot?.permissions);
          if (probePerms?.contents !== "read" || probePerms?.actions !== "read") {
            fail(
              `the probe permissions are ${JSON.stringify(probePerms ?? null)}`,
              "Grant permissions { contents: read, actions: read } on the probe job (or workflow).",
            );
          }
          const probeStep = stepsOf(probe).find((step) => step.id === "queue");
          const probeCommand = text(probeStep?.run) ?? "";
          if (!probeStep || !probeCommand.includes("tools/ci_queue_probe.py")) {
            fail("no step with id: queue runs tools/ci_queue_probe.py", "The probe decision must come from a step with id: queue that runs tools/ci_queue_probe.py.");
          }
          const legKeys = [...probeCommand.matchAll(/--leg "([^="]+)=/g)].map((match) => match[1]);
          const declaredOutputs = mapping(probe.outputs) ?? {};
          const declared = Object.keys(declaredOutputs);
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
          } else {
            for (const key of expected) {
              const expectedExpr = `\${{ steps.queue.outputs.${key} }}`;
              if (declaredOutputs[key] !== expectedExpr) {
                fail(
                  `probe output ${key} maps to ${JSON.stringify(declaredOutputs[key])}`,
                  `Map ${key} to ${expectedExpr}.`,
                );
              }
            }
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

          // The canonical is the required check. It is skipped only when a
          // probe literally said false; otherwise it aggregates overflow lanes.
          const needs = canonical.needs;
          const needsIds = Array.isArray(needs) ? needs : [needs];
          const requiredNeeds = [
            probeId,
            `_${base}-overflow-rescue`,
            `_${base}-hosted`,
            `_${base}-overflow-gcp-run`,
            `_${base}-overflow-gcp-vm`,
          ];
          if (JSON.stringify(needsIds) !== JSON.stringify(requiredNeeds)) {
            fail(
              `the canonical needs ${JSON.stringify(needs ?? null)}`,
              `The canonical must need ${requiredNeeds.join(", ")} and never the primary.`,
            );
          }
          const canonicalIf = text(canonical.if) ?? "";
          if (!canonicalIf.includes("always()") || !canonicalIf.includes("!cancelled()") || !canonicalIf.includes("== 'false'")) {
            fail(
              `the canonical's job-level if is ${JSON.stringify(text(canonical.if))}`,
              "Skip the required check only when a probe literally said false; otherwise run the verdict with always() && !cancelled().",
            );
          }
          const hosted = jobs[`_${base}-hosted`];
          if (!hosted || hosted["runs-on"] !== HOSTED_ONLY) {
            fail(
              "the hosted overflow work lane is missing or not hosted-only",
              `Keep _${base}-hosted on ${HOSTED_ONLY} as the first overflow work lane.`,
            );
          }
          const gcp = jobs[`_${base}-overflow-gcp-run`];
          const vm = jobs[`_${base}-overflow-gcp-vm`];
          const gcpLabels = Array.isArray(gcp?.["runs-on"]) ? gcp?.["runs-on"] : [];
          const vmLabels = Array.isArray(vm?.["runs-on"]) ? vm?.["runs-on"] : [];
          if (!gcp || !gcpLabels.includes("gcp-x64-run")) {
            fail("the Cloud Run overflow lane is missing", `Add _${base}-overflow-gcp-run on gcp-x64-run.`);
          }
          if (!vm || !vmLabels.includes("gcp-x64-vm")) {
            fail("the e2-micro overflow lane is missing", `Add _${base}-overflow-gcp-vm on gcp-x64-vm.`);
          }
          if (canonical["continue-on-error"]) {
            fail("the canonical is absorbed by continue-on-error", "The required check must be able to fail.");
          }
          const canonicalSteps = stepsOf(canonical);
          const verdict = canonicalSteps.find((step) => text(step.name) === "Verdict");
          if (!verdict || !(text(verdict.run) ?? "").includes("tools/ci_overflow_verdict.py")) {
            fail(
              "the canonical does not run tools/ci_overflow_verdict.py",
              "Keep Verdict as the required check's decision step.",
            );
          }
          const matrix = mapping(mapping(canonical.strategy)?.matrix);
          if (matrix !== null) {
            const include = matrix.include;
            const matrixKeys = Array.isArray(include)
              ? include.map((entry) => text(mapping(entry)?.key))
              : [];
            const validMatrixKeys = matrixKeys.filter((key): key is string => key !== null && key.length > 0);
            if (
              matrixKeys.length === 0 ||
              validMatrixKeys.length !== validMatrixKeys.length ||
              new Set(validMatrixKeys).size !== validMatrixKeys.length ||
              JSON.stringify([...validMatrixKeys].sort()) !== JSON.stringify([...legKeys].sort())
            ) {
              fail(
                `canonical matrix keys ${JSON.stringify(matrixKeys)} do not match probe --leg keys ${JSON.stringify(legKeys)}`,
                "Keep strategy.matrix.include[].key equal to the probe's --leg keys.",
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
            const runsOn = mapping(job)?.["runs-on"];
            const labels = Array.isArray(runsOn) ? runsOn : runsOn !== undefined ? [runsOn] : [];
            const hasHostedLabel = labels.some(
              (label) => label === HOSTED_ONLY || label === HOSTED_ALIAS,
            );
            if (id.includes("overflow-probe") || !labels.includes("self-hosted") || hasHostedLabel) {
              ctx.report.violation({
                message: `ARCH-006 .github/workflows/runner-health.yml: job ${id} is not self-hosted only (runs-on: ${JSON.stringify(runsOn ?? null)})`,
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
