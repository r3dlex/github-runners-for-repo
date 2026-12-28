# Combined base CI standard

ARCH-008 links Superman CI profile legs and ARCH-007 image profiles without requiring Superman initialization. It defines two artifact contracts and the
routing vocabulary; it does not change live runners or queue priority.

## Profile map

| Superman leg | Self-hosted consumption | GitHub-hosted consumption |
| --- | --- | --- |
| linux-x64 | Existing fleet labels or an enrolled ARCH-007 ci-image-<profile> runner | ubuntu-24.04 with ci-base-job:vX.Y.Z as a job container |
| linux-arm64 | Existing fleet labels or an enrolled ARCH-007 ci-image-<profile> runner | ubuntu-24.04-arm with the same multi-arch ci-base-job tag |
| macos-arm64 | Native macOS runner and host provisioning | Explicit macos-15/macos-latest only for macOS-compatible work |

Runner images keep the ARCH-007 uid-1001, no-sudo, registration-entrypoint
contract. The ci-base-job image is different: root, no runner payload or
registration entrypoint, no Dockerfile ENTRYPOINT/CMD, Ubuntu/glibc, and a
build-time tail assertion. Use it only on ephemeral GitHub-hosted Linux VMs in
v1. Do not use it on persistent self-hosted runners or the containerized Colima
fleet. Future derived job profiles must pin ci-base-job by digest.

## Hosted job-container example

The package is private by default. Grant the consuming repository access to the
package and keep packages: read. If package access cannot be granted, explicit
container credentials with a reviewed read:packages secret are required instead.
Never use latest; pin vX.Y.Z or an immutable digest.

```yaml
jobs:
  test:
    runs-on: ubuntu-24.04 # use ubuntu-24.04-arm for Linux ARM64
    permissions:
      contents: read
      packages: read
    container:
      image: ghcr.io/${{ github.repository_owner }}/ci-base-job:v0.1.0
      credentials:
        username: ${{ github.actor }}
        password: ${{ secrets.GITHUB_TOKEN }}
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - run: uv run pytest
```

The runner overrides the image startup with tail -f /dev/null. The image must
therefore provide tail; an inherited Ubuntu CMD is overridden. Root is the
supported user for these ephemeral hosted containers. Non-root job containers
depend on an exact UID match with host-owned workspace and file-command mounts
and are not the v1 contract.

## Availability and routing limits

combined-all validates both artifact families on linux/amd64 and linux/arm64.
Each selected publish builds both architectures and moves latest only after all
selected builds succeed. This guarantees artifact shape, not fleet capacity,
GHCR uptime, org Actions policy, or billing headroom. Verify those operational
gates before hosted pilots or overflow. Publishing and each validation platform leg
have a 30-minute cap, so larger selections must be timed or split.

The manual pilot invokes `tools/check_ci_base_job_registry.py`, tested by
`tests/test_check_ci_base_job_registry.py`, and fails before smoke unless the Packages API
reports a private container package owned by the workflow owner and linked to
the exact workflow repository, and authenticated GHCR read-back shows
linux/amd64 and linux/arm64 manifests. Image-contract checks run before
setup-node and setup-python so they measure the image toolchain. Every base-job
release publishes only its immutable version and `latest`; runner profiles retain
their `sha-<short-sha>` tags.

runs-on labels and runner groups are matching sets, not ordered fallback lists.
Existing [self-hosted, Linux] lanes match every Linux runner, including profile
runners; ci-image-* labels do not isolate them. Superman matrix display names
are not routes: names such as bootstrap (ubuntu-24.04-arm) can execute on
self-hosted runners. Always inspect the actual runs-on labels and job runner.

The current ARCH-006 implementation provides self-hosted -> GitHub-hosted AMD64
overflow in this repository. A fleet -> Cloud Run AMD64 -> GitHub-hosted chain
is not implemented here. It requires separate gcp-control credential isolation,
stale-runner reconciliation, dedicated runner-group/workflow scoping, and an
overflow ADR. Do not add gcp-x64-run to generic primary labels as a shortcut.

macOS remains native and opt-in for Superman gates, Darwin-specific toolchain
tests, and other macOS-compatible workloads. No macOS container image or job
container is provided. Hosted macOS ARM64 is not a general Linux fallback.
