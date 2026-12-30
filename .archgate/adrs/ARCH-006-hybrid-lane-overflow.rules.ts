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
const CONTROL_LABELS = ["self-hosted", "r3dlex-control"];
const NEVER_SKIPPED = "${{ !cancelled() }}";
const MIN_PROBE_TIMEOUT_MINUTES = 60;
const PROBE_ACTION = "./.github/actions/ci-queue-probe";
const VERDICT_ACTION = "./.github/actions/ci-overflow-verdict";
const PROBE_ACTION_PATH = ".github/actions/ci-queue-probe/action.yml";
const VERDICT_ACTION_PATH = ".github/actions/ci-overflow-verdict/action.yml";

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
        "Every CI workflow keeps the lane contract: a fleet probe that is never absorbed, a self-hosted primary nobody trusts, and a required check that always runs on the fleet (per ARCH-006)",
      severity: "error",
      async check(ctx) {
        const probeAction = await ctx
          .readYAML(PROBE_ACTION_PATH)
          .then((result) => mapping(result.content))
          .catch(() => null);
        const verdictAction = await ctx
          .readYAML(VERDICT_ACTION_PATH)
          .then((result) => mapping(result.content))
          .catch(() => null);
        const probeActionText = JSON.stringify(probeAction ?? {});
        const verdictActionText = JSON.stringify(verdictAction ?? {});
        const probeActionOutputs = mapping(probeAction?.outputs) ?? {};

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
          const canonicalIds = base === "test" ? ["test-311", "test-312", "test-313"] : [base];
          const canonical = jobs[canonicalIds[0]];
          if (!probe || !primary || canonicalIds.some((id) => !jobs[id])) {
            fail(
              `a lane is missing (probe ${probe ? "ok" : "MISSING"}, primary ${primary ? "ok" : "MISSING"}, canonical ${canonical ? "ok" : "MISSING"})`,
              `Restore the three lanes: ${primaryId}, ${probeId} and ${canonicalIds.join(", ")}.`,
            );
            continue;
          }

          // The probe waits on the control label so it never occupies a
          // Linux build slot. There is no hosted rescue. The probe must
          // never be absorbed.
          const probeRunsOn = probe["runs-on"];
          const probeLabels = Array.isArray(probeRunsOn) ? probeRunsOn : [probeRunsOn];
          if (JSON.stringify(probeLabels) !== JSON.stringify(CONTROL_LABELS)) {
            fail(
              `the probe runs on ${JSON.stringify(probeRunsOn)}`,
              `Set the probe's runs-on to [${CONTROL_LABELS.join(", ")}].`,
            );
          }
          if (jobs[`_${base}-overflow-rescue`]) {
            fail(
              "a hosted overflow rescue is present",
              "Do not boot a hosted rescue on the healthy path; fail closed on the fleet probe.",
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
          const probeWith = mapping(probeStep?.["with"]) ?? {};
          const probeLegs = text(probeWith.legs) ?? "";
          if (text(probeStep?.uses) !== PROBE_ACTION) {
            fail(
              "the probe does not use the local queue-probe action",
              "Use a step with id: queue and uses: " + PROBE_ACTION + "; keep its legs and watched-step inputs explicit.",
            );
          }
          if (
            !probeActionText.includes("tools/ci_queue_probe.py") ||
            !probeActionText.includes("--leg") ||
            !probeActionText.includes("--step")
          ) {
            fail(
              "the local queue-probe action does not implement the probe contract",
              "Keep tools/ci_queue_probe.py, --step and --leg in " + PROBE_ACTION_PATH + ".",
            );
          }
          const legKeys = probeLegs
            .split("\n")
            .map((line) => line.trim())
            .filter(Boolean)
            .map((line) => line.split("=", 1)[0]);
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
              const actionOutput = mapping(probeActionOutputs[key]);
              if (text(actionOutput?.value) !== expectedExpr) {
                fail(
                  "the local probe action does not expose " + key,
                  "Declare " + key + " in " + PROBE_ACTION_PATH + " with value: " + expectedExpr + ".",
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
          const watched = text(probeWith["watched-step"]) ?? undefined;
          const lastStepName = text(primarySteps[primarySteps.length - 1]?.name);
          if (watched === undefined || watched !== lastStepName) {
            fail(
              `the probe watches ${JSON.stringify(watched ?? null)} but the primary's last step is ${JSON.stringify(lastStepName)}`,
              "Point --step at the primary's LAST step and keep it last: a step after it is invisible to the probe.",
            );
          }

          // The canonical is the required check. It is skipped only when a
          // probe literally said false; otherwise it aggregates overflow lanes.
          // test.yml unrolls the matrix because GitHub rejects `matrix` in a
          // job-level `if`.
          for (const canonicalId of canonicalIds) {
            const canonicalJob = jobs[canonicalId];
            const suffix = canonicalId === base ? "" : `-${canonicalId.slice("test-".length)}`;
            const hostedId = `_${base}-hosted${suffix}`;
            const gcpId = `_${base}-overflow-gcp-run${suffix}`;
            const vmId = `_${base}-overflow-gcp-vm${suffix}`;
            const needs = canonicalJob.needs;
            const needsIds = needs === undefined ? [] : Array.isArray(needs) ? needs : [needs];
            const gcpWatchId = gcpId.replace("-overflow-gcp-run", "-overflow-gcp-watch");
            const vmWatchId = vmId.replace("-overflow-gcp-vm", "-overflow-gcp-vm-watch");
            const requiredNeeds = [primaryId, hostedId, gcpWatchId, vmWatchId];
            if (needsIds.includes(probeId) || JSON.stringify(needsIds) !== JSON.stringify(requiredNeeds)) {
              fail(
                `the canonical ${canonicalId} needs ${JSON.stringify(needs ?? null)}`,
                `The required check must need ${requiredNeeds.join(", ")} and never the probe, so it starts only after those jobs finish.`,
              );
            }
            const canonicalIf = text(canonicalJob.if) ?? "";
            if (canonicalIf !== NEVER_SKIPPED || canonicalIf.includes("matrix.")) {
              fail(
                `the canonical's job-level if is ${JSON.stringify(text(canonicalJob.if))}`,
                "Keep the required check running with if: ${{ !cancelled() }}. Do not skip it.",
              );
            }
            const canonicalRunsOn = canonicalJob["runs-on"];
            const canonicalLabels = Array.isArray(canonicalRunsOn) ? canonicalRunsOn : [canonicalRunsOn];
            if (JSON.stringify(canonicalLabels) !== JSON.stringify(PRIMARY_LABELS)) {
              fail(
                `the canonical runs on ${JSON.stringify(canonicalRunsOn)}`,
                "Run the required check on [self-hosted, Linux] so a healthy fleet path boots no hosted job.",
              );
            }
            const hosted = jobs[hostedId];
            if (!hosted || hosted["runs-on"] !== HOSTED_ONLY) {
              fail(
                "the hosted overflow work lane is missing or not hosted-only",
                `Keep ${hostedId} on ${HOSTED_ONLY} as the first overflow work lane.`,
              );
            }
            const gcp = jobs[gcpId];
            const vm = jobs[vmId];
            if (gcp && !(text(gcp.if) ?? "").includes("outputs.executed != 'true'")) {
              fail(
                `${gcpId} can rerun a real hosted failure`,
                `Gate ${gcpId} on the hosted job's executed output.`,
              );
            }
            const gcpLabels = Array.isArray(gcp?.["runs-on"]) ? gcp?.["runs-on"] : [];
            const vmLabels = Array.isArray(vm?.["runs-on"]) ? vm?.["runs-on"] : [];
            if (!gcp || !gcpLabels.includes("gcp-x64-run")) {
              fail("the Cloud Run overflow lane is missing", `Add ${gcpId} on gcp-x64-run.`);
            }
            if (!vm || !vmLabels.includes("gcp-x64-vm")) {
              fail("the e2-micro overflow lane is missing", `Add ${vmId} on gcp-x64-vm.`);
            }
            for (const watchId of [gcpWatchId, vmWatchId]) {
              const watch = jobs[watchId];
              const watchRunsOn = watch?.["runs-on"];
              const watchLabels = Array.isArray(watchRunsOn) ? watchRunsOn : [watchRunsOn];
              if (!watch || JSON.stringify(watchLabels) !== JSON.stringify(CONTROL_LABELS)) {
                fail(
                  `${watchId} runs on ${JSON.stringify(watchRunsOn ?? null)}`,
                  `Run ${watchId} on [${CONTROL_LABELS.join(", ")}] so the wait does not occupy a Linux build slot.`,
                );
              }
            }
            if (canonicalJob["continue-on-error"]) {
              fail("the canonical is absorbed by continue-on-error", "The required check must be able to fail.");
            }
            const canonicalSteps = stepsOf(canonicalJob);
            const verdict = canonicalSteps.find((step) => text(step.name) === "Verdict");
            const verdictWith = mapping(verdict?.["with"]) ?? {};
            const verdictInputs = ["primary-job", "watched-step", "hosted-job", "gcp-job", "vm-job"];
            if (
              !verdict ||
              text(verdict?.uses) !== VERDICT_ACTION ||
              !verdictActionText.includes("tools/ci_overflow_verdict.py") ||
              !verdictActionText.includes("--primary") ||
              !verdictActionText.includes("--once") ||
              verdictInputs.some((key) => !text(verdictWith[key]))
            ) {
              fail(
                "the canonical does not use the shared fail-closed verdict action",
                "Use " + VERDICT_ACTION + " with primary-job, watched-step, hosted-job, gcp-job and vm-job; keep tools/ci_overflow_verdict.py --once --primary in " + VERDICT_ACTION_PATH + ".",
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
