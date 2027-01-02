# AGENTS.md — GitHub Runners for Repo

## Behavior Model: Sustainable YOLO + Progressive Disclosure

### Sustainable YOLO

Agents operate autonomously with bias toward action:

- **Act first, ask only when blocked.** If the task is clear and reversible, do it. Don't ask for permission to write code, run tests, or create files.
- **Test before committing.** Every change must pass tests before being committed. Run the test suite after each meaningful change. Fix failures immediately — do not commit broken code.
- **Solve errors in-loop.** When a test fails or a command errors, diagnose and fix it in the same step. Do not defer errors to the user or leave them for "later."
- **Keep momentum.** Complete the task end-to-end. Don't stop halfway to summarize or ask "should I continue?"
- **Stay scoped.** Do what was asked. Don't refactor unrelated code, add features that weren't requested, or over-engineer.

### Progressive Disclosure

Communicate at the right level of detail:

- **Lead with outcomes.** Say what you did and what the result is. Skip preamble.
- **Details on demand.** Don't explain every line of code unless asked. The diff speaks for itself.
- **Surface blockers immediately.** If something prevents progress, say so right away with the specific error.
- **Escalate only real decisions.** Only ask the user when there's a genuine ambiguity that affects the outcome (e.g., two valid architectural approaches).

## Development Workflow

### Bootstrap (one-time, on a fresh clone)

```bash
# Install archgate globally (provides `archgate check` for pre-commit + CI)
uv tool install archgate

# Install project + dev dependencies into a uv-managed venv
uv sync

# Install the pre-commit + pre-push hooks
uvx pre-commit install --hook-type pre-commit --hook-type pre-push

# Verify all 8 hooks pass on a clean tree
uvx pre-commit run --all-files
uvx pre-commit run --hook-stage pre-push --all-files
```

### Step-by-Step Protocol

1. **Understand** — Read the relevant code before changing it.
2. **Change** — Make the minimal change that achieves the goal.
3. **Test** — Run `uv run pytest` (or the relevant test command). All tests must pass.
4. **Fix** — If tests fail, fix immediately. Do not commit until green.
5. **Commit** — Only when tests pass. Use clear, concise commit messages.
6. **Pre-commit** — `uvx pre-commit run --all-files` (+ `--hook-stage pre-push`) mirrors the 8 required CI checks locally.

### Commands

```bash
# Install dependencies
uv sync

# Run local gates (8 hooks); workflows: 12 total (10 CI + 1 heartbeat + 1 manual pilot)
uvx pre-commit run --all-files
uvx pre-commit run --hook-stage pre-push --all-files

# Or run tools directly
uv run pytest
uv run pytest --cov=github_runners_for_repo --cov-fail-under=95
uv run ruff check .
uv run ruff format .
uv run ty check github_runners_for_repo
uv run deptry .
uv run pip-audit
archgate check

# Run the CLI
uv run gh-runners --help
uv run gh-runners provision
uv run gh-runners install
uv run gh-runners configure --name <NAME>
uv run gh-runners start --service [--service-user <USER>]
uv run gh-runners stop
uv run gh-runners status
uv run gh-runners remove --name <NAME>
uv run gh-runners labels --name <NAME> [--add L1,L2] [--remove L1] [--set L1,L2]
```

### Project Structure

```
├── AGENTS.md                    # This file — agent behavior config
├── CLAUDE.md                    # Points to AGENTS.md
├── pyproject.toml               # uv project configuration (PEP 621)
├── uv.lock                      # Dependency lockfile (single source of truth)
├── .env.example                 # Environment template (committed)
├── .env                         # Actual secrets (NOT committed)
├── github_runners_for_repo/     # Python package
│   ├── __init__.py
│   ├── cli.py                   # CLI entry point (provision/install/configure/start/stop/status/labels/remove)
│   ├── config.py                # Configuration from env vars
│   ├── github_api.py            # GitHub API interactions
│   ├── runner_manager.py        # Native actions/runner binary lifecycle
│   └── scripts/
│       ├── provision-host.sh    # Idempotent host toolchain + pinned Node 26/Deno/Archgate/Superman provisioning
│       ├── cleanup-host-disk.sh # Pressure-adaptive disk reclaim routine (timer-driven)
│       └── install-disk-cleanup.sh  # Installs the routine + its two systemd units
├── scripts/                     # Container-fleet node provisioning (host-side, not shipped)
│   ├── colima-ci/Dockerfile     # Fixed NON-ROOT x64 runner image (uid 1001, digest-pinned + Deno/Superman)
│   ├── colima-ci/colima-entrypoint.sh  # Sanitizes reused runner volume .env before delegating to entrypoint.sh
│   ├── colima-ci/superman-launcher.sh  # Startup-neutralized /usr/local/bin/superman launcher for Colima x64
│   ├── colima-ci/entrypoint.sh  # Shared bin recovery, profile-selector checks, --register-only via stdin, then exec run.sh
│   ├── provision-colima-ci.sh   # Colima VM, legacy image build or fresh-only PROFILE rollout, capped containers, autostart unit
│   └── ci-images/               # Versioned GHCR image profiles and two-phase publisher
│       ├── build.sh             # Local validation and registry publishing
│       ├── version.sh           # Semantic-version reader/bump helper
│       ├── PUBLISH_PROFILE      # Reviewed push-release selection (initially base-job)
│       ├── profiles/            # Runner profiles: base, node-deno, python, rust-go
│       └── job-profiles/        # Hosted job-container roots: base
├── tools/
│   ├── check_pr_link.py         # AC-21: pr-issue-link CI script
│   ├── check_cov_threshold_drift.py  # AC-22: coverage drift guard
│   ├── check_runner_tiers.py    # Fleet heartbeat tier-starvation check
│   ├── check_runner_isolation.py  # Fleet heartbeat non-root & POSIX chmod probe
│   ├── check_ci_base_job_registry.py  # ARCH-008 private package/repository and manifest preflight
│   ├── check_runner_tooling.py  # Fleet heartbeat x64 tooling and env-presence probe (ARCH-009)
│   ├── ci_queue_probe.py        # Hybrid lanes: overflow probe (ARCH-006)
│   ├── ci_overflow_watch.py     # Hybrid lanes: queued-overflow watchdog (ARCH-009)
│   └── ci_overflow_verdict.py   # Hybrid lanes: canonical required-check verdict (ARCH-009)
├── tests/                       # Test suite
│   ├── test_cli.py            # CLI subcommand dispatch tests
│   ├── test_ci_images.py      # Image version and profile-contract tests
│   ├── test_ci_base_job.py    # Hosted job-image, release-selector, and pilot contracts
│   ├── test_ci_images_publish.py  # Immutable-tag, digest-base, and workflow publish-contract tests
│   ├── test_config.py         # Configuration loading and validation tests
│   ├── test_disk_cleanup.py     # Sandbox tests for the shell disk-cleanup routine
│   ├── test_dispatch_runner_health.py  # Sandbox tests for health dispatch, installer, and x64 labels
│   ├── test_github_api.py     # GitHub API interaction tests
│   ├── test_runner_manager.py # Native actions/runner binary lifecycle tests
│   ├── test_check_pr_link.py  # AC-5 and AC-21 pr-issue-link behavior tests
│   ├── test_check_cov_threshold_drift.py  # AC-22 coverage threshold drift guard tests
│   ├── test_check_runner_tiers.py  # Fleet heartbeat tier-starvation check tests
│   ├── test_check_runner_isolation.py  # Fleet heartbeat non-root and POSIX chmod probe tests
│   ├── test_check_runner_tooling.py  # linux-x64 heartbeat tooling and env-presence tests (ARCH-009)
│   ├── test_check_ci_base_job_registry.py  # ARCH-008 registry preflight decision table
│   ├── test_colima_ci_entrypoint.py  # Sandbox tests for the container fleet entrypoint
│   ├── test_provision_colima_ci.py   # Sandbox tests for host-side Colima fleet provisioning
│   ├── test_provision_gh.py     # Sandbox tests for pinned gh install & runner-user check
│   ├── test_provision_path.py   # Sandbox tests for atomic runner .path updates
│   ├── test_provision_pnpm.py   # Sandbox tests for pinned pnpm provisioning
│   ├── test_provision_superman_deno.py  # Sandbox & parity tests for pinned Deno (SUPERMAN_DENO_BIN) and superman
│   ├── test_provision_archgate_node.py  # Sandbox & parity tests for reviewed Archgate (ARCHGATE_BIN) and pinned Node 26
│   ├── test_provision_user_mode.py  # Sandbox tests for macOS --user-mode provisioning and stdin piping
│   ├── test_ci_queue_probe.py   # The overflow probe's decision table
│   ├── test_ci_overflow_verdict.py  # Canonical required-check verdict decision table (ARCH-009)
│   ├── test_ci_overflow_watch.py  # Overflow queue watchdog decision tests (ARCH-009)
│   └── test_workflow_overflow.py  # Hybrid-lane workflow contracts + composite-action argv/fail-closed tests
├── specs/                       # Documentation
│   ├── architecture.md
│   └── PIPELINES.md
├── .archgate/
│   ├── adrs/                    # ADR markdown + companion .rules.ts
│   └── rules.d.ts               # archgate rule type definitions
├── .github/
│   ├── workflows/               # 12 workflows (10 CI + 1 heartbeat + 1 manual pilot)
│   ├── CODEOWNERS
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── ISSUE_TEMPLATE/          # bug.md + feature.md
├── .gitleaks.toml               # AC-19: secrets-scan baseline
├── .pre-commit-config.yaml      # AC-14: 8 local hooks
├── docs/
│   ├── branch-protection.md     # AC-1: policy + audit log
│   ├── ci-standard.md           # ARCH-008: combined base CI standard
│   └── runner-doctor-provisioning.md  # Issue #114: pinned Deno + superman runner runbook
└── .omc/                        # OMC artifacts (plans, specs, wiki, drafts, research)
```

