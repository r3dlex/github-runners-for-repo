/// <reference path="../rules.d.ts" />

const POETRY_PATTERN = /poetry/i;
const WORKFLOW_PIP_PATTERN =
  /(?:^|[^-\w])pip(?:3(?:\.\d+)?)?(?:\s+-[^\s]+)*\s+install\b|(?:^|\s)-m\s*pip(?:3(?:\.\d+)?)?(?![-\w])/;

export default {
  rules: {
    "no-poetry-references": {
      description:
        "Tracked files must not reference Poetry and workflows must not invoke pip install / -m pip (per ARCH-003 uv-only toolchain)",
      severity: "error",
      async check(ctx) {
        // The ADR's MD file itself contains the word "poetry" in its
        // Context/Decision/Examples sections. We exclude the ADRs
        // directory so the rule is self-describing without being
        // self-violating.
        const targets = ctx.scopedFiles.filter(
          (f) => !f.startsWith(".archgate/")
        );

        for (const file of targets) {
          // Skip the .archgate rule files themselves (they reference
          // poetry by name in the description).
          if (file === ".archgate/adrs/ARCH-003-uv-only-toolchain.rules.ts") {
            continue;
          }

          const matches = await ctx.grep(file, POETRY_PATTERN);
          for (const m of matches) {
            ctx.report.violation({
              message: `Tracked file references "poetry" — uv is the only Python toolchain (ARCH-003).`,
              file,
              line: m.line,
              fix: "Replace with the `uv` equivalent. See `.archgate/adrs/ARCH-003-uv-only-toolchain.md`.",
            });
          }
        }

        const workflowFiles = [
          ...new Set([
            ...(await ctx.glob(".github/workflows/*.yml")),
            ...(await ctx.glob(".github/workflows/*.yaml")),
          ]),
        ].sort();

        for (const workflowFile of workflowFiles) {
          const matches = await ctx.grep(workflowFile, WORKFLOW_PIP_PATTERN);
          for (const m of matches) {
            if (m.content.trimStart().startsWith("#")) continue;
            ctx.report.violation({
              message: `Workflow invokes pip directly ("${m.content.trim()}") — uv is the only Python toolchain (ARCH-003).`,
              file: workflowFile,
              line: m.line,
              fix: "Replace `pip install` / `python -m pip` with `astral-sh/setup-uv@v4` + `uv sync --frozen` + `uv run`, or keep the helper script stdlib-only.",
            });
          }
        }
      },
    },
  },
} satisfies RuleSet;
