# CI Image Profiles

Multi-profile Docker images for the r3dlex self-hosted CI fleet, pushed to `ghcr.io/r3dlex/`.

## Profiles

| Profile | Base | Adds |
|---------|------|------|
| `ci-base` | ubuntu:24.04 | Non-root runner, git, gh, node, pnpm, deno, uv, lefthook, trivy, biome, archgate |
| `ci-node-deno` | ci-base | TypeScript, tsx, esbuild, tsrs |
| `ci-python` | ci-base | Python 3.12, pytest, ruff, mypy |
| `ci-rust-go` | ci-base | Rust (rustup), Go, cargo-deny, golangci-lint |

## Versioning

Images use semantic versioning: `ci-<profile>-vMAJOR.MINOR.PATCH` plus `latest`.

```bash
# Compute next version
./scripts/ci-images/version.sh base patch    # -> ci-base-v0.1.1
./scripts/ci-images/version.sh base minor    # -> ci-base-v0.2.0
./scripts/ci-images/version.sh base major    # -> ci-base-v1.0.0
```

## Building locally

```bash
cd scripts/ci-images
docker build -t ci-base:local -f profiles/base/Dockerfile .
docker build -t ci-node-deno:local -f profiles/node-deno/Dockerfile .
```

## CI/CD

The `.github/workflows/ci-images.yml` workflow:
- Builds on PR (no push)
- Pushes to ghcr.io on merge to `main`
- Only rebuilds profiles with changes
- Multi-arch: linux/amd64, linux/arm64

## Pulling on fleet hosts

```bash
# One-time login (requires PAT with read:packages)
echo "$GITHUB_PAT" | docker login ghcr.io -u USERNAME --password-stdin

# Pull images
docker pull ghcr.io/r3dlex/ci-base:latest
docker pull ghcr.io/r3dlex/ci-node-deno:latest
```