### Environment Variables

See `.env.example` for the full list. Key variables:

- `GITHUB_ACCESS_TOKEN` — PAT with `repo` and (for org-level) `admin:org` scopes
- `GITHUB_ORG` — Target org slug for org-level runners (mutually exclusive with `GITHUB_REPOSITORY`)
- `GITHUB_REPOSITORY` — Target repo in `owner/repo` format (mutually exclusive with `GITHUB_ORG`)
- `RUNNER_LABELS` — Default `--labels` for `configure` (comma-separated)
- `RUNNER_GROUP` — Default `--runner-group` for `configure` (org-level only)

### Architecture

The CLI is a thin wrapper around the official `actions/runner` binary. Each
runner lives in its own directory; the CLI is invoked once per directory to
manage that single instance. To run N runners, create N directories and run
the CLI in each. There is no Docker, no custom runner agent, and no
`actions/runner-images` indirection.

A self-hosted host needs the same toolchain a GitHub-hosted runner ships
with (Node/npm, pipx, gh); a bare host (fresh Colima VM, clean macOS box)
does not have it, and jobs that call `npm`/`node`/`gh` fail with
`command not found`, silently falling back to the GitHub-hosted leg.
`gh-runners provision`
runs the bundled idempotent `scripts/provision-host.sh` to close that gap
once per host. This is the permanent home of that lesson — do not delete
it; if a host rebuild loses the toolchain, re-running `provision` restores
it.

