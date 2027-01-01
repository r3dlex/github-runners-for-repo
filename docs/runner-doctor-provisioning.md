# Runner Doctor Prerequisites & Provisioning Runbook

Operational runbook for closing `superman doctor` prerequisites across self-hosted runners without introducing secrets onto runners or into CI jobs (issue #114).

## Invariants

1. **No GitHub App private key on runners or in CI.** Never copy an App `.pem` key onto a runner host, container image, or runner `.env`, and never export `SUPERMAN_APP_KEY_PATH` in CI. PR and CI jobs carry zero secrets; Superman behavior ticket 185 (brought by `r3dlex/superman#335`) marks agent-only identity checks `n/a` when `GITHUB_ACTIONS=true` and fails closed if `SUPERMAN_APP_KEY_PATH` is present.
2. **Checksum-locked pinned Deno (`SUPERMAN_DENO_BIN`).** Every runner selected for Superman CI installs Deno `2.9.9` verified by both archive SHA-256 and extracted binary SHA-256 matching `.superman/ci/tool-assets.json`, and exposes its path as `SUPERMAN_DENO_BIN` (`/usr/local/bin/deno`).
3. **Verified, pinned `superman` on the default CI job `PATH`.** Every selected runner installs `superman` from a full 40-character commit SHA verified against its recorded source archive SHA-256 under `/usr/local/lib/superman/superman-<commit>`, with a startup-neutralized `/usr/bin/env -i` launcher at `/usr/local/bin/superman` (`root`-owned, mode `0755`).
4. **Runner overflow precedence is unchanged.** Lanes stay ordered: self-hosted fleet first, then GitHub-hosted (`ubuntu-24.04`), then Cloud Run (`gcp-x64-run`), then `e2-micro` (`gcp-x64-vm`) as capped last resort (ARCH-006, ARCH-009).
5. **Drain before reload or recreate.** Never restart a runner service or recreate a Colima container while `busy: true`.

## Pinned Artifacts

| Artifact | Platform | Version / Commit | Archive SHA-256 | Binary SHA-256 |
| --- | --- | --- | --- | --- |
| Deno (`deno-aarch64-apple-darwin.zip`) | `darwin-arm64` | `2.9.9` | `09a92f9c78ae8f6215631156dd5585f038aa81f9e20d185d6f8a7dcfe925e17f` | `ae2721a7c8ab143131475fe3c28f36ac8b8a0fc0570821cb441e39e2f9e7f98d` |
| Deno (`deno-x86_64-unknown-linux-gnu.zip`) | `linux-x64` | `2.9.9` | `96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909` | `db2a5857522380eb5181819a52be76d0d2dec03145873e0da95a322bf9ebd730` |
| Deno (`deno-aarch64-unknown-linux-gnu.zip`) | `linux-arm64` | `2.9.9` | `038787cef2029b4c8260abfea17bbfd7b7af2d62e023d4d629d0006848c36df1` | `f09244447cc8b457198f4979fd1533b7ad6d65816ac5260aecbe8d1d508e12a5` |
| Superman (`r3dlex/superman` source archive) | all (`darwin-arm64`, `linux-x64`, `linux-arm64`) | `6505e6b9400bc2c8fa5f8edb4c7deb2f7650a846` | `57cb3bf97b03ce843630b30798d4eaa4860644a05f384ed71e08aa6d05259b3f` | n/a (source launch via `SUPERMAN_DENO_BIN`) |

When Superman ticket 185 merges to `r3dlex/superman` `main`, update `SUPERMAN_COMMIT` and `superman_recorded_source_sha256` in `github_runners_for_repo/scripts/provision-host.sh` and `scripts/colima-ci/Dockerfile` in one reviewed commit before rolling out to live runners.

## 1. Pre-Rollout Inspection (Read-Only)

Capture the currently deployed `superman` path, version, Deno binary digest, and env-key presence (never values) before modifying any host or container:

```bash
# Check idle state first via GitHub API
gh api 'orgs/r3dlex/actions/runners?per_page=100' \
  --jq '.runners[] | select(.name == "r3dlex-linux-arm64-mini-2" or .name == "r3dlex-linux-x64-8") | {name, status, busy}'

# Inside the target host or container (as the runner user):
printf 'PATH=%s\n' "$PATH"
command -v superman && superman --version || echo "superman: absent"
command -v deno && deno --version || echo "deno: absent"
# Presence-only check on runner .env (never print values):
cut -d= -f1 /home/runner/actions-runner/.env 2>/dev/null | grep -E '^SUPERMAN_' || true
```

## 2. Provisioning `r3dlex-linux-arm64-mini-2` (Linux ARM64 Container on Mac mini)

`r3dlex-linux-arm64-mini-2` ships a minimal non-root container (`node` and `git`, no host Python). `provision-host.sh --doctor-prereqs-only` uses `curl` or built-in Node `fetch` plus `unzip` or built-in Node `node:zlib` (`inflateRawSync`) to verify and install pinned Deno `2.9.9` and pinned `superman`, atomically write `SUPERMAN_DENO_BIN=/usr/local/bin/deno` into `/home/runner/actions-runner/.env` as the runner user, strip any `SUPERMAN_APP_KEY_PATH` entry without printing values, and verify execution as the runner user under `DEFAULT_JOB_PATH`:

```bash
# 1. Confirm r3dlex-linux-arm64-mini-2 is online and idle (busy == false).
# 2. Run targeted doctor-prerequisites provisioning as root inside the container:
RUNNER_HOMES=/home/runner/actions-runner \
  docker exec -i -u 0 -e RUNNER_HOMES=/home/runner/actions-runner \
  r3dlex-linux-arm64-mini-2 \
  bash -s -- --non-interactive --doctor-prereqs-only \
  < github_runners_for_repo/scripts/provision-host.sh

# 3. While still idle, restart the container so Runner.Listener reloads .env:
docker restart r3dlex-linux-arm64-mini-2
```

## 3. Provisioning `r3dlex-linux-x64-5..8` (`r3dlex-linux-x64-8` `superman: not found` Gap)

`scripts/colima-ci/Dockerfile` installs checksum-locked Deno `2.9.9`, sets `ENV SUPERMAN_DENO_BIN=/usr/local/bin/deno` (with no `SUPERMAN_APP_KEY_PATH`), installs the x64 gate toolchain (`node` 26.15.1, `pnpm` 12.29.0, `biome` 2.6.11, `tsrs` 7.1.0-rc.4, `trivy` 0.77.0, `lefthook` 2.3.3, `archgate` 0.63.0, `python3-jsonschema`), and installs pinned `superman` at `/usr/local/bin/superman`.

On the Colima x64 host, once `r3dlex-linux-x64-5..8` are idle, rebuild and recreate the containers reusing their registered `<name>-runner` volumes (no `RUNNER_TOKEN` needed when volumes are already registered):

```bash
# Confirm r3dlex-linux-x64-5..8 report busy == false first, then:
RUNNER_START_INDEX=5 RUNNER_COUNT=4 ./scripts/provision-colima-ci.sh --recreate
```

To recreate only `r3dlex-linux-x64-8` while `5..7` are busy:

```bash
RUNNER_START_INDEX=8 RUNNER_COUNT=1 ./scripts/provision-colima-ci.sh --recreate
```

## 4. Native Linux and macOS Runner Hosts

On native Linux (`andre-precision5570`, Colima ARM64 VM) and macOS (`mac-arm64-primary`) hosts, run `gh-runners provision` (or `provision-host.sh --doctor-prereqs-only` for a targeted Deno + `superman` update), then restart idle runner services so `Runner.Listener` reloads `.env`:

```bash
sudo RUNNER_HOMES="/home/<runner-user>/actions-runner-1 /home/<runner-user>/actions-runner-2" \
  uv run gh-runners provision --non-interactive
```

`ensure_superman_env_in_runner` writes `SUPERMAN_DENO_BIN=/usr/local/bin/deno` atomically as the runner owner and removes any legacy `SUPERMAN_APP_KEY_PATH` line without printing its value.

## 5. Post-Rollout Verification

1. Trigger or await the 15-minute `runner-health.yml` heartbeat and confirm `tools/check_runner_tooling.py --tier linux-x64` reports `linux-x64 tooling OK (pnpm 12.29.0, biome, tsrs, trivy, deno, superman, jsonschema, SUPERMAN_DENO_BIN present)` with zero `SUPERMAN_APP_KEY_PATH` warnings.
2. Re-run the affected consuming repository `gates (linux-arm64)` and `gates (linux-x64)` jobs after Superman ticket 185 is deployed and confirm `exec superman doctor` exits `0` without `SUPERMAN_APP_KEY_PATH`.
