# Runner Doctor Prerequisites & Provisioning Runbook

Operational runbook for closing `superman doctor` prerequisites across self-hosted runners without introducing secrets onto runners or into CI jobs (issues #114 and #116).

**Live rollout is a separate operator action.** Merging changes to these scripts and images changes nothing on any host or container by itself: every step below that touches a live runner (Sections 2–4) is a deliberate, reviewed operator action that must be scheduled while the target runner is idle (`busy == false`).

> **Current x64 host layout:** [Current native x64 fleet](../README.md#current-native-x64-fleet) records the current host assignments. The x64 host inventory in invariant 9 and Section 4 is incomplete against that layout; Section 3's Colima x64-5..8 placement is historical. Pin and rollout material is unchanged and requires its own reviewed operator decision. This note authorizes no live-runner action.

## Invariants & Rollout Sequencing

1. **No GitHub App private key on runners or in CI.** Never copy an App `.pem` key onto a runner host, container image, or runner `.env`, and never export `SUPERMAN_APP_KEY_PATH` in CI. PR and CI jobs carry zero secrets; Superman behavior ticket 185 (brought by `r3dlex/superman#335`) marks agent-only identity checks `n/a` when `GITHUB_ACTIONS=true` and fails closed if `SUPERMAN_APP_KEY_PATH` is present.
2. **Checksum-locked pinned Deno (`SUPERMAN_DENO_BIN`).** Every runner selected for Superman CI installs Deno `2.9.9` verified by both archive SHA-256 and extracted binary SHA-256 matching `.superman/ci/tool-assets.json`, and exposes its path as `SUPERMAN_DENO_BIN` (`/usr/local/bin/deno` in the default root-owned mode; `/opt/homebrew/bin/deno` or `~/.local/bin/deno` when macOS `--user-mode` is explicitly requested — see Section 4).
3. **Reviewed, checksum-verified Archgate (`ARCHGATE_BIN`).** Every runner selected for Superman CI installs the reviewed Archgate `0.63.0` release archive — from `archgate/cli` on linux/x64 and darwin/arm64, from the org-published `r3dlex/superman` release on linux/arm64 (upstream ships no arm64 asset) — verified against the recorded archive SHA-256 (plus the extracted binary SHA-256 on linux/arm64), installed `0755` at `/usr/local/bin/archgate` (`root`-owned on the default job PATH, or in the user-owned prefix under macOS `--user-mode`), and exposed as `ARCHGATE_BIN` in the runner `.env`. A legacy user-local `~/.archgate/bin/archgate` is never deleted, but `ARCHGATE_BIN` always names the reviewed binary.
4. **Node major 26.** Linux hosts and images provision the pinned official Node `26.15.1` archive (SHA-256-verified, `NODE_VERSION` knob in `provision-host.sh`); a stale Node < 26 install on the job PATH is replaced, because `superman doctor` checks "expected major 26" (issue #116: `r3dlex-linux-x64-5` failed doctor with `v22.24.0` while the heartbeat stayed green).
5. **Verified, pinned `superman` on the CI job `PATH`.** Every selected runner installs `superman` from a full 40-character commit SHA verified against its recorded source archive SHA-256 under `/usr/local/lib/superman/superman-<commit>` with a startup-neutralized `/usr/bin/env -i` launcher at `/usr/local/bin/superman` (`root`-owned, mode `0755` in the default mode; under `<user-prefix>/lib/superman/superman-<commit>` and `<user-prefix>/bin/superman` in macOS `--user-mode`).
6. **Runner overflow precedence is unchanged.** Lanes stay ordered: self-hosted fleet first, then GitHub-hosted (`ubuntu-24.04`), then Cloud Run (`gcp-x64-run`), then `e2-micro` (`gcp-x64-vm`) as capped last resort (ARCH-006, ARCH-009).
7. **Drain before reload or recreate.** Never restart a runner service or recreate a Colima container while `busy: true`.
8. **Explicit `RUNNER_HOMES` entries fail closed.** `provision-host.sh` refuses to run (both full mode and `--doctor-prereqs-only`) when an explicit `RUNNER_HOMES` entry does not exist or is not a configured runner home (`.env`, `.path`, `.runner`, `run.sh` or `config.sh` inside) — a typo used to make the `.env` sync report success after touching zero files (#116).
9. **Heartbeat rollout sequencing.** `tools/check_runner_tooling.py` enforces `superman` and `archgate` on `PATH`, `SUPERMAN_DENO_BIN` and `ARCHGATE_BIN` presence, and `node` major 26 on the `linux-x64` heartbeat tier (while emitting a value-free warning if a legacy `SUPERMAN_APP_KEY_PATH` remains prior to ticket 185 cleanup). Roll out Sections 3–4 across all `linux-x64` containers (`r3dlex-linux-x64-5..8`) and native `linux-x64` hosts (`r3dlex-linux-x64-1..4`) before or immediately upon merging this change so `heartbeat (linux-x64)` stays green on every x64 slot; until the rollout lands, the tier reports the missing tooling honestly. The x64 host inventory in this item is incomplete; use the current-layout table above for current hosts. This item's x64 rollout instruction is not actionable for the current fleet and requires a new reviewed operator decision.

## Pinned Artifacts

| Artifact | Platform | Version / Commit | Archive SHA-256 | Binary SHA-256 |
| --- | --- | --- | --- | --- |
| Deno (`deno-aarch64-apple-darwin.zip`) | `darwin-arm64` | `2.9.9` | `09a92f9c78ae8f6215631156dd5585f038aa81f9e20d185d6f8a7dcfe925e17f` | `ae2721a7c8ab143131475fe3c28f36ac8b8a0fc0570821cb441e39e2f9e7f98d` |
| Deno (`deno-x86_64-unknown-linux-gnu.zip`) | `linux-x64` | `2.9.9` | `96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909` | `db2a5857522380eb5181819a52be76d0d2dec03145873e0da95a322bf9ebd730` |
| Deno (`deno-aarch64-unknown-linux-gnu.zip`) | `linux-arm64` | `2.9.9` | `038787cef2029b4c8260abfea17bbfd7b7af2d62e023d4d629d0006848c36df1` | `f09244447cc8b457198f4979fd1533b7ad6d65816ac5260aecbe8d1d508e12a5` |
| Archgate (`archgate-darwin-arm64.tar.gz`) | `darwin-arm64` | `0.63.0` | `96df56739d237ef80952ea6702d926e2b5462cb98708d7c7689b7057046d1310` | n/a (single-member archive digest anchors the binary) |
| Archgate (`archgate-linux-x64.tar.gz`) | `linux-x64` | `0.63.0` | `cafbb67308b06df13a03c6e5409026de9694d2092de439613d5946198fad1cd1` | n/a (single-member archive digest anchors the binary) |
| Archgate (`archgate-linux-arm64.tar.gz`, org-published) | `linux-arm64` | `0.63.0` | `df4947b90150fe5e19fc6eb636892e61ece6a0af279a485163c09577ae30d08a` | `a029e324126ae2e2635a50fb6d8715ab1e1d4b6c5f8ec070a77d6d4c080e285d` |
| Node (`node-v26.15.1-linux-x64.tar.xz`) | `linux-x64` | `26.15.1` | `382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae` | n/a (full tree, `NODE_VERSION` pin in `provision-host.sh`) |
| Node (`node-v26.15.1-linux-arm64.tar.xz`) | `linux-arm64` | `26.15.1` | `47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420` | n/a (full tree, `NODE_VERSION` pin in `provision-host.sh`) |
| Superman (`r3dlex/superman` source archive) | all (`darwin-arm64`, `linux-x64`, `linux-arm64`) | `6505e6b9400bc2c8fa5f8edb4c7deb2f7650a846` | `57cb3bf97b03ce843630b30798d4eaa4860644a05f384ed71e08aa6d05259b3f` | n/a (source launch via `SUPERMAN_DENO_BIN`) |

When Superman ticket 185 merges to `r3dlex/superman` `main`, update `SUPERMAN_COMMIT` and `superman_recorded_source_sha256` in `github_runners_for_repo/scripts/provision-host.sh` and `scripts/colima-ci/Dockerfile` in one reviewed commit before rolling out to live runners.

## 1. Pre-Rollout Inspection (Read-Only)

Capture the currently deployed `superman` path, version, Deno/Archgate binary digests, Node major, and env-key presence (never values) before modifying any host or container:

```bash
# Check idle state across all affected containers via GitHub API:
gh api --paginate 'orgs/r3dlex/actions/runners?per_page=100' \
  --jq '.runners[] | select(.name | test("^r3dlex-linux-(arm64-mini-[12]|x64-[5-8])$")) | {name, status, busy}'

# Inside the target host or container (as the runner user):
printf 'PATH=%s\n' "$PATH"
command -v superman && superman --version || echo "superman: absent"
command -v deno && deno --version || echo "deno: absent"
command -v archgate && archgate --version || echo "archgate: absent"
node --version 2>/dev/null || echo "node: absent"
# Presence-only check on runner .env (never print values):
cut -d= -f1 /home/runner/.env 2>/dev/null | grep -E 'SUPERMAN_|ARCHGATE_' || true
```

## 2. Provisioning `r3dlex-linux-arm64-mini-1` and `r3dlex-linux-arm64-mini-2` (Linux ARM64 Containers on Mac mini)

Both minis ship a minimal non-root container (`node` and `git`, no host Python, no `curl`/`unzip`/`tar` guarantees), carry the `r3dlex-linux-arm64` label, and serve `gates (linux-arm64)`. Their runner home is **`/home/runner` itself** (live job logs show `GITHUB_WORKSPACE=/home/runner/_work/<repo>/<repo>` and `RUNNER_TEMP=/home/runner/_work/_temp`), NOT `/home/runner/actions-runner` — name the real home in `RUNNER_HOMES`; since #116 the provisioning fails closed when an explicit entry does not exist or is not a configured runner home, so a wrong path is an error rather than a silent no-op.

`provision-host.sh --doctor-prereqs-only` uses `curl` or built-in Node `fetch`, plus `tar`/`unzip` or built-in Node `node:zlib` extraction fallbacks, to verify and install pinned Deno `2.9.9`, the reviewed Archgate `0.63.0` (org-published linux-arm64 archive, archive + binary SHA-256 verified), and pinned `superman`; atomically write `SUPERMAN_DENO_BIN=/usr/local/bin/deno` and `ARCHGATE_BIN=/usr/local/bin/archgate` into `/home/runner/.env` as the runner user (preserving existing `.env` permissions), strip any `SUPERMAN_APP_KEY_PATH` entry without printing values, and verify execution as the runner user under `DEFAULT_JOB_PATH`:

```bash
# 1. Confirm the mini (mini-1 container d2456fb4d751, mini-2 container 7017be7e338a)
#    is online and idle (busy == false).
# 2. Run targeted doctor-prerequisites provisioning as root inside the container:
docker exec -i -u 0 -e RUNNER_HOMES=/home/runner \
  r3dlex-linux-arm64-mini-2 \
  bash -s -- --non-interactive --doctor-prereqs-only \
  < github_runners_for_repo/scripts/provision-host.sh

# 3. While still idle, restart the container so Runner.Listener reloads .env:
docker restart r3dlex-linux-arm64-mini-2
```

Repeat the same steps for `r3dlex-linux-arm64-mini-1`. Because minimal containers may lack `xz` and `apt-get` (and Node's built-in `node:zlib` has no LZMA decoder for the official `.tar.xz` Node archive), `--doctor-prereqs-only` deliberately does not install Node; instead, on Linux it checks `node --version` on `DEFAULT_JOB_PATH` and logs `verified:` when major 26 is present or `WARN:` if `node` is absent or reports another major (if that warning fires on a mini, run the container's own update path or rebuild its image).

Note on stdin piping and container persistence:
- Piping `provision-host.sh` into `bash -s -- ... < github_runners_for_repo/scripts/provision-host.sh` leaves `BASH_SOURCE` unset under `set -u` (and sets `$0` to `bash`). Older checkouts guarded `main "$@"` with `[ "${BASH_SOURCE[0]}" = "$0" ]`, which failed with `BASH_SOURCE[0]: unbound variable` when piped over stdin. `provision-host.sh` now uses `[ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]` so stdin-piped execution runs `main "$@"` cleanly while sourcing the script in tests remains a no-op — always pipe from a checkout that includes this fix.
- `docker exec` writes `/usr/local/bin/{deno,archgate,superman}` and `/usr/local/lib/superman` into the mini's writable container layer (which persists across `docker restart`). If the container is later deleted and recreated (`docker rm` + `docker run`) rather than restarted, re-run step 2 or bake the same pinned artifacts into its image build.

## 3. Provisioning `r3dlex-linux-x64-5..8` (historical Colima x64 Containers)

> **Historical material only:** current x64-5..8 assignments are in [Current native x64 fleet](../README.md#current-native-x64-fleet). Do not execute the following Colima recreate procedure for the current fleet; a different layout requires a new reviewed operator decision.

`scripts/colima-ci/Dockerfile` installs checksum-locked Deno `2.9.9`, sets `ENV SUPERMAN_DENO_BIN=/usr/local/bin/deno` **and `ENV ARCHGATE_BIN=/usr/local/bin/archgate`** (with no `SUPERMAN_APP_KEY_PATH`), installs the SHA-256-verified x64 gate toolchain (`node` 26.15.1, `pnpm` 12.29.0, `biome` 2.6.11, `tsrs` 7.1.0-rc.4, `trivy` 0.77.0, `lefthook` 2.3.3, `archgate` 0.63.0, `python3-jsonschema`), installs pinned `superman` at `/usr/local/bin/superman`, and wraps startup with `scripts/colima-ci/colima-entrypoint.sh` so persistent `<name>-runner` volumes have any legacy `SUPERMAN_APP_KEY_PATH` scrubbed and both `SUPERMAN_DENO_BIN=/usr/local/bin/deno` and `ARCHGATE_BIN=/usr/local/bin/archgate` synced in `/home/runner/actions-runner/.env` before `run.sh` starts. The GHCR `ci-base` and `ci-base-job` profiles (`scripts/ci-images/profiles/base/Dockerfile` and `scripts/ci-images/job-profiles/base/Dockerfile`) export the same `ARCHGATE_BIN` runtime `ENV`.

On the Colima x64 host, once `r3dlex-linux-x64-5..8` are idle, rebuild and recreate the containers reusing their registered `<name>-runner` volumes (no `RUNNER_TOKEN` needed when volumes are already registered):

```bash
# Confirm r3dlex-linux-x64-5..8 report busy == false first, then:
RUNNER_START_INDEX=5 RUNNER_COUNT=4 ./scripts/provision-colima-ci.sh --recreate
```

To recreate only `r3dlex-linux-x64-8` while `5..7` are busy:

```bash
RUNNER_START_INDEX=8 RUNNER_COUNT=1 ./scripts/provision-colima-ci.sh --recreate
```

Until that idle `--recreate` rollout runs, the four containers keep serving jobs from the pre-#115 image (Node `v22.24.0`, no `archgate`, no `ARCHGATE_BIN`) — `heartbeat (linux-x64)` and `superman doctor` report those gaps, which is the signal to schedule the rollout, not a reason to bypass it.

## 4. Native Linux and macOS Runner Hosts

> **Current hosts:** use [Current native x64 fleet](../README.md#current-native-x64-fleet) for x64 assignments. The Precision-only x64 host list below is incomplete and omits `inspiron7577`; it is not a current fleet inventory. The ARM64 and macOS procedures remain subject to the live-action rule above.

On native Linux (the Precision x64 host serving `r3dlex-linux-x64-1..4`, and the Colima ARM64 VM) and macOS (`mac-arm64-primary`) hosts, invoke `uv run gh-runners provision` as `<runner-user>` (letting `provision-host.sh` escalate privileged steps via `sudo` so `uv` and Homebrew `brew` remain on `PATH` and `.venv` stays user-owned), or invoke the self-contained `provision-host.sh --doctor-prereqs-only` under `sudo` (required when `/home/<runner-user>` is mode `0750` and the operator is signed in as a separate account):

```bash
# Run as <runner-user> for full host toolchain + Deno/Superman/Archgate/Node provisioning:
RUNNER_HOMES="/home/<runner-user>/actions-runner-1 /home/<runner-user>/actions-runner-2" \
  uv run gh-runners provision

# Or targeted non-interactive Deno + Superman + Archgate provisioning directly as root:
sudo RUNNER_HOMES="/home/<runner-user>/actions-runner-1 /home/<runner-user>/actions-runner-2" \
  ./github_runners_for_repo/scripts/provision-host.sh --non-interactive --doctor-prereqs-only
```

Full-mode Linux provisioning now pins Node `26.15.1` from the official archive and replaces any Node the job PATH resolves to a major other than 26 (the archive is pre-verified in a temporary directory before replacing only `lib/node_modules/{npm,corepack}` and `include/node`, preserving third-party global packages under `/usr/local/lib/node_modules`; the pinned `/usr/local/bin/node` shadows a stale NodeSource/apt Node in `/usr/bin`). `provision-host.sh` no longer injects `~/.archgate/bin` into runner `.path` or shell rc files; on hosts provisioned before #116 whose existing `.path` or shell rc still lists `~/.archgate/bin`, remove `~/.archgate/bin/archgate` (or the stale `~/.archgate/bin` PATH entry) so `PATH`-based `archgate` lookups (such as `archgate.yml` on `linux/arm64` and the heartbeat's presence-only `which` check) resolve the reviewed `/usr/local/bin/archgate` rather than the pre-pin binary (`ARCHGATE_BIN` always points directly at `/usr/local/bin/archgate`).

Then restart idle runner services so `Runner.Listener` reloads `.env`.

### No-Sudo User/Homebrew Mode for Native macOS Runners (`--user-mode`)

On native macOS Apple Silicon runners where provisioning runs directly as the runner user **without `sudo`** — specifically M3 `r3dlex-mbp-arm64-1` / `r3dlex-mbp-arm64-2` and Mac mini `r3dlex-runner-1` / `r3dlex-runner-2` — pass the explicit opt-in `--user-mode` flag (`Darwin`-only; refused on Linux and refused when running as `root`).

In `--user-mode`, `provision-host.sh` never invokes `sudo`:

- **Prefix selection:** installs pinned Deno `2.9.9`, reviewed Archgate `0.63.0`, and pinned `superman` (using the exact same version pins and archive/binary SHA-256 verification as the default mode) into Homebrew's `/opt/homebrew/bin` (with the `superman` source tree under `/opt/homebrew/lib/superman`) when `/opt/homebrew/bin` exists (not a symlink, not world-writable), is owned by the runner/current user, and is writable by the current user, **and** `/opt/homebrew/lib` (or `/opt/homebrew` when `lib` does not yet exist) satisfies the same non-symlink, non-world-writable, user-owned, writable check; otherwise falls back to `~/.local/bin` (and `~/.local/lib/superman`).
- **Runner `.env` and `.path` updates:** atomically writes `SUPERMAN_DENO_BIN` and `ARCHGATE_BIN` pointing at those user-owned binaries into each configured runner home's `.env` (preserving existing `.env` permissions and stripping any `SUPERMAN_APP_KEY_PATH`), and ensures the selected `bin` directory is at the front of each runner home's `.path` file so jobs started by `Runner.Listener` resolve the pinned `superman`, `deno`, and `archgate`.
- **Verification:** verifies that the installed binaries and `superman` source tree are owned by the runner user (or current user), executable, not world-writable, and runnable on the user-mode job `PATH`. The default mode remains unchanged and continues to enforce root-owned `/usr/local` unless `--user-mode` is passed.

```bash
# 1. Confirm the target macOS runners (e.g. r3dlex-mbp-arm64-1/2 or r3dlex-runner-1/2)
#    are online and idle (busy == false).
# 2. Run as the macOS runner user WITHOUT sudo, naming all runner homes on that host:
RUNNER_HOMES="$HOME/actions-runner-1 $HOME/actions-runner-2" \
  ./github_runners_for_repo/scripts/provision-host.sh --user-mode --doctor-prereqs-only

# 3. While still idle, restart each launchd runner service so Runner.Listener reloads .env and .path:
(cd "$HOME/actions-runner-1" && ./svc.sh stop && ./svc.sh start)
(cd "$HOME/actions-runner-2" && ./svc.sh stop && ./svc.sh start)
```

> **Security tradeoff (`--user-mode` vs default root-owned `/usr/local`):** In `--user-mode`, `deno`, `archgate`, `superman`, and the `superman` source tree live in a directory that the runner user can write (`/opt/homebrew/bin` or `~/.local/bin`). Because directory write permissions govern `unlink(2)` and `rename(2)`, a CI job executing as that runner user could modify or replace its own tooling for subsequent jobs running under the same macOS account. In addition, because `--user-mode` promotes `/opt/homebrew/bin` or `~/.local/bin` to position `0` of each runner home's `.path` (ahead of `/usr/local/bin:/usr/bin:/bin`), a job could place executables in that directory to shadow system binaries (such as `git`, `curl`, or `ssh`) for subsequent jobs, and any other Homebrew/user-installed tools in that directory take `PATH` precedence over `/usr/local/bin` and `/usr/bin` even if the runner's `.path` had previously ordered system directories first. The immutable root-owned `/usr/local` guarantee — where non-root job code cannot overwrite host-wide binaries — holds **only** in the default mode. Use `--user-mode` only on dedicated/trusted native macOS runner accounts where `sudo` provisioning is unavailable or deliberately avoided.

## 5. Post-Rollout Verification

1. Trigger or await the 15-minute `runner-health.yml` heartbeat and confirm `tools/check_runner_tooling.py --tier linux-x64` reports `linux-x64 tooling OK (pnpm 12.29.0, node major 26, biome, tsrs, trivy, deno, superman, archgate, jsonschema, SUPERMAN_DENO_BIN, ARCHGATE_BIN present)` with zero `SUPERMAN_APP_KEY_PATH` warnings once all `linux-x64` hosts have run `provision-host.sh` / `--recreate`.
2. Re-run the affected consuming repository `gates (linux-arm64)` and `gates (linux-x64)` jobs after Superman ticket 185 is deployed and confirm `exec superman doctor` exits `0` without `SUPERMAN_APP_KEY_PATH`, and that the `ARCHGATE_BIN`-asserting suites (`test/architecture-cli.test.mjs`) pass on `r3dlex-linux-arm64-mini-1/2` as well.
