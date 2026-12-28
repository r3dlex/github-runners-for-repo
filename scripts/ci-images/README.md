# CI image profiles

Versioned, multi-arch GitHub Actions runner images for the r3dlex fleet. Sources
live here; published images live in GitHub Container Registry under
`ghcr.io/r3dlex/ci-<profile>`.

## Profiles

| Profile | Exact toolchain |
| --- | --- |
| `ci-base` | Ubuntu 24.04 (digest-pinned), non-root runner (uid 1001), actions/runner 2.338.2, git, gh 2.103.3, Node 26.15.1, pnpm 12.29.0, uv 0.14.0, Deno 2.9.9, Lefthook 2.3.3, Trivy 0.77.0, Biome 2.6.11, archgate 0.63.0 |
| `ci-node-deno` | The base plus TypeScript 5.7.2, tsx 4.19.2, and esbuild 0.24.0 from the generated `package-lock.json` (npm 11.21.3) |
| `ci-python` | The base plus Python 3.12.8, pytest 8.3.4, ruff 0.8.4, and mypy 1.13.0 from the generated `uv.lock` (uv 0.14.0) |
| `ci-rust-go` | The base plus Go 1.23.4 and Rust 1.83.0 (rustc and cargo) |

Every directly downloaded tool archive, including the direct pnpm and Rust
release archives, is pinned by version and verified against its recorded
per-architecture SHA-256 digest on linux/amd64 and `linux/arm64`. A missing or
mismatched digest fails the build. The node-deno profile installs its locked
npm dependencies with lifecycle scripts disabled, and the python profile
installs with `uv sync --locked`.

The Dockerfiles and generated lockfiles pin the exact versions listed above.
Every profile's final `RUN` asserts that the runtime uid is 1001 and that
required tools are available. No image sets `RUNNER_ALLOW_RUNASROOT`. All four
`linux/arm64` profile builds have passed locally.

## Versions and tags

Each profile's `VERSION` file is the source of truth; all four start at `0.1.0`.
The build does not query Git tags or guess a version from the registry.
`build.sh` takes the profile as its first argument (`all`, `base`, `node-deno`,
`python`, or `rust-go`); `all` is the default.

```shell
# Print the current tag
bash scripts/ci-images/version.sh base

# Calculate a bump, or update the local VERSION file for a PR
bash scripts/ci-images/version.sh base patch
bash scripts/ci-images/version.sh base patch --write
```

Published tags have distinct contracts:

- `vX.Y.Z` is immutable. Before a publishing run builds or pushes anything,
  `build.sh` preflights every selected version tag with
  `docker buildx imagetools inspect`. An existing tag aborts the run. Any
  unrecognized registry response also aborts; only an explicit, confirmed
  not-found response counts as absent. Authentication, transport, rate-limit,
  and ambiguous errors never authorize a push.
- `sha-<short-sha>` identifies the source revision and is published alongside
  the version tag.
- `latest` is copied from the exact successful versioned manifests only after
  every selected build succeeds. A failed derived build therefore cannot move
  `latest` to a partially published set.

A partial publish cannot be resumed by rerunning the same `VERSION`: the
preflight will refuse the tags that already exist. Recovery requires a reviewed
`VERSION` bump or deliberate registry cleanup. Pin `vX.Y.Z` or a digest for
reproducible fleet rollouts; `latest` is a convenience tag.

## Base images and entrypoints

Every derived Dockerfile has a required `ARG BASE_IMAGE` with no default and uses
`FROM ${BASE_IMAGE}`. Local validation can use the locally built `ci-base:local` tag or
an explicit base reference. Every pushed derived build requires an immutable
`<image>@sha256:<64 hex>` base. A derived-only `PUSH=1` run must set `BASE_IMAGE`
explicitly to that digest-pinned reference; when the base is built in the same
run, `build.sh` supplies the exact digest from the base build's metadata.

Each derived image copies the current `scripts/ci-images/shared/entrypoint.sh` to
`/home/runner/.local/bin/entrypoint.sh`, applies `chmod 0755`, and uses that path as its
`ENTRYPOINT` before the final runtime assertions. The base image installs the same
shared entrypoint at `/usr/local/bin/entrypoint.sh`.

