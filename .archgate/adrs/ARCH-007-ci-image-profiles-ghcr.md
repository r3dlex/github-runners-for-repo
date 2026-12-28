---
id: ARCH-007
title: CI image profiles on GitHub Container Registry
domain: governance
rules: true
files: ["scripts/ci-images/**", ".github/workflows/ci-images.yml", ".archgate/adrs/ARCH-007-*", "tests/test_ci_images.py", "scripts/provision-colima-ci.sh", "scripts/colima-ci/entrypoint.sh", "tests/test_ci_images_publish.py", "tests/test_provision_colima_ci.py", "tests/test_colima_ci_entrypoint.py"]
---

# ARCH-007: CI Image Profiles on GitHub Container Registry

## Status
Accepted

## Context
The self-hosted CI fleet needs reproducible, versioned runner images with the
shared Superman toolchain pre-installed. Building the toolchain independently
on every Colima host causes configuration drift, slow provisioning, and no
rollback path. Ad-hoc job installs also produce command-not-found failures.
Mutable version tags, mutable derived-base references, and in-place container
replacement would undermine that rollback and isolation contract.

## Decision
1. Publish `base`, `node-deno`, `python`, and `rust-go` to GHCR under `ghcr.io/r3dlex/`. README records exact tools and npm 11.21.3/uv 0.14.0 lockfiles; direct archives, including pnpm/Rust, use per-architecture SHA-256 digests, and final checks assert uid 1001.
2. Treat each `VERSION` as source of truth. Publishing preflights every selected immutable `vX.Y.Z` tag before building or pushing; existing tags and unrecognized errors abort, and only confirmed not-found counts as absent. Publish `sha-<short-sha>` tags and copy exact successful manifests to `latest` after every selected build succeeds.
3. Require default-less `ARG BASE_IMAGE` in derived Dockerfiles. Pushed derived builds use immutable digest bases; derived-only `PUSH=1` requires explicit digest-pinned `BASE_IMAGE`. Derived images install the current shared entrypoint with mode 0755 as `ENTRYPOINT`.
4. Separate hosted-only validation and publishing. Read-only `pull_request`/`workflow_dispatch` validation runs separate linux/amd64 and `linux/arm64` builds without `packages: write`; only push-to-`main` publishing receives job-level `packages: write` and the multi-arch manifest.
5. Add opt-in, presence-based `PROFILE` to `scripts/provision-colima-ci.sh`: empty is rejected, unset preserves legacy behavior, and mode derives the versioned image and sole `ci-image-<profile>` selector, rejects overrides, stays x64-only, verifies the artifact, and runs by digest. Fresh-only rollout refuses existing containers/volumes even with `--recreate`, with no removal, reuse, or uncertain inspection.
6. Keep entrypoints byte-identical with exactly one matching `ci-image-*` selector. Existing `[self-hosted, Linux]` lanes and org routing stay unchanged; profile routing waits for online labeled runners. This scaffold authorizes no publication/replacement/restarts; the first merge may publish `v0.1.0`/`latest` after review.

## Consequences
- Builds are reproducible and can be rolled back to an exact version or digest.
- Immutable version tags make collisions fail closed. A partial publish cannot
  be resumed with the same `VERSION`; recovery needs a reviewed version bump or
  deliberate registry cleanup.
- `latest` moves only after all selected builds succeed, while
  `sha-<short-sha>` tags identify the source revision.
- Derived images must track an immutable base digest and the current shared
  entrypoint; a derived-only publish cannot silently consume a mutable base.
- Validation is read-only and separate from the only job that can publish.
- Shared and Colima entrypoints stay byte-identical and require exactly one
  matching profile selector; token comments acknowledge `config.sh --token` in
  the short-lived process argv.
- `PROFILE` provisioning is fresh-only and fail-closed on existing state or
  uncertain volume inspection. It is not an in-place upgrade path; manual removal
  or migration on an idle node is a separate reviewed operation.
- Profile labels do not isolate the existing `[self-hosted, Linux]` lanes,
  and no profile-specific routing is active until labeled runners are online.
- GHCR authentication is required once on each pulling host. Registry storage
  and multi-arch build time are ongoing costs.
- Live provisioning, container replacement, and restarts remain separate
  reviewed operations; this ADR alone authorizes none of them.

## References
- `scripts/ci-images/README.md`
- `scripts/ci-images/build.sh` and `scripts/ci-images/version.sh`
- `scripts/ci-images/shared/entrypoint.sh` and `scripts/colima-ci/entrypoint.sh`
- `scripts/provision-colima-ci.sh`
- `.github/workflows/ci-images.yml`
- `tests/test_ci_images.py` and `tests/test_ci_images_publish.py`
- `tests/test_provision_colima_ci.py` and `tests/test_colima_ci_entrypoint.py`
- ARCH-003 (uv-only Python toolchain)
- ARCH-006 (hybrid lanes; hosted-only release exception recorded above)