`provision` is normally run **as root** (the toolchain goes to `/usr/local`
and the npm prefix in the runner user's home has to be chowned). Run as
the runner user instead and
every privileged step escalates with `sudo`, interactively by default so a
watched invocation can answer the password prompt;
`gh-runners provision --non-interactive` uses `sudo -n` instead, where a
missing password fails the provisioning rather than hanging on a prompt.
On Linux the provisioning ends with a check that the **runner user** can
really run `gh` under the default job `PATH`; on macOS the equivalent
check is that Homebrew's `gh` is on the runner's `.path` file. The runner
user is the owner of the runner home, named by the `RUNNER_HOMES` knob
with **absolute paths** (same knob as `install-disk-cleanup.sh`) — never
a hardcoded name, and never taken from the invoking user's `$HOME` alone:
provisioning runs as root and root's home holds no runner directory. A
runner home under the invoking account's own home is found as well,
and on Linux the homes one level below `/home` are scanned (`/Users` on
macOS). `RUNNER_HOME_PARENTS` overrides that scan; an explicitly empty
value scans nothing. Every runner home on the host is checked,
and a runner home owned by root is skipped: root is not a runner user,
and a check that ran as root would prove nothing. Without a runner home
other than a root-owned one the provisioning says so loudly and checks
the install the other way round — the binary has to be executable by
every user on the host — rather than verifying the invoking user, which
would pass for a `gh` the runner user cannot execute.

**The runner homes are enumerated ONCE, and the list is absolute.**
`runner_home_dirs` is the single enumeration: the knob, the glob under
`$HOME` and the home-parent scan. A knob entry that is not absolute is
resolved against the current working directory, the way the other two
scripts in this repository resolve it — the provisioning **switches
users**, and the switched command starts in the **target's** home, so a
relative path would name a different file there than it names here. Every
consumer (the `.path` file update, the runner-user lookup, the Homebrew
check) goes through that one function, so the knob and the enumeration
cannot disagree about which file a runner home names.

**The runner-user check fails the install when it cannot run.** A host
whose runner user cannot be switched to has verified nothing, and
reporting success for an unverified install is the exact failure the
check exists for. The check runs `gh` **by name** under the default job
`PATH` — not the absolute path, because a binary that is not on the job
`PATH` is a binary the jobs never find — and the `gh` that `PATH`
resolves has to be the one that was installed. The fallback is not a
skip: with no runner user the property is **proved** for every user on
the host (the binary has to be executable by all of them, and the dir
that holds it traversable by all of them), and with a runner user but
no way to switch to it the install **fails**.

**Switching without sudo presents the target identity and a clean
environment.** A root host without sudo switches with setpriv, runuser
or su, and none of them gives the command what sudo's `env_reset` does:
setpriv keeps the whole invoking environment (HOME=/root included), and
runuser/su fix HOME and SHELL but keep the rest — and `gh` reads
`GH_CONFIG_DIR` and `XDG_CONFIG_HOME` before HOME, so a leaked root path
fails the check with Permission denied (#40). `as_user` therefore runs
the command under `env -i` with an allowlist: PATH, USER, LOGNAME, HOME
from passwd (`getent` first, so SSSD names like `user@domain` keep
their home), SHELL where `getent` can read it (not on macOS), LANG,
LC_*, TERM, and the proxy and CA settings (`http_proxy`, `https_proxy`,
`no_proxy`, `all_proxy` in both cases, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`CURL_CA_BUNDLE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`). The
proxy and CA settings carry no identity, and the tool installs that
download through `as_user` fail without them behind a proxy or a
private CA. The command starts in the target's home or `/`, never the
invoker's working directory: an unset HOME does not make Go programs
fall back to passwd, and go-gh would then read a relative
`.config/gh`. Do not pass the rest of the invoker's environment
through.

**The GitHub CLI release is pinned, and the pin is the anchor.**
`GH_VERSION=latest` is **refused**: a release that is named at install
time has no recorded digest, and the upstream checksum file is not an
alternative — it arrives from the same origin as the tarball, so it
cannot vouch for it. The digest recorded in `gh_expected_sha256` is the
only trust anchor, and a release without one is not installed. The
install path is also checked against the default job `PATH` **before**
anything is downloaded: a gh outside the PATH a job gets is a gh no job
can find, and there is no point fetching a release that lands where
nothing looks for it.

The GitHub CLI is a **host-wide** binary: `/usr/local/bin/gh` belongs to
root, and so does the directory that holds it. `unlink(2)` and
`rename(2)` are governed by the write permission on the **containing
directory**, not by the ownership or the mode of the file, so a
root-owned `gh` inside a runner-writable `/usr/local/bin` can still be
deleted and replaced by the runner user — and the runner user runs
arbitrary pull-request code. The provisioning therefore keeps the npm
prefix in the runner user's own home (`$TOOL_HOME/.npm`, the passwd home,
not the invoking `$HOME`), never in a prefix
shared with the host binaries, and it verifies that the directory of
`GH_INSTALL_PATH` is root-owned and neither group nor other writable.
Do not weaken that check: it is the difference between a host-wide `gh`
and a `gh` any job on the host can replace.

**The directory that holds the gh is verified, not taken over.** The
provisioning checks it (root-owned, not group or other writable) and
refuses it otherwise; it never chowns it and never chmods it. The mode
of a host-wide directory is not the provisioning's to decide, and
`/usr/local/bin` holds every host-wide binary on the host. A directory
that the provisioning **creates** is created `0755` — the host's umask
would otherwise hand out a group-writable dir that the check refuses —
and a directory that is already there is left exactly as it is. The
check runs **before** the binary is staged into the dir, because a check
after the fact is worth nothing: a dir that was replaced between the
check and the install is exactly the race the check exists to close. The
repair is **binary-only** — the mode and the owner of the `gh` itself
are set on every path, root-owned and world executable, never owned by
the user that runs the provisioning.

The flow for one runner:

0. `gh-runners provision` — one-time per host; installs the toolchain
   (pinned official Node `26.15.1`/npm archive on Linux or Homebrew on
   macOS, npm global prefix repointed to a user-writable dir on Linux,
   pnpm, pip + pipx, the GitHub CLI — the pinned release on Linux,
   Homebrew on macOS — plus checksum-locked Deno `2.9.9` exposed via
   `SUPERMAN_DENO_BIN` in each runner's `.env`, the reviewed Archgate
   `0.63.0` release binary at `/usr/local/bin/archgate` exposed via
   `ARCHGATE_BIN` in each runner's `.env`, and the pinned
   startup-neutralized `superman` launcher on `/usr/local/bin/superman`;
   `--doctor-prereqs-only` on `provision-host.sh` runs the Deno +
   Archgate + `superman` slice for minimal container runners, and strips
   any `SUPERMAN_APP_KEY_PATH` because CI jobs carry no secrets).
1. `gh-runners install` — downloads and extracts the official
   `actions-runner-<os>-<arch>-<ver>.tar.gz` from the GitHub release into
   a target directory.
2. `gh-runners configure` — fetches a JIT registration token from the
   GitHub API, then invokes the binary's own `config.sh` with the
   resolved `--url`, `--labels`, and `--runnergroup`.
3. `gh-runners start` — runs `run.sh` in the foreground, or
   `svc.sh install && svc.sh start` with `--service` (launchd on macOS,
   systemd on Linux).
4. `gh-runners stop` — runs `svc.sh stop && svc.sh uninstall` for
   service-mode runners.
5. `gh-runners status` / `gh-runners labels` / `gh-runners remove` — query and
   mutate the runner list and custom labels at the configured scope via the
   GitHub API.

Both `gh-runners configure` and `gh-runners start` reject any non-empty
`RUNNER_ALLOW_RUNASROOT` (matching upstream `actions/runner`, which treats any
non-empty string including `"0"` or `"false"` as enabling root) and refuse root
execution (`euid == 0`) — except Linux `gh-runners start --service`, where
`svc.sh install` requires root to write the systemd unit and therefore requires
a verified non-root service user (`--service-user`, `SUDO_USER`, or the
non-root owner of `--target-dir`) passed explicitly to `svc.sh install <user>`.

See `specs/architecture.md` for more details.

## TypeScript runtime for archgate

archgate v0.43.0 ships a bundled TypeScript runtime (bun + node), so the
`archgate` GH Actions job does not need a separate `actions/setup-node@v4`
step. The commit message that first introduced `.github/workflows/archgate.yml`
contains the marker `[archgate-runtime: bundled]` and the workflow file
itself carries the same comment (`# archgate-runtime: bundled`). If
archgate's runtime story changes (e.g., a future major version drops the
bundled runtime), update both this section and the workflow comment, and
add `actions/setup-node@v4` to the workflow.

## archgate on Linux/ARM64

The upstream archgate project ships release binaries only for
`darwin/arm64`, `linux/x64`, and `win32/x64` — there is no
`linux/arm64` build. The self-hosted Linux runners (`r3dlex-runner-3`
and `r3dlex-runner-4` on the Colima VM) are `aarch64`, so the official
install script (`https://cli.archgate.dev/install-unix`) and the npm
shim both hard-reject that platform.

`scripts/provision-host.sh` works around this by installing the
**org-published, checksum-verified linux/arm64 release** instead of
building from source:

1. Download `archgate-linux-arm64.tar.gz` for the pinned
   `ARCHGATE_VERSION` (default `v0.63.0`) from
   `https://github.com/r3dlex/superman/releases/download/archgate-v<version>-linux-arm64/`.
2. Verify the archive SHA-256 AND the extracted binary SHA-256 (both
   recorded in `archgate_expected_sha256` / `archgate_binary_sha256`,
   matching `.superman/ci/tool-assets.json`).
3. Install root-owned `0755` to `/usr/local/bin/archgate` (staged +
   renamed, on the default job PATH) and record
   `ARCHGATE_BIN=/usr/local/bin/archgate` in each runner home's `.env`.

