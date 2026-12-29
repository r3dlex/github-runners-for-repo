/// <reference path="../rules.d.ts" />

export default {
  rules: {
    "self-hosted-probe-and-gcp-overflow": {
      description:
        "Heartbeat stays self-hosted, records the x64 tooling check, and overflow rescue stays hosted-only (per ARCH-009)",
      severity: "error",
      async check(ctx) {
        const heartbeat = await ctx.readFile(".github/workflows/runner-health.yml");
        if (!heartbeat.includes("tools/check_runner_tooling.py")) {
          ctx.report.violation({
            message: "ARCH-009 runner-health.yml must run tools/check_runner_tooling.py",
            file: ".github/workflows/runner-health.yml",
            fix: "Add the linux-x64 tooling and env-presence step.",
          });
        }
        if (heartbeat.includes("ubuntu-24.04") || heartbeat.includes("overflow-probe")) {
          ctx.report.violation({
            message: "ARCH-009 runner-health.yml must stay self-hosted with no overflow probe",
            file: ".github/workflows/runner-health.yml",
            fix: "Keep every heartbeat leg on self-hosted labels only.",
          });
        }
        const dispatch = await ctx.readFile("scripts/dispatch-runner-health.sh");
        if (!dispatch.includes("workflow_dispatch") && !dispatch.includes("/dispatches")) {
          ctx.report.violation({
            message: "ARCH-009 dispatcher must call the workflow_dispatch API",
            file: "scripts/dispatch-runner-health.sh",
            fix: "POST /actions/workflows/runner-health.yml/dispatches.",
          });
        }
      },
    },
  },
} satisfies RuleSet;
