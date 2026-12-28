/// <reference path="../rules.d.ts" />

const PROFILES = ["base", "node-deno", "python", "rust-go"];
const BASE_PROFILE = "base";
const BASE_REFERENCE = "FROM " + "$" + "{BASE_IMAGE}";
const SEMVER = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;

export default {
  rules: {
    "ci-image-profiles-are-versioned-and-non-root": {
      description:
        "CI image profiles must have semantic versions, pinned base references, and a non-root runtime (ARCH-007)",
      severity: "error",
      async check(ctx) {
        for (const profile of PROFILES) {
          const dockerfilePath = "scripts/ci-images/profiles/" + profile + "/Dockerfile";
          const versionPath = "scripts/ci-images/profiles/" + profile + "/VERSION";
          let dockerfile: string | null = null;
          let version: string | null = null;
          try {
            dockerfile = await ctx.readFile(dockerfilePath);
          } catch {
            ctx.report.violation({
              message: "ARCH-007 requires " + dockerfilePath + ".",
              file: dockerfilePath,
              fix: "Add the profile Dockerfile under scripts/ci-images/profiles/.",
            });
          }
          if (dockerfile === null) continue;
          try {
            version = await ctx.readFile(versionPath);
          } catch {
            ctx.report.violation({
              message: "ARCH-007 requires " + versionPath + ".",
              file: versionPath,
              fix: "Add a VERSION file containing MAJOR.MINOR.PATCH.",
            });
          }
          if (version === null) continue;
          if (!SEMVER.test(version.trim())) {
            ctx.report.violation({
              message: "CI image versions must be semantic MAJOR.MINOR.PATCH values.",
              file: versionPath,
              fix: "Set VERSION to a value such as 0.1.0.",
            });
          }
          // RUNNER_ALLOW_RUNASROOT must never be set, in either ENV form:
          // the modern `ENV KEY=value` and the legacy `ENV KEY value`.
          // Upstream actions/runner treats any non-empty value as enabling
          // root, so the key is refused wherever it appears.
          if (
            /RUNNER_ALLOW_RUNASROOT[ \t]*=/.test(dockerfile) ||
            /^[ \t]*ENV[ \t]+RUNNER_ALLOW_RUNASROOT[ \t]+\S/m.test(dockerfile)
          ) {
            ctx.report.violation({
              message: "CI images must never enable root runner execution.",
              file: dockerfilePath,
              fix: "Remove RUNNER_ALLOW_RUNASROOT and retain the non-root USER.",
            });
          }
          const users = [...dockerfile.matchAll(/^USER[ \t]+(\S+)[ \t]*$/gm)];
          const finalUser = users.length === 0 ? null : users[users.length - 1][1];
          if (finalUser === null) {
            ctx.report.violation({
              message: "The final image user must be non-root.",
              file: dockerfilePath,
              fix: "End the Dockerfile with USER runner (uid 1001).",
            });
          } else {
            const [userPart, groupPart] = finalUser.split(":");
            const isRoot = (part: string | undefined) => part === "root" || part === "0";
            if (isRoot(userPart) || isRoot(groupPart)) {
              ctx.report.violation({
                message: "The final image user must not be root (USER 0, USER 0:0 and root groups are refused).",
                file: dockerfilePath,
                fix: "End the Dockerfile with USER runner (uid 1001).",
              });
            } else if (userPart !== "runner" && userPart !== "1001") {
              ctx.report.violation({
                message: "The final image user must be runner (uid 1001).",
                file: dockerfilePath,
                fix: "End the Dockerfile with USER runner (uid 1001).",
              });
            }
          }
          if (profile === BASE_PROFILE) {
            if (!/FROM ubuntu:24\.04@sha256:[0-9a-f]{64}/.test(dockerfile)) {
              ctx.report.violation({
                message: "The foundation image must be pinned by its Ubuntu digest.",
                file: dockerfilePath,
                fix: "Pin FROM ubuntu:24.04@sha256:<digest>.",
              });
            }
            if (!/(?:useradd|adduser)[^\n]*(?:--uid|-u)[ \t=]+1001\b/.test(dockerfile)) {
              ctx.report.violation({
                message: "The foundation image must create the runtime account with uid 1001.",
                file: dockerfilePath,
                fix: "Add RUN useradd --create-home --uid 1001 --shell /bin/bash runner.",
              });
            }
          } else {
            if (!dockerfile.includes(BASE_REFERENCE)) {
              ctx.report.violation({
                message: "Derived profiles must receive an explicit BASE_IMAGE.",
                file: dockerfilePath,
                fix: "Use ARG BASE_IMAGE and " + BASE_REFERENCE + "; never use :latest.",
              });
            }
            if (/:latest\b/.test(dockerfile)) {
              ctx.report.violation({
                message: "Derived profiles must not use a mutable latest base.",
                file: dockerfilePath,
                fix: "Pin BASE_IMAGE to a semantic version or digest.",
              });
            }
          }
        }

        const buildPath = "scripts/ci-images/build.sh";
        try {
          const build = await ctx.readFile(buildPath);
          if (!build.includes("buildx imagetools create") || !build.includes(":latest")) {
            ctx.report.violation({
              message: "The publisher must copy successful versioned manifests to latest.",
              file: buildPath,
              fix: "Keep the separate imagetools latest-publishing phase.",
            });
          }
        } catch {
          ctx.report.violation({
            message: "ARCH-007 requires " + buildPath + ".",
            file: buildPath,
            fix: "Add the tested build and two-phase publish script.",
          });
        }
      },
    },
  },
} satisfies RuleSet;
