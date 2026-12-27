# ARCH-007: CI Image Profiles on GitHub Container Registry

## Status
Accepted

## Context
The self-hosted CI fleet needs reproducible, versioned runner images with pre-installed toolchains. Previously, images were built locally on each Colima host via `provision-colima-ci.sh`, leading to:
- Configuration drift between hosts
- Long provisioning times (full toolchain install per host)
- No versioning or rollback capability
- Duplicate build effort across fleet nodes

The Superman CI system requires specific tools (pnpm, archgate, deno, node, lefthook, trivy, biome, git, gh) that were being installed ad-hoc per job, causing `command not found` failures and slow CI runs.

## Decision
1. **Multi-profile image strategy**: Create specialized Docker images for different workload types:
   - `ci-base`: Foundation with shared Superman tooling (non-root runner, git, gh, node, pnpm, deno, uv, lefthook, trivy, biome, archgate)
   - `ci-node-deno`: Extends base with Node.js/Deno ecosystem tools
   - `ci-python`: Extends base with Python/uv tooling
   - `ci-rust-go`: Extends base with Rust/Go toolchains

2. **Registry**: GitHub Container Registry (ghcr.io) under `ghcr.io/r3dlex/`
   - Native `GITHUB_TOKEN` authentication
   - No additional secrets management
   - Integrated with GitHub Actions

3. **Versioning**: Semantic versioning (MAJOR.MINOR.PATCH) with `latest` tag
   - Tags: `ci-<profile>-vX.Y.Z`, `latest`, git SHA
   - Version bump determined by changes (major=minor=patch for initial releases)
   - First release: `0.1.0`

4. **Build pipeline**: GitHub Actions workflow (`.github/workflows/ci-images.yml`)
   - Multi-arch builds (linux/amd64, linux/arm64)
   - Path-filtered triggers (only rebuild changed profiles)
   - GitHub Actions cache for layer caching
   - PR builds without push, main branch pushes to ghcr.io

5. **Non-root contract**: All images MUST run as non-root user (uid 1001)
   - Enforced by heartbeat isolation probe
   - No `RUNNER_ALLOW_RUNASROOT` ever

## Consequences
- [OK] Reproducible builds across all fleet nodes
- [OK] Faster provisioning (pull pre-built image vs. build from scratch)
- [OK] Version rollback capability
- [OK] Reduced CI job startup time (tools pre-installed)
- [WARN] Requires `docker login ghcr.io` on each Colima host (one-time PAT setup)
- [WARN] Registry storage costs (mitigated by GitHub's included packages)
- [WARN] Image sprawl risk — mitigated by profile-based approach, not universal image

## References
- Supersedes local build approach in `scripts/provision-colima-ci.sh`
- Aligns with ARCH-003 (uv-only toolchain) for Python profile
- Supports ARCH-006 (hybrid lane overflow) by reducing fleet startup time