The same pinned-release flow (archive SHA-256, upstream
`archgate/cli` archives) covers linux/x64 and darwin/arm64, so every
platform installs the reviewed `0.63.0` binary the same way (#116); the
download uses `curl` with a Node `fetch` fallback and the tar.gz
extraction uses `tar` with a Node `node:zlib` fallback, so the minimal
Node-only `arm64-mini-*` containers work too. `~/.archgate/bin` is no
longer added to runner `.path` or shell rc files; a legacy user-local
`~/.archgate/bin/archgate` from the pre-pin build is never deleted by the
script, and `ARCHGATE_BIN` always names the reviewed host-wide binary.

The `.github/workflows/archgate.yml` workflow skips the
`archgate/setup-action@v1` step on linux/arm64 (it would fail) and runs
`archgate check` directly using `/usr/local/bin/archgate` on the default
job `PATH`. On every other platform (macOS, linux/x64) the setup-action
still downloads the upstream release binary, so behavior there is
unchanged.

**The `.path` file is written atomically, and as the runner's owner.**
`provision-host.sh` used to write the file with a plain
`printf ... > "$path_file"`, which truncates the live file in place: the
runner reads that file when it starts a job, so a job that starts in that
window gets a truncated or empty PATH and loses uv and bun. The
file is now written to a temporary file in the same directory and renamed
into place (`rename(2)` within a directory is atomic), and the write runs
**as the owner of the runner home** so the runner is never left with a
root-owned `.path` file it cannot rewrite itself. The enumeration of the
runner homes can reach homes owned by **other users** — the Linux fleet's
runners live in the guest user's home while the provision runs as root —
and the entries written into such a home are derived from that home's own
owner, so they point at the tools the user the runner runs as actually has.
The membership test is an explicit **fixed-string** comparison
(`grep -F` over the colon-folded stream) with no pattern semantics at
all, so a directory whose name contains `.`, `*` or `[` is never mistaken
for one that is already there.

## Runner host disk management

The self-hosted Linux runners (`r3dlex-runner-3` and `r3dlex-runner-4`) live
in a Colima VM with a 19G root filesystem and a 98G data disk at
`/mnt/lima-colima`. The root is the bottleneck: it carries the OS, the
toolchain, the runner binaries and every package cache. When it filled, both
runners went offline and jobs wedged in post-cleanup.

Two mitigations are in place, and both are tracked here:

1. **The runner `_work` directory is bind-mounted onto the data disk**
   (`/dev/vdb1` → `<runner-home>/actions-runner-linux{,-2}/_work`). The 98G
   disk sat nearly empty while the 19G root filled.
2. **`github_runners_for_repo/scripts/cleanup-host-disk.sh` runs every 15
   minutes**, driven by `runner-disk-cleanup.timer` and installed by
   `github_runners_for_repo/scripts/install-disk-cleanup.sh`. The timer is a
   fixed heartbeat; the work is pressure-adaptive — below `WATCH_PCT` (60%)
   nothing is swept, and above it the routine escalates through tiers that
   halve the age thresholds and, at the top tier, prune everything that is
   older than the age floor and not in use. Each pass re-measures the disk
   and escalates one tier if it is still over `TARGET_PCT`. The root
   filesystem and the data disk are scored, tiered and escalated
   SEPARATELY: a full root filesystem must never make the sweep more
   aggressive with the data disk that holds the checkouts.

**The safety model has three independent rules, and each one guards a
different way a live job can be harmed.**

1. **The age floor.** The runner writes into an active job's checkout
   continuously, so a live job's directory is never stale by mtime. The
   floor is never zero — the top tier prunes what is older than one hour
   (one day for the daily caches), not everything it can reach. A zero
   window would make every path look stale (`find -newermt "-0 days"`
   matches nothing) and delete live jobs' checkouts. **Do not shorten the
   age thresholds below an hour.**
2. **The liveness scan.** On Linux the routine reads the working directory,
   the open files, the mapped files and the **executable** of *every* live
   process straight out of `/proc` (it falls back to `lsof` elsewhere) and
   treats every path under a watched root as in use. `actions/runner` never
   changes its own working directory — it sets the child's — so the process
   that holds a checkout is the child it spawned (`node`, `git`, `bash`).
   Filtering on the runner's command line protects nothing. A process whose
   working directory is a checkout's *direct parent* holds every checkout
   below it and protects them all; the check stops at one level, because the
   runner's own process holds the runner home and walking further up would
   disable the sweep entirely.

3. **The executable image.** `/proc/<pid>/exe` is a magic symlink: it names
   the binary the process is *running*, and the kernel keeps no descriptor
   for it — so it is in neither the working directory nor the descriptor
   list. The installed toolchain trees are therefore checked against that
   set separately, and a tree that a live process is executing is never
   removed. The check does not depend on the tree's mtime. On macOS there
   is no `/proc`, and the `lsof` fallback asks for the file **type** as
   well as the name: the text segment of the running binary is reported
   with the type `txt`, which is the same information `/proc/<pid>/exe`
   and `/proc/<pid>/maps` carry on Linux.

   The **second line of defence** is the access time of the interpreter:
   a tree whose interpreter was run in the last 24 hours is not reclaimed
   either, even when no process is running it any more. The mtime is the
   sweep's staleness signal and it says nothing about use — a toolchain
   that a job uses every day was installed months ago and is exactly what
   the sweep deletes. The window is short on purpose (`TOOLCHAIN_RECENT_HOURS`,
   default 24): a long one would protect every tree that is used at all,
   and the sweep would silently stop reclaiming what it exists to reclaim.
   The signal is only ever **additive** — it protects a tree, it never
   condemns one — and it is a coarse one: `relatime` bumps the access
   time at most once a day, and macOS does not update it for reads at all.

The in-use set is re-collected at the top of every pass **and immediately
before every destructive step inside the watched roots**, so a job that
starts while an earlier pass is running is protected by the next one. The
paths outside the watched roots — the apt package index and the crash
dumps — are guarded by their own activity check instead: the index is
dropped only while no package manager is running, the crash dumps only
while no coredump is being written. The scan therefore runs once per
candidate, and it has to stay cheap: it reads the whole host with one
`ls -l` per directory of descriptors instead of a `readlink` fork per
descriptor (~490 ms per scan on the fleet host, which is minutes of lock
time per pass). The two collectors have to return the same set of paths;
the sandbox test compares them on every Linux run.

**A few paths are never swept, whatever their age:** `_work/_update` (the
runner's self-update staging area — deleting it mid-update aborts the copy
and can leave a runner that cannot start), `_work/_tool`, `_work/_actions`
and `_work/_temp` (the runner's own bookkeeping, swept by their own age
windows), `_diag/*.log` (the worker logs are the evidence for the
"assigned, zero steps" signature, so they keep a minimum age at every
tier), and `~/.cache/ms-playwright` (the Playwright browsers — the E2E
leg needs the exact binaries that were downloaded, and re-downloading them
costs ~929 MB and a network round trip). A freshly downloaded update
archive in the runner home is kept too: deleting it aborts the update it
belongs to.

**The shared home is swept in two classes, and they are not the same.**
The *download caches* (pip, uv, npm, bun, pre-commit, the cargo registry,
the rustup downloads, the protobuf download cache, and everything else
cold under `~/.cache`) are pure downloads: a miss costs one fetch, so
they get the short window (`BASE_CACHE_DAYS`, default 3 days). The
*installed toolchain trees* (`~/.local/share/uv/python/cpython-*`, the
mise installs, `~/.rustup/toolchains/*`, `~/.proto/tools/*/*`, and the
poetry virtualenvs under `~/.cache/pypoetry/virtualenvs`) are installed
state: a miss costs a re-download of the whole toolchain, so they get
their own, much longer window (`BASE_TOOLCHAIN_DAYS`, default 30 days) and
are only reclaimed from the **elevated tier up**. The tier logic scales
that window like every other one — 15 days at the elevated tier, the
one-unit floor at the critical tier, where the disk has to reclaim
something. The user's `site-packages` is deliberately never swept — the
`~/.local/bin` shims are installed into it.

**A tree is classified by what a miss costs, not by where it lives.**
Two trees used to be classified wrongly, in both directions, and the
routine reported green while it got both wrong:

- `~/.proto/tools/<language>/<version>` holds the **installed** proto
  toolchains (go, node, pnpm, python). Only `~/.proto/cache` — the
  download cache — was swept, so the installed ones grew without bound
  (1.4 GB on the host that runs this repo's own tooling). They are
  installed state and get the toolchain window. proto ships a
  `proto clean` command that does the same thing, and its shims
  re-install a tool that is missing, so a reclaimed tree costs a
  re-install and not a broken job.
- `~/.cache/pypoetry/virtualenvs` holds the **installed** virtualenvs.
  They live under a download cache, so the generic `~/.cache` sweep took
  them with the three-day download window, and the next job that used
  the project had to resolve and install every dependency again. The
  poetry tree is now swept one directory at a time: the downloads around
  the virtualenvs keep the short window, the virtualenvs get the
  toolchain window.

**The docker prune is not tier-gated, on purpose.** Docker's storage is
neither the checkout disk nor the root filesystem's caches, so neither
tier's rules apply to it. What keeps the prune safe is its **scope** —
dangling objects only, and only the ones older than `DOCKER_AGE` — and
not a tier. The routine used to take the data tier as a second argument
and never read it, while the comment promised a gate that was not there.

**Every owner home is swept, not just the first one.** `RUNNER_HOMES` takes
a list, and the owner home of every entry — the directory above each
runner home, which is the home of the user the runner runs as — is swept.
A host with two runner homes owned by two different users has two owner
homes; sweeping only the first one left the second user's toolchains
growing without bound while the routine reported green. The runner homes
themselves are made absolute before use: a relative one would make every
path derived from it relative as well, and the sweep would then delete
paths relative to the unit's working directory (`/`).

**Docker is pruned, and only within limits:** dangling
images and dangling build cache only, never a tagged image, and never a
stopped container. The Docker daemon on the runner host also serves the
user's own long-lived containers, and their state is not the routine's to
destroy. `docker builder prune -a` (the whole unused build cache, ~12 GB
on the fleet host) is **not** used — the build cache is pruned dangling
only, at every tier.

**A broken interpreter is repaired on every sweep, at every tier.**
`uv` inspects its managed CPython interpreters when it resolves one for a
job; a tree whose interpreter lost its execute bit (mode `0444` instead of
`0755`) makes that inspection fail with `Permission denied (os error 13)`
and breaks CI on the fleet even though the interpreter itself is intact.
That is not a disk-pressure problem, so the repair is **not** gated on the
pressure tiers — it runs on the tier-0 tick too, restores `0755` (the mode
`uv` itself installs, so the tree stays consistent with its siblings), and
is idempotent. **Do not move it behind the tier gate.** The repair covers
**every owner home** — the owner of every runner home AND the owner home
named with `HOME_DIR` — because the sweep reclaims the toolchains of all
of them: an owner home whose interpreters are never repaired is a host
whose uv keeps failing while the routine reports green.

**The routine takes an exclusive `flock` on
`/run/runner-disk-cleanup.lock`.** The weekly `runner-cleanup.service` on
the VM prunes `_work` as well and has no in-use guard of its own, so
**both units must take the same lock** — systemd serialises a unit
against itself, never against a differently named one. The weekly unit
lives outside this repository; the lock file is the contract between the
two. The two units take the lock in different ways, **on purpose**: the
routine takes the lock **itself**, so the 15-minute
`runner-disk-cleanup.timer` unit deliberately carries **no outer
`/usr/bin/flock`** (a unit that locks a lock it already holds deadlocks
the timer against itself). The weekly `runner-cleanup.service` runs a
script that takes no lock of its own, so **it must keep its
`flock -w 300` wrapper**. Do not "fix" one unit to look like the other.

**The action watermark has to go with its version directory.** The runner
marks a downloaded action with a sibling file
(`_work/_actions/<owner>/<repo>/v1.completed` beside `.../v1/`). A sweep
that only removes directories leaves the watermark behind, and
`actions/checkout` then skips the download with the manifest missing — a
failure that never heals, because nothing else removes the watermark. The
routine therefore deletes a watermark exactly when its version directory is
gone.

The host copy lives at `/usr/local/bin/runner-disk-cleanup.sh` on the VM and
is the one proven under real disk pressure. `cleanup-host-disk.sh` in this
repository is the portable, repo-tracked copy: the same logic with the
host-specific paths parameterised (`RUNNER_HOMES`, `HOME_DIR`, `DATA_MOUNT`,
`TMP_DIR`, `LOCK_FILE`) so it also runs on the macOS runners and in CI.
**Keep the two in sync** — when the host copy changes, port the change
here, and the other way round. The repo copy is what the installer writes
to the host, so it must never be *less* safe than the copy already on the
host: a regression here is a regression on the live runners.

The installer is idempotent and **must never stop the `actions.runner.*`
services**: a routine install takes no runner offline. It refuses to
overwrite a host copy of the routine that differs from the repository copy
unless `--force` is passed, and backs the old copy up to
`runner-disk-cleanup.sh.bak` when it does. It updates each runner's
`.path` file the same way `provision-host.sh` does — atomically (write to
a temporary file, then rename) and as the runner user, so the runner never
reads a half-written or root-owned path file. The install directory is
added exactly once: the membership test is an explicit **fixed-string**
comparison (`grep -F` over the colon-folded stream), so it carries no
pattern semantics at all — a directory called `runner[1]` is never
mistaken for the different directory `runner1` — and it is checked per
PATH *fragment* over a colon-wrapped stream so that a fragment at either
end of the file is still delimited.

**The installer's defaults point at the LIVE fleet, and it fails closed
when a run would mix them.** The routine goes to `/usr/local/bin`, the
unit files go to `/etc/systemd/system` and the runner homes are the two
Colima runners. A verification that overrides `INSTALL_PATH` but not
`RUNNER_HOMES` used to write the verification's install directory into
the **live** runners' `.path` file — that happened on 2026-10-28
(`/tmp/verify/sandbox` became the first line of both runners' `.path`),
and every job on them started with a dead PATH entry. A verification that
overrode `INSTALL_PATH` and named `RUNNER_HOMES` but left the unit
directory alone was just as bad: it rewrote the **live**
`runner-disk-cleanup.service` to execute the new path, and the live
15-minute timer then failed on every tick while the root filesystem
filled up. The rules now are:

- **`SANDBOX=1`** makes the run a verification: the runner homes, the
  install path and the unit directory are confined to `SANDBOX_ROOT`
  (default `$TMPDIR/install-disk-cleanup-sandbox`), anything that
  resolves outside it is refused with a non-zero exit before a file is
  touched, and the timer is neither enabled nor started. The check
  canonicalizes `.` and `..` before the prefix test, including in a
  component that does not exist yet, and refuses a symlink in
  `SANDBOX_ROOT` or in a write path rather than following it. A path
  that canonicalizes to a live systemd directory, the live install
  path, or a live runner home is refused even in a sandbox.
- **Without `SANDBOX`**, a run is either entirely **LIVE** (the live
  `INSTALL_PATH` and a live systemd `UNIT_DIR`, using either the default
  fleet layout or an explicit `--live` host-layout override) or entirely
  **ISOLATED** (its units go to a directory systemd does not read, and
  both `INSTALL_PATH` and `RUNNER_HOMES` are non-default). A **mix is
  refused before anything is written**:
  - the install *directory* changed but the runner homes did not — the
    run would write that directory into the LIVE runners' `.path` file;
  - the install *path* changed while `UNIT_DIR` is still a live systemd
    unit directory — the run would rewrite the LIVE
    `runner-disk-cleanup.service` to execute the new path;
  - `UNIT_DIR` is not a systemd directory while the install path is
    still the live one — enabling the timer would enable the LIVE
    `runner-disk-cleanup.timer`;
  - host configuration (`RUNNER_HOMES`, `HOME_DIR`, or `DATA_MOUNT`, via
    environment variables or `--runner-homes` / `--home-dir` /
    `--data-mount`) changed while `INSTALL_PATH` and `UNIT_DIR` stay at
    the live defaults **without `--live`** — an ambient or scratch
    override would overwrite the LIVE routine, rewrite the LIVE unit and
    start the LIVE timer. Real live hosts whose layout differs from the
    default fleet pass `--live` explicitly (`--live` is refused with
    `SANDBOX=1` or with a non-live `INSTALL_PATH` / `UNIT_DIR`).
- **Host configuration is persisted into `runner-disk-cleanup.service`.**
  When `RUNNER_HOMES`, `HOME_DIR`, or `DATA_MOUNT` is overridden,
  `install_units` resolves relative paths to canonical absolute paths,
  refuses unit-unsafe characters (quotes, backslashes, `%`, `$`,
  backticks, CR/LF), and writes double-quoted
  `Environment="KEY=VALUE"` lines directly into
  `runner-disk-cleanup.service` so the 15-minute timer sweeps that
  host's layout (including space-separated `RUNNER_HOMES` lists) rather
  than falling back to the default fleet paths.
- **Explicitly empty `RUNNER_HOMES=""` means zero native runner homes**
  (Docker-only hosts). Both `cleanup-host-disk.sh` and
  `install-disk-cleanup.sh` expand `${RUNNER_HOMES-$DEFAULT_RUNNER_HOMES}`
  (no colon) so an unset `RUNNER_HOMES` uses the default fleet homes
  while `RUNNER_HOMES=""` sweeps zero native runner directories (no
  missing-home warnings; caches, system directories, and dangling Docker
  images/build cache still sweep) and skips runner ownership,
  writability, and `.path` updates during installation.
- **`systemctl` unit commands take unit basenames, never file paths.**
  Once `is_systemd_unit_dir "$UNIT_DIR"` passes and `systemctl
  daemon-reload` completes, `enable_timer` and `run_once` verify via
  `systemctl show -p FragmentPath -- <unit>` that systemd loaded the
  exact unit file written in `UNIT_DIR` (failing closed if shadowed by a
  higher-priority directory) and then pass `runner-disk-cleanup.timer`
  and `runner-disk-cleanup.service` by basename: systemd 255 treats a
  leading-slash argument to `systemctl start` as a filesystem mount path
  (`.mount`) rather than a `.service` unit.
- **`SYSTEMD_UNIT_DIRS` cannot retarget the live check.** The directories
  systemd reads are hard-coded. A non-sandbox run that sets the variable
  is refused: it used to be the whole answer to "is this a live unit
  directory", and setting it to a sandbox path made `/etc/systemd/system`
  look non-live.
- **The old "name `RUNNER_HOMES` explicitly and you are fine" advice was
  wrong and must not come back**: naming the runner homes alone leaves
  the unit directory and the install path live.
- The install directory is only added to a `.path` file when it exists on
  disk, and the ownership fix never chowns anything outside the sandbox
  root.
- The unit files are written the same way the `.path` file is: to a
  temporary file in the unit directory, then renamed over the old one,
  so a reader never sees a half-written unit.

**The installer never prunes a `.path` file.** It only ever prepends its
install directory. The live runners carry a colon-joined line
(`/usr/games:/usr/local/games:/snap/bin`) whose fragments do not exist on
the Colima VM; a cleanup that dropped "missing" fragments — or a whole
line because one of its fragments was missing — would silently strip PATH
entries the runners are supposed to have. If that ever has to change,
prune per **FRAGMENT** and never per line.

**Everything the install creates under a runner home belongs to the runner
user.** The runner service runs as a non-root user, and a root-owned
`_work` tree makes every job fail with `Access to the path ... is denied`
while the runner still looks healthy — the job is assigned and zero steps
run, which is easily mistaken for a billing problem. The installer derives
that user from the runner home (never a hardcoded name), chowns the runner
home recursively, and verifies that the user can write into the runner
home, `_work`, `_work/_tool`, `_work/_temp`, `_work/_actions` and `_diag`;
it fails closed if it cannot. A root-owned `_actions` or `_diag` produces
the same "assigned, zero steps" failure as a root-owned `_work`.

A **root-owned runner home** is the one case where the directory's owner
cannot be the answer: chowning it to root is a no-op and the write check
would trivially pass, so the install would report success while the
non-root runner service still cannot write. The installer therefore asks
the runner's own systemd unit (`actions.runner.*.service`) which user it
runs as, and uses that; if no unit names a user, it refuses rather than
guessing.

**That unit is looked for everywhere systemd reads units, not only in the
unit directory the run writes to.** The unit is the only place the real
user is written down, and a run whose units go somewhere else (an isolated
verification) still has to find it — otherwise a root-owned runner home
cannot be repaired at all and the install refuses. Under `SANDBOX=1`,
`runner_service_user` scans `$UNIT_DIR` and `SYSTEMD_UNIT_DIRS` instead of
`$LIVE_SYSTEMD_UNIT_DIRS`.

**The `.path` file is written as the user the runner SERVICE runs as**, not
as the owner of the runner home. The two differ exactly in the case the
installer repairs, and a `.path` file owned by root is a file the runner
service cannot rewrite itself.

**The installer's messages about a decision go to stderr.** The functions
that answer a question (`runner_owner_and_group`, `runner_service_user`)
print their answer on stdout, and the caller captures it with `$(...)`; a
message on the same stream is captured with it, and the answer is then read
out of the middle of a log line. `as_user` also routes all warnings and
errors to stderr so callers capturing command output (such as `mktemp`)
never ingest a diagnostic line.

**The installer switches users the way the provisioning does.** The write
check — the one that makes the install trustworthy — can only be run as
the runner user, and that user is often not the invoking one: a
root-owned runner home is exactly the case the installer repairs. The
switch used to be `sudo` and nothing else, so a root host **without**
sudo (a minimal container image has none) could not verify anything: the
check failed, the install aborted with "the runner user cannot write its
work directory", and the host was perfectly capable of switching users.
The installer now tries `setpriv`, `runuser` and `su` before `sudo -n`,
requires a resolved numeric gid before calling `setpriv` (never dropping
UID alone with root's GID and supplementary groups), runs the command
under `env -i` with an allowlist (PATH, USER, LOGNAME and the target's
HOME from `getent` first with an exact username match, falling back to
the character-whitelisted `~user` expansion) so the identity does not
depend on which helper the host happened to have, and tells a failed
**switch** (status 2) apart from a failed **command** (the command's
own status) all the way through `verify_runner_writable` and
`run_install`. **Do not reduce it back to sudo alone.**

The installer's `chmod -R u+rwX` never removes group/other write, so the
install tightens `.credentials` and `.credentials_rsaparams` to `0600`
explicitly — the host has other non-root users. A failure to tighten them
**fails the install**: the alternative is a report of success with
credentials every local user can read. The cleanup routine only
ever deletes, so it never leaves a root-owned artefact behind — **do not
add a `mkdir` under a runner home to the sweep.**

Every job in `.github/workflows/` sets `timeout-minutes` explicitly — 30 for
test/build/lint work, 60 for the `*-overflow-probe` watchers (they have to out-wait
a served primary's own 30m lifetime plus the grace, retries, and polling headroom),
5 for the health heartbeat. GitHub's default is 360 minutes, and one hung job can
occupy a runner for six hours.

**Hybrid lanes: self-hosted preferred, ordered overflow, canonical verdict**
(ARCH-006, ARCH-009). The Linux CI workflows each run three execution lanes
plus a canonical required-check verdict (test.yml runs one full leg set per
matrix entry):

- The PRIMARY `_X-self-hosted` on `[self-hosted, Linux]` — every Linux
  runner in the fleet (X64, ARM64-standard, arm64 minis) is eligible, so
  the whole Linux fleet drains the queue. `continue-on-error: true` keeps a fleet failure
  from failing the run; nothing may trust the job result the flag produces,
  which is why the probe reads STEP conclusions from the jobs API instead.
- The PROBE `_X-overflow-probe` on `[self-hosted, r3dlex-control]` — a watcher that must not occupy a Linux build slot
  (`timeout-minutes: 60`, `permissions: contents: read + actions: read`, never
  `continue-on-error`) that starts IN PARALLEL with the primary and runs
  `tools/ci_queue_probe.py` (stdlib-only) to watch every primary leg through
  the run's own jobs API. There is no hosted rescue. If the probe cannot
  start, the required check stays pending and visible. Per leg: queued past the 900s grace →
  overflow; the primary's LAST work step concluded success →
  `overflow_<key>=false`; otherwise `overflow_<key>=true`. It always exits 0.
  Its step (`id: queue`) writes the decisions into `$GITHUB_OUTPUT` and
  the probe JOB must publish each one as a job output.
- Overflow work runs only when the probe did not say `false`: GitHub-hosted
  first, then Cloud Run (`gcp-x64-run`), then the e2-micro (`gcp-x64-vm`).
  A real hosted failure (`executed=true`) is not rerun on GCP. Self-hosted
  watchdogs fail closed if a GCP job has not started within 600s.

The **CANONICAL required-check verdict** keeps its display name, runs
  `if: ${{ !cancelled() }}` on `[self-hosted, Linux]`, and reports the
  verdict from `tools/ci_overflow_verdict.py --once`. It needs the primary
  and the overflow jobs, not the probe, and it starts only after those
  jobs finish. It does not poll. It is never skipped. A healthy fleet path
  boots zero GitHub-hosted jobs.

Keep these invariants: the required check always runs, the probe always
exits 0, and overflow work is skipped when the probe said `false`.

Routing invariants: `ubuntu-24.04` is hosted-only on purpose — no self-hosted
runner carries that label (verified against the live org), so overflow work
cannot bounce back onto the fleet. The probe and the GCP watch jobs run on
`[self-hosted, r3dlex-control]`. Control runners must not carry `Linux`.
A repo-scoped control runner with labels exactly `self-hosted` and
`r3dlex-control` is supported. The live one is `r3dlex-control-1`
(repo runner id 33) on `r3dlex/github-runners-for-repo`. A single control
runner serializes the probes. That is acceptable because the probes do
not hold build slots. `scripts/provision-control-runner-label.sh` lists
both org runners and that repository's runners, stays dry-run by default,
and prints no token. The required check still runs on `[self-hosted, Linux]`,
but only after its needs finish, so it does not hold a build slot while waiting. The minis deliberately do
not carry `ubuntu-latest` (the X64 and ARM64-standard pools do), so
`[self-hosted, Linux]` is the label set every Linux tier matches; the minis
ship no host Python, but the workflow steps self-provision via uv. A quiet
fleet picks jobs up in seconds (median 2s, p95 4s measured over 300
dispatches). A full pull-request push is different: every workflow starts a
probe and a primary together, and on 29 Dec 2026 some primaries stayed
queued for about 90–150s before the fleet served them, and the 60s grace
booted hosted overflow for work the fleet then served. The grace is 900s
and configurable with `CI_OVERFLOW_GRACE_SECONDS`, so a late primary can
finish on the fleet before hosted starts. The required check does not need
the probe: it reads the primary's last step as the served marker and fails
closed if neither the fleet nor an overflow lane serves the leg. A queue is NOT bounded by `timeout-minutes`,
because the clock only starts when the job STARTS. A takeover is not a
cancellation: GitHub offers no per-job cancel, so the queued primary still
runs when a runner frees and the leg is executed twice — overflow **adds**
fleet load. It never hides a failure: the probe answers only "did the fleet
serve the leg in time".

What the lanes cost, so nobody is surprised by the bill or the queue:

- **A healthy fleet path boots zero GitHub-hosted jobs.** The probe and the
  required check run on the fleet. Hosted minutes are spent only when the
  probe did not see the fleet serve the leg in time, or the fleet leg failed.
- **The required check depends on a fleet runner.** It does not need the
  probe. If neither the fleet nor an overflow lane serves the leg before
  the deadline, the check fails closed. It does not boot a hosted rescue.

GitHub-hosted runners are available again for private repositories in
this org — the Actions spending limit that once failed every hosted job
with "The job was not started because recent account payments have
failed or your spending limit needs to be increased." is now paid, and
those hosted minutes are what the overflow lane spends after the fleet.
The self-hosted fleet stays the preferred pool: hosted overflow runs only
when the fleet could not serve a leg in time, or the leg failed on the
fleet.

## CI image publishing

`scripts/ci-images/` contains five independently versioned GHCR profiles in two
families: four ARCH-007 runner profiles and the independent `ci-base-job` hosted
job-container root. Its README records the exact toolchain, generated npm/uv
lockfiles, SHA-256-verified archives, runner uid-1001 assertions, and the job
image's root/`tail` contract. Each profile's `VERSION` file is the source of truth. `vX.Y.Z` tags are immutable: before a publishing run builds
or pushes anything, `build.sh` preflights every selected tag. An existing tag
or unrecognized registry error aborts. Only confirmed not-found responses count as absent.
`sha-<short-sha>` tags are published only for the four runner profiles; every
`base-job` release publishes only its immutable version and `latest`. A missing or empty publish
selector is refused, and `base-job` publishing stamps its source repository.
`latest` is copied from the exact successful manifests only after every selected build succeeds. A partial
publish cannot be resumed with the same `VERSION`; it needs a reviewed version
bump or deliberate registry cleanup. `scripts/ci-images/PUBLISH_PROFILE` selects
the push release; its initial `base-job` value does not select or republish the four ARCH-007 runner
profiles. `all` selects only runner profiles, `job-all` selects job profiles, and `combined-all`
validates both families.

Derived runner Dockerfiles require `ARG BASE_IMAGE` with no default. Pushed derived
builds require an immutable digest base, and derived-only `PUSH=1` requires an
explicit digest-pinned `BASE_IMAGE`. Each derived image installs the current
shared entrypoint at `/home/runner/.local/bin/entrypoint.sh` with mode 0755 and uses it as
`ENTRYPOINT`. `ci-base-job` is an independent root: it has no runner payload,
registration entrypoint, `ENTRYPOINT`, or `CMD`, and must never derive from a
runner image.

`.github/workflows/ci-images.yml` separates read-only `validate` jobs for
`pull_request`/`workflow_dispatch` (`contents: read`, `persist-credentials: false`,
separate linux/amd64 and `linux/arm64` builds, defaulting to
`combined-all`) from the push-only `publish` job (job-level `packages: write`,
multi-arch manifest, profile set read from `PUBLISH_PROFILE`). Both are hosted-only;
validation never receives `packages: write`. Validation defaults to `combined-all`, and each platform leg
has a 30-minute cap, so larger selections must be timed or split.

The manual pilot's registry preflight lives in `tools/check_ci_base_job_registry.py` with decision-table
tests in `tests/test_check_ci_base_job_registry.py`; workflow YAML only invokes it.

`scripts/provision-colima-ci.sh` now has an opt-in, presence-based `PROFILE`
knob (`base`, `node-deno`, `python`, `rust-go`). `PROFILE=""` is rejected and
unset `PROFILE` preserves the legacy build/default labels. Profile mode derives
the versioned image and exclusive `ci-image-<profile>` selector, rejects
`IMAGE_TAG`/`RUNNER_LABELS` overrides, remains x64-only, pulls explicit
linux/amd64, verifies `Config.User`, `CI_IMAGE_PROFILE`, OCI version,
architecture and `RepoDigests`, then registers/runs by immutable digest.
Rollout is fresh-only: any existing target container or volume is refused even
with `--recreate`, profile mode never executes `docker rm -f` or reuses
volumes, and volume inspection errors fail closed. Manual removal/migration on
an idle node is a separate reviewed operation. The two entrypoints remain
byte-identical and require exactly one matching `ci-image-*` selector; their
token comments acknowledge `config.sh --token` in the short-lived process argv.

Existing `[self-hosted, Linux]` lanes still match every Linux runner. Do not
claim profile labels isolate those lanes. ARCH-008 changes no org workflow
routing, runner group, live runner, replacement, or restart. The root
`ci-base-job` image is only for ephemeral GitHub-hosted Linux job containers;
`.github/workflows/ci-base-job-smoke.yml` is a manual, non-required pilot whose
platform input defaults to AMD64. Run AMD64 first and select ARM64 only after org
Actions policy and budget headroom are confirmed. Never use the job image on persistent self-hosted or Colima runners.

## The fleet heartbeat

`.github/workflows/runner-health.yml` runs one leg per runner tier
(`mac-arm64-primary`, `linux-arm64-standard`, `linux-x64`). Each leg
checks that its runner is alive, has the tooling, is the right platform,
can write its work directory and has disk headroom. **A starved tier
cannot report on itself** — its leg never starts — so the legs that DID
get a runner also look at the other tiers' jobs and report a tier whose
job is still waiting for a runner.

**The starvation check reads the CURRENT run, never the previous one.**
This is the whole difference between a check that says something and a
check that cannot. Reading the previous run made the check
self-sustaining: the verdict included the previous run's `conclusion`, one
tier's failure failed every leg (they share the step), every leg failed
the next run, and the workflow stayed red forever. It was red for **every
one of the 102 runs** before the fix (2026-10-31 .. 2026-11-28), on a
fleet that was healthy for most of that time. A check that cannot go
green reports nothing. **Do not make the verdict depend on an earlier
run.**

**A job that was cancelled before a runner took it is not evidence.** The
workflow's concurrency group has `cancel-in-progress: true`, so the
workflow cancels its own previous run; a cancelled job is the policy at
work, not a starved pool.

**The check waits out a grace period before it calls a tier starved.**
Measured over the 300 job dispatches of those 102 runs, 296 picked a
runner up within **twelve seconds** of being created (median two, p95
four) and the four that did not waited between 1129 and 20820 seconds,
so the two separate cleanly. The check returns as soon as every tier is
served, so the healthy case costs one API read. The wait is bounded by a
wall-clock deadline, read once before the loop off a monotonic clock:
the grace period plus one poll, with the poll count as a secondary
bound, and not by the job's timestamp. A job the API cannot date is
waited on as "waiting" until the deadline and then called starved, so
one slow API read can push the wait past the grace by at most one call
and the step still reports inside the workflow's 5-minute timeout
instead of being killed log-less (#80). **Do not bound the wait by poll
count alone.**

**Not every runner on the fleet has a Python.** The two
`r3dlex-linux-arm64-mini-*` runners are containers on the Mac mini and
ship **no interpreter at all** — no `python3`, no `python`, only `node`
and `git` — and they carry about half of the `linux-arm64-standard`
legs (47 of the 102). The heartbeat therefore installs an interpreter
with `actions/setup-python@v5` **only where the host has none**. It is
deliberately *not* used on macOS: setup-python hardcodes
`/Users/runner/hostedtoolcache` on Darwin, and a self-hosted macOS
runner has no write access to `/Users`, so the install there fails with
"Permission denied". The macOS runners carry their own `python3` (3.9.6)
and never need it. The check itself needs nothing but the standard
library, and it runs on 3.9.

The check lives in `tools/check_runner_tiers.py` and is tested by
`tests/test_check_runner_tiers.py`. It was an inline script in the
workflow until 2026-11-28, which is why nobody could test it and why it
stayed broken for a month. **Keep it in the repository.**

**Every heartbeat leg verifies non-root execution and POSIX mode enforcement.**
A containerised runner launched as `uid=0` (`RUNNER_ALLOW_RUNASROOT=1`) passes
liveness, tooling, writability and disk probes while silently breaking any job
that tests `chmod(0o000)` / `EACCES`. `tools/check_runner_isolation.py`
(tested by `tests/test_check_runner_isolation.py`, stdlib-only Python 3.9+)
asserts `geteuid() != 0`, rejects any non-empty `RUNNER_ALLOW_RUNASROOT`, and
verifies that reading a `0o000` probe file in `$RUNNER_TEMP` raises
`PermissionError`. On native Linux hosts with `~/.config/systemd/user`,
`check_systemd_user_units()` also scans `actions.runner.*.service` units and
`<unit>.d/*.conf` drop-ins to reject any `Environment=RUNNER_ALLOW_RUNASROOT=...`
definition — including `"0"`, which upstream `actions/runner` treats as
non-empty and therefore root-enabling on the next restart — unless countered by
`UnsetEnvironment=RUNNER_ALLOW_RUNASROOT` (#70).

**A runner can be `online` and unable to take a job.** GitHub expires a
runner's session long after it stops hearing from it, so the API reports
a frozen runner as `online`. On 2026-11-26 07:49 the linux-x64 host's
lid was closed, systemd-logind suspended the machine, and the four
runners on it were frozen with it for **51 hours** — while the API
reported every one of them `online` and two of them sat idle. A host
that hosts runners must not suspend; the fleet host holds a `sleep`
inhibitor for that reason (`runner-keep-awake.service`).

**Starvation verdicts on a saturated pool are honest signal, not flake (#69).**
Replaying the two post-#35-fix starvation failures — runs `48416726994`
(2026-12-09 22:07, `linux-x64` queue wait 474 s) and `49134107282` (2026-12-13
16:27, `linux-x64` queue wait 798 s) — through `tools/check_runner_tiers.evaluate()`
with final job data confirmed both were true positives: in each window all 4
then-existing `linux-x64` runners were held concurrently by `r3dlex/superman`
CI (`g6-slow` lanes up to 69 min, bootstraps up to 2.4 h), and the heartbeat
leg started within 2 s of a runner freeing. The same capacity saturation
recurred on 2026-12-24 07:04 (`linux-x64` queue wait 614 s) during the site
outage. Capacity was expanded by growing the x64 pool from 4 to 8 runners
(`r3dlex-linux-x64-5..8` Colima containers provisioned via
`scripts/provision-colima-ci.sh`, registered under `r3dlex/superman` PR #250),
with upstream `g6-slow` sharding tracked separately. The current native host
assignment lives in [`README.md`](README.md#current-native-x64-fleet); the Colima placement above
records the earlier expansion.

**Heartbeat & DORA/flake doctrine:**

- Keep the 90 s grace period (`DEFAULT_GRACE_SECONDS = 90` in
  `tools/check_runner_tiers.py`). Raising it to silence 8–13 min saturation
  waits was evaluated and rejected: a pool that cannot start a heartbeat within
  90 s cannot start a developer job within 90 s either.
- In DORA and flake accounting, `r3dlex/superman` `g6-slow` mutation verdicts
  (`"N unresolved mutation survivor(s)"`) classify as ticket/product work, not
  CI flake; only `ETIMEDOUT`, `spawn`, and dry-run-race signatures classify as
  infrastructure transients (see `r3dlex/superman` #254/#255).

## Governance

- All changes land via PR — no direct push to `main`.
- Every PR must reference an open issue with `Closes #N` / `Fixes #N`.
- 1 approving review is required; admins are not exempt.
- All 8 required CI checks (10 status-check contexts) must pass; no merges with red.
- Run `uvx pre-commit run --all-files` before pushing.
- uv is the only Python toolchain; do not introduce Poetry or `pipeline-runner`.
- Architectural decisions live in `.archgate/adrs/` and are enforced by archgate.

### Adding a new check or rule

Governance changes go through the ADR process — never a one-line edit to a
workflow or a hidden flag. The pattern is:

1. **Author an ADR.** Create `.archgate/adrs/ARCH-NNN-<slug>.md` (decision
   record) and a sibling `.archgate/adrs/ARCH-NNN-<slug>.rules.ts` (the
   archgate-enforced rule). Follow the format used by the existing 9 ADRs
   (see `ARCH-001-pr-only-and-issue-link.md` for the template: context,
   decision, consequences). Use the next available `ARCH-NNN` number.
2. **Add the workflow.** If the change introduces a new required check,
   create `.github/workflows/<name>.yml` whose job name matches the ADR's
   rule context exactly, then add that job name to the branch protection
   required-status-checks list via
   `gh api -X PATCH repos/:owner/:repo/branches/main/protection/required_status_checks`.
3. **Wire pre-commit.** Mirror the check in `.pre-commit-config.yaml` so it
   runs locally on `pre-commit` (or `pre-push` for heavy hooks like
   `pytest --cov` and `pip-audit`). Keep the warm pre-commit budget ≤30s.
4. **Update docs.** Reflect the new check in `AGENTS.md` and
   `docs/branch-protection.md`, and reference the new ADR.

The 9 ADRs currently in force are: `ARCH-001-pr-only-and-issue-link`,
`ARCH-002-main-branch-protection` (single-maintainer caveat included),
`ARCH-003-uv-only-toolchain`, `ARCH-004-coverage-floor-95`,
`ARCH-005-stacked-pr-phasing`, `ARCH-006-hybrid-lane-overflow`,
`ARCH-007-ci-image-profiles-ghcr`,
`ARCH-008-combined-base-ci-standard`,
`ARCH-009-self-hosted-probe-and-gcp-overflow`. See [`docs/branch-protection.md`](docs/branch-protection.md)
for the live policy, the rollback snippet, and the audit log.