`scripts/ci-images/shared/entrypoint.sh` and `scripts/colima-ci/entrypoint.sh` remain
byte-identical. When `CI_IMAGE_PROFILE` is set, an entrypoint requires exactly one
matching `ci-image-*` selector in `RUNNER_LABELS`. Registration tokens may be fed to
the one-shot container over stdin, but the short-lived `config.sh --token` process
necessarily receives the token in its own argv; stdin does not remove it from
that process boundary.

## Local validation

```shell
# Local --load builds accept exactly one platform; run once per platform.
PUSH=0 PLATFORMS=linux/amd64 bash scripts/ci-images/build.sh all
PUSH=0 PLATFORMS=linux/arm64 bash scripts/ci-images/build.sh all
uv run pytest tests/test_ci_images.py tests/test_ci_images_publish.py -q
uv run pytest tests/test_provision_colima_ci.py tests/test_colima_ci_entrypoint.py -q
actionlint .github/workflows/ci-images.yml
```

Local builds load the base as `ci-base:local` and pass that tag to derived profiles.
They never push and never create `latest`. A single derived profile can be validated
against an existing base by setting `BASE_IMAGE`; unlike a pushed derived-only build,
local validation does not require a digest-pinned base.

## Publishing workflow

`.github/workflows/ci-images.yml` has separate hosted-only jobs on `ubuntu-24.04`:

- `validate` runs for `pull_request` and `workflow_dispatch` with `contents: read`,
  `persist-credentials: false`, no registry login, and separate single-platform
  `linux/amd64` and `linux/arm64` builds on Buildx's `docker` driver, so derived
  profiles can resolve the locally loaded `ci-base:local` base. Validation never
  receives `packages: write`.
- `publish` runs only for pushes to `main` and uses the `docker-container`
  driver. It alone receives job-level `packages: write`, logs in to GHCR, and
  publishes the multi-arch manifest for `linux/amd64,linux/arm64`.

The workflow is intentionally outside the hybrid self-hosted/overflow lanes and
must never run on a self-hosted runner. The scaffold does not authorize image
publication by itself. After review, the first merge to `main` may publish `v0.1.0` and
`latest` for every profile through the push-only workflow. Version bumps are reviewed
source changes, not automated commits.

## Fleet pull and PROFILE rollout

A fleet host needs a one-time GHCR login with a PAT holding `read:packages`; do not
commit the PAT or put it in shell history:

```shell
docker login ghcr.io --username YOUR_GITHUB_USER
docker pull ghcr.io/r3dlex/ci-base:v0.1.0
```

`scripts/provision-colima-ci.sh` now has an opt-in, presence-based `PROFILE` knob
accepting `base`, `node-deno`, `python`, or `rust-go`. `PROFILE=""` is rejected;
leaving `PROFILE` unset preserves the legacy image build and default labels. Profile
mode derives `REGISTRY/NAMESPACE/ci-<profile>:v<VERSION>` from that profile's `VERSION`
file and derives `ci-image-<profile>` as the only `ci-image-*` selector. It rejects
`IMAGE_TAG` and `RUNNER_LABELS` overrides. This provisioner remains x64-only and pulls
the explicit linux/amd64 image.

Before creation, profile mode verifies `Config.User`, exactly one matching
`CI_IMAGE_PROFILE` entry, the OCI version label, the architecture, and exactly one
matching `RepoDigests` entry. It then registers and runs the image by its immutable
digest, not by the mutable version tag.

`PROFILE` rollout is fresh-only. Any existing target container or state volume is
refused even with `--recreate`; profile mode never executes `docker rm -f` and never
reuses volumes. Volume inspection errors fail closed unless absence is explicitly
confirmed. Manual removal or migration on an idle node is a separate reviewed
operation. Adding this knob does not authorize live runner replacement or restarts.

Existing `[self-hosted, Linux]` lanes still match every Linux runner; profile labels
do not isolate those lanes. New profile-specific workflow routing must wait until
matching labeled runners are confirmed online. This scaffold changes no org workflow
routing.
