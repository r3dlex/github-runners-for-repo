/// <reference path="../rules.d.ts" />

const SEMVER = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/;

export default {
  rules: {
    "ci-base-job-contract": {
      description: "The hosted base job image must keep its root, startup, and toolchain contract (ARCH-008)",
      severity: "error",
      async check(ctx) {
        const dockerfilePath = "scripts/ci-images/job-profiles/base/Dockerfile";
        const versionPath = "scripts/ci-images/job-profiles/base/VERSION";
        let dockerfile: string | null = null;
        let version: string | null = null;
        try {
          dockerfile = await ctx.readFile(dockerfilePath);
          version = await ctx.readFile(versionPath);
        } catch {
          ctx.report.violation({
            message: "ARCH-008 requires the base job Dockerfile and VERSION.",
            file: dockerfilePath,
            fix: "Add scripts/ci-images/job-profiles/base/{Dockerfile,VERSION}.",
          });
        }
        if (dockerfile === null || version === null) return;
        if (!SEMVER.test(version.trim())) {
          ctx.report.violation({
            message: "The base job image needs a semantic VERSION.",
            file: versionPath,
            fix: "Set VERSION to MAJOR.MINOR.PATCH.",
          });
        }
        if (!/FROM ubuntu:24\.04@sha256:[0-9a-f]{64}/.test(dockerfile)) {
          ctx.report.violation({
            message: "The base job image must use the digest-pinned Ubuntu/glibc base.",
            file: dockerfilePath,
            fix: "Pin FROM ubuntu:24.04@sha256:<digest>.",
          });
        }
        if (/^USER[ \t]+root[ \t]*$/m.test(dockerfile) === false || !/test "\$\(id -u\)" -eq 0/.test(dockerfile)) {
          ctx.report.violation({
            message: "The hosted job image must explicitly run and assert root.",
            file: dockerfilePath,
            fix: "Use USER root and assert id -u equals 0.",
          });
        }
        if (!/command -v tail/.test(dockerfile)) {
          ctx.report.violation({
            message: "The base job image must provide tail for the runner keep-alive.",
            file: dockerfilePath,
            fix: "Add a final command -v tail assertion.",
          });
        }
        if (/^(ENTRYPOINT|CMD)\b/m.test(dockerfile)) {
          ctx.report.violation({
            message: "The base job image must not declare ENTRYPOINT or CMD.",
            file: dockerfilePath,
            fix: "Let the Actions runner inject tail -f /dev/null.",
          });
        }
        if (/ARG RUNNER_|CI_IMAGE_PROFILE|RUNNER_ALLOW_RUNASROOT|config\.sh|entrypoint\.sh/.test(dockerfile)) {
          ctx.report.violation({
            message: "The base job image must not contain runner registration machinery.",
            file: dockerfilePath,
            fix: "Remove runner ARGs, markers, tokens, and registration entrypoints.",
          });
        }
      },
    },
    "ci-base-job-release-and-pilot": {
      description: "Base job publication must be explicitly selected and piloted manually on hosted Linux (ARCH-008)",
      severity: "error",
      async check(ctx) {
        const selectorPath = "scripts/ci-images/PUBLISH_PROFILE";
        const workflowPath = ".github/workflows/ci-images.yml";
        const pilotPath = ".github/workflows/ci-base-job-smoke.yml";
        try {
          const selector = (await ctx.readFile(selectorPath)).trim();
          if (!/^[a-z0-9-]+$/.test(selector)) {
            ctx.report.violation({
              message: "PUBLISH_PROFILE must name exactly one profile.",
              file: selectorPath,
              fix: "Use one lowercase profile name on one line.",
            });
          }
          const build = await ctx.readFile("scripts/ci-images/build.sh");
          if (!build.includes("combined-all") || !build.includes("job-profiles/base/Dockerfile")) {
            ctx.report.violation({
              message: "build.sh must support combined validation and the independent base-job root.",
              file: "scripts/ci-images/build.sh",
              fix: "Keep combined-all and job-profiles/base/Dockerfile handling.",
            });
          }
          for (const required of ['PROFILE="${1-all}"', "profile selector must not be empty", "org.opencontainers.image.source"]) {
            if (!build.includes(required)) {
              ctx.report.violation({
                message: "build.sh must reject an empty selector and stamp the base-job source repository; missing " + required + ".",
                file: "scripts/ci-images/build.sh",
                fix: "Keep explicit empty-selector refusal and base-job source labeling.",
              });
            }
          }
          const workflow = await ctx.readFile(workflowPath);
          if (!workflow.includes("combined-all") || !workflow.includes("cat scripts/ci-images/PUBLISH_PROFILE")) {
            ctx.report.violation({
              message: "ci-images.yml must validate combined-all and publish PUBLISH_PROFILE.",
              file: workflowPath,
              fix: "Read the reviewed release selector instead of hardcoding all.",
            });
          }
          for (const required of ['if ! selector="$(cat scripts/ci-images/PUBLISH_PROFILE)"', 'if [[ -z "${selector}" ]]', "SOURCE_URL: ${{ github.server_url }}/${{ github.repository }}"]) {
            if (!workflow.includes(required)) {
              ctx.report.violation({
                message: "The publish workflow must validate its selector and source repository; missing " + required + ".",
                file: workflowPath,
                fix: "Read PUBLISH_PROFILE fail-closed and supply SOURCE_URL.",
              });
            }
          }
          const registryToolPath = "tools/check_ci_base_job_registry.py";
          const registryTestPath = "tests/test_check_ci_base_job_registry.py";
          const registryTool = await ctx.readFile(registryToolPath);
          for (const required of ["def package_errors", "def manifest_errors", "def main"]) {
            if (!registryTool.includes(required)) {
              ctx.report.violation({
                message: "The registry preflight tool is missing " + required + ".",
                file: registryToolPath,
                fix: "Keep package and manifest validation in the repository-owned tool.",
              });
            }
          }
          const registryTests = await ctx.readFile(registryTestPath);
          for (const required of [
            "def test_cli_verifies_package_and_manifest",
            "def test_public_package_fails_before_manifest",
          ]) {
            if (!registryTests.includes(required)) {
              ctx.report.violation({
                message: "The registry preflight tests are missing " + required + ".",
                file: registryTestPath,
                fix: "Keep behavioral CLI coverage for the registry contract.",
              });
            }
          }
          const pilot = await ctx.readFile(pilotPath);
          for (const required of [
            "workflow_dispatch",
            "inputs.platform",
            "default: 'ubuntu-24.04'",
            "ubuntu-24.04",
            "ubuntu-24.04-arm",
            "packages: read",
            "ci-base-job:v",
            "actions/checkout@v4",
            "needs: preflight",
            "python3 tools/check_ci_base_job_registry.py --image",
          ]) {
            if (!pilot.includes(required)) {
              ctx.report.violation({
                message: "The base job pilot is missing " + required + ".",
                file: pilotPath,
                fix: "Keep the manual hosted AMD64/ARM64 smoke contract.",
              });
            }
          }
          for (const forbidden of ["python3 -c", "gh api", "docker buildx imagetools"]) {
            if (pilot.includes(forbidden)) {
              ctx.report.violation({
                message: "Pilot checks must stay in repository-owned tools; found inline " + forbidden + ".",
                file: pilotPath,
                fix: "Invoke tools/check_ci_base_job_registry.py instead of inline registry logic.",
              });
            }
          }
          if (pilot.includes("matrix:")) {
            ctx.report.violation({
              message: "The base job pilot must run one explicitly selected platform per manual dispatch.",
              file: pilotPath,
              fix: "Use inputs.platform with an ubuntu-24.04 default instead of a two-platform matrix.",
            });
          }
          if (pilot.includes(":latest") || pilot.includes("self-hosted") || /^\s*(push|pull_request):/m.test(pilot)) {
            ctx.report.violation({
              message: "The base job pilot must be manual, hosted-only, and immutable-tag pinned.",
              file: pilotPath,
              fix: "Use workflow_dispatch, hosted labels, and a vX.Y.Z image tag.",
            });
          }
        } catch {
          ctx.report.violation({
            message: "ARCH-008 requires its release selector, workflows, and build script.",
            file: selectorPath,
            fix: "Restore the combined build, release selector, and manual pilot files.",
          });
        }
      },
    },
  },
} satisfies RuleSet;
