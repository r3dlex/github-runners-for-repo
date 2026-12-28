---
id: ARCH-008
title: Combined organization base CI standard
domain: governance
rules: true
files: ["scripts/ci-images/job-profiles/**", "scripts/ci-images/PUBLISH_PROFILE", "scripts/ci-images/build.sh", "scripts/ci-images/version.sh", ".github/workflows/ci-images.yml", ".github/workflows/ci-base-job-smoke.yml", "docs/ci-standard.md", ".archgate/adrs/ARCH-008-*", "tests/test_ci_base_job.py", "tests/test_ci_images_publish.py", "tools/check_ci_base_job_registry.py", "tests/test_check_ci_base_job_registry.py"]
---

# ARCH-008: Combined Organization Base CI Standard

## Status
Proposed

## Context
ARCH-007 publishes self-hosted actions-runner images. Those images register a
runner and exec its run script; they are not GitHub Actions job-container
images. A repository that is not initialized with Superman therefore cannot
consume the pinned base toolchain on GitHub-hosted Linux runners, and the
existing runner-image contract must not be weakened to make that possible.

Superman CI profiles and ARCH-007 image profiles currently use different
vocabularies. Superman matrix display names such as ubuntu-24.04-arm can also
look like hosted labels while the actual route is self-hosted. The organization
needs one consumption contract without confusing display names, labels, image
artifacts, or queue priority.

## Decision
1. **Separate contracts.** ARCH-007 runner images stay unchanged (uid 1001, no sudo, registration entrypoint, ci-image-* selector, digest-verified fresh-only rollout). ci-base-job under job-profiles/ keeps the pinned toolchain but omits runner payload, registration, CI_IMAGE_PROFILE, ENTRYPOINT and CMD. It uses root on ephemeral hosted Ubuntu/glibc and asserts tail for tail -f /dev/null.
2. **Map consumption, not priority.** docs/ci-standard.md maps Superman legs to labels, profiles and hosted options. Future job profiles derive only from ci-base-job@sha256:<digest>. Labels and groups are matching sets; this ADR changes no routing, group, Cloud Run label or live runner.
3. **Guarantee artifacts, not capacity.** combined-all validates both families on AMD64 and ARM64. Publishing preflights immutable tags, builds multi-arch manifests and moves latest only after full success. Org policy, budget, GHCR availability and capacity remain operational gates.
4. **Control release scope.** all selects the four legacy runner profiles; job-all selects job profiles; combined-all selects both. PUBLISH_PROFILE starts as nonempty base-job. Base-job permanently publishes only version/latest with a source-repository label; runner profiles and SHA tags are unselected. Expansion needs review and VERSION bumps.
5. **Do not re-base runner images in v1.** Duplicate the toolchain once with an exact parity test. Single-sourcing needs another ADR; never derive job images from runner images or remove runner layers.
6. **Keep macOS native.** Create no macOS container artifact; native macOS CI is outside the Linux artifact guarantee.
7. **Pilot first.** Manual, non-required hosted smoke covers the image and workspace contract on ubuntu-24.04, then ubuntu-24.04-arm after policy/budget confirmation. tools/check_ci_base_job_registry.py supplies private package/repository and AMD64+arm64 evidence; image checks precede setup actions. Never use job containers on persistent self-hosted/Colima runners.

## Consequences
- Non-Superman and GitHub-hosted repositories gain a pinned, multi-arch base
  toolchain while Superman repositories keep their existing runner contract.
- The new package is private by default. Consumers need package access and
  packages: read, or reviewed explicit credentials; public visibility is an
  explicit org decision and cannot be reversed.
- One duplicated toolchain block and one additional multi-arch image add
  maintenance and publish time. Parity tests and a base-job-only initial release
  bound that cost. The existing 18m07s four-profile publish leaves limited
  headroom under the 30-minute cap. Each validation platform leg has the same cap,
  so larger selections must be timed or split.
- The ARM64 archgate archive remains SHA-256-pinned to the current org release
  in v1. Moving it to a repo-owned archive is follow-up work; source-building it
  inside every QEMU image build is rejected.
- No live runner, registry visibility, org policy, budget, or branch-protection
  change is authorized by this ADR alone.

## Compliance and Enforcement
- .archgate/adrs/ARCH-008-combined-base-ci-standard.rules.ts checks the job
  image, release selector, and manual pilot contracts.
- tests/test_ci_base_job.py checks toolchain parity, artifact invariants,
  documentation, and the hosted pilot.
- tests/test_ci_images_publish.py exercises independent root and combined
  profile selection with a fake Docker binary.
- tools/check_ci_base_job_registry.py implements the private package/repository
  and multi-arch preflight; tests/test_check_ci_base_job_registry.py covers its
  decision table and CLI wiring.

## References
- ARCH-006 (hybrid-lane overflow)
- ARCH-007 (runner image profiles on GHCR)
- docs/ci-standard.md
- scripts/ci-images/README.md
- scripts/ci-images/build.sh and version.sh
- .github/workflows/ci-images.yml and ci-base-job-smoke.yml
