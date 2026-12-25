/// <reference path="../rules.d.ts" />

export default {
  rules: {
    "codeowners-exists": {
      description:
        ".github/CODEOWNERS and docs/branch-protection.md must exist and be non-empty (per ARCH-002 main branch protection)",
      severity: "error",
      async check(ctx) {
        let codeowners: string | null = null;
        try {
          codeowners = await ctx.readFile(".github/CODEOWNERS");
        } catch {
          ctx.report.violation({
            message:
              "ARCH-002 requires .github/CODEOWNERS so `require_code_owner_reviews` can match a reviewer.",
            file: ".github/CODEOWNERS",
            fix: "Create .github/CODEOWNERS with at least one rule, e.g. `* @br4vesirrobin` (a user or `@org/team` handle; an organization handle matches nobody).",
          });
        }

        if (codeowners !== null) {
          // A CODEOWNERS file with no rules matches no paths — flag it.
          const hasRule = codeowners
            .split("\n")
            .some((line) => line.trim() && !line.trim().startsWith("#"));
          if (!hasRule) {
            ctx.report.violation({
              message:
                "CODEOWNERS contains no rules — every path will be uncovered. Add at least one pattern.",
              file: ".github/CODEOWNERS",
              fix: "Add a wildcard rule, e.g. `* @br4vesirrobin`.",
            });
          }
        }

        let policyDoc: string | null = null;
        try {
          policyDoc = await ctx.readFile("docs/branch-protection.md");
        } catch {
          ctx.report.violation({
            message:
              "ARCH-002 requires docs/branch-protection.md to exist and record the main branch protection payload and rollback procedure.",
            file: "docs/branch-protection.md",
            fix: "Create docs/branch-protection.md documenting the exact branch protection payload, verification commands, and rollback snippet.",
          });
          return;
        }

        if (policyDoc.trim().length === 0) {
          ctx.report.violation({
            message:
              "ARCH-002 requires docs/branch-protection.md to be non-empty.",
            file: "docs/branch-protection.md",
            fix: "Document the main branch protection policy, payload, and rollback snippet in docs/branch-protection.md.",
          });
        }
      },
    },
  },
} satisfies RuleSet;
