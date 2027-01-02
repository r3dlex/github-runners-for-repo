# github-runners-for-repo

CLI for installing, configuring, and running official [`actions/runner`](https://github.com/actions/runner)
binaries as GitHub Actions self-hosted runners — scoped to a repository or
organization. Each runner lives in its own directory; the CLI is invoked
once per runner directory to manage that single instance.

## Strategy

The CLI is a thin wrapper around the official `actions/runner` package. It
does three things and gets out of the way:

1. **`install`** — downloads and extracts the official `actions-runner-<os>-<arch>-<ver>.tar.gz` from the GitHub release into a target directory.
2. **`configure`** — fetches a short-lived registration token from the GitHub API, then invokes the official `config.sh` with the resolved `--url`, `--labels`, and `--runnergroup`.
3. **`start` / `stop`** — runs `run.sh` in the foreground or installs a `launchd` (macOS) / `systemd` (Linux) service via `svc.sh`.

`status`, `labels`, and `remove` query and mutate the runner list and custom labels at the configured scope.

No Docker, no custom runner agent, no `actions/runner-images` indirection.
Whatever the official binary supports, the CLI supports.

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (the only Python toolchain used by this project)
- A GitHub Personal Access Token (PAT) with `repo` scope for repo-scoped runners; also add the `admin:org` scope (classic PAT) or `Administration: Read and write` permission for the org (fine-grained PAT) when targeting an organization
- The host OS that the runner will execute on: macOS (x64 / arm64) or Linux (x64 / arm64). Windows is supported via `actions-runner-win-x64-<ver>.zip` but is not exercised in CI.

## Host provisioning

GitHub-hosted runners ship with a full toolchain pre-installed; a bare
self-hosted host (a fresh Colima VM, a clean macOS box) does not. When a
job calls `npm`, `node`, `pipx` or `gh` on an unprovisioned host it fails
with `command not found`, and the self-hosted-preferred wrapper silently
falls back to the GitHub-hosted leg on every run — so self-hosted never
actually does the work.

`gh-runners provision` runs a bundled, idempotent script that closes that
gap once per host:

- **Node.js + npm** — Linux via the pinned official nodejs.org archive
  (`NODE_VERSION`, default `26.15.1`, SHA-256-verified; a stale Node whose
  major is not 26 is replaced — `superman doctor` expects major 26), macOS
  via Homebrew.
- **pnpm** — installed via npm into the same prefix (`PNPM_VERSION`, default
  `12.29.0`), matching the `packageManager` pin of the consuming
  repositories. GitHub-hosted runners ship it pre-installed; a bare
  self-hosted host does not.
- **npm global prefix** (Linux only) — the default `/usr` prefix is
  root-owned, so `npm install -g` fails with `EACCES` for the non-root
  runner user. The script repoints the prefix at the runner user's own
  home (`$TOOL_HOME/.npm`, not the invoking `$HOME`; overridable with `NPM_PREFIX`), chowns it to the runner
  user and puts its `bin` directory on the runner's `PATH`. It is
  deliberately **not** `/usr/local`: the `bin` directory of `/usr/local`
  holds the host-wide `gh`, and `unlink(2)`/`rename(2)` are governed by
  the write permission on the *containing directory* — a runner-writable
  `/usr/local/bin` would let any job replace the `gh` on the host.
- **pip + pipx** — for Python tooling installed globally on the host.
- **The GitHub CLI (`gh`)** — on Linux the pinned official release
  (`GH_VERSION`, default `v2.103.3`) is installed to `GH_INSTALL_PATH`
  (default `/usr/local/bin/gh`) after the download is checked against a
  recorded sha256; on macOS `gh` comes from Homebrew, because the pinned
  release is Linux-only. The Homebrew prefix is added to the runner's
  `.path` file, so the jobs find `gh` there too. The release is
  **pinned**: `GH_VERSION=latest` is refused, because a release that is
  named at install time has no recorded digest to anchor it — and the
  upstream checksum file cannot stand in for one, since it arrives from
  the same origin as the tarball. The install path is checked against
  the default job `PATH` *before* anything is downloaded.
- **Checksum-locked Deno (`SUPERMAN_DENO_BIN`) and pinned `superman`** —
  installs Deno (`DENO_VERSION`, default `v2.9.9`) verified against both
  the archive SHA-256 and extracted binary SHA-256 from
  `.superman/ci/tool-assets.json` to `/usr/local/bin/deno`, writes
  `SUPERMAN_DENO_BIN=/usr/local/bin/deno` atomically into each runner
  home's `.env` file as the runner owner (removing any legacy
  `SUPERMAN_APP_KEY_PATH` without printing values — CI jobs carry no
  secrets), and installs a pinned, SHA-256-verified `superman` source
  tree with a startup-neutralized `/usr/local/bin/superman` launcher on
  the default CI job `PATH`. Pass `--doctor-prereqs-only` to
  `provision-host.sh` for minimal container runners such as
  `r3dlex-linux-arm64-mini-*`; see
  [`docs/runner-doctor-provisioning.md`](docs/runner-doctor-provisioning.md).

```bash
gh-runners provision        # safe to re-run; checks before it installs
```

Run this once on each host before `configure` / `start`. It is the
permanent home of the "self-hosted host needs the toolchain too" lesson —
re-running after a host rebuild restores the toolchain.

### Current native x64 fleet

As of 2027-01-02, the operator-supplied native x64 layout is:

| Host | Native runners |
| --- | --- |
| `andre-precision5570` | `r3dlex-linux-x64-1..4` |
| `inspiron7577` | `r3dlex-linux-x64-5..8` |

These assignments record layout only; they do not establish either host's provisioning history or
authorize provisioning, pin changes, service restarts, or other live-runner actions.
Any provisioning remains a deliberate, reviewed operator action scheduled while the target runner
is idle (`busy == false`). The earlier Colima placement of `r3dlex-linux-x64-5..8` is
historical; `specs/architecture.md` §4 records that separate container provisioning path. The runbook's x64
host inventory is incomplete against this table, and its Colima x64-5..8 placement is historical; its pin and
rollout material is unchanged and requires separate review.

### How to run it

`gh-runners provision` is normally run **as root**: the toolchain goes to
`/usr/local`, the npm prefix in the runner user's home has to be chowned,
and the runner's `.path` file has to be written. Run it as the runner user
instead and every
privileged step escalates with `sudo` — **interactively**, so a watched
invocation can answer the password prompt. `gh-runners provision
--non-interactive` turns the escalation into `sudo -n`, where a missing
password fails the provisioning instead of hanging on a prompt.

The runner-user check has to *switch* users — a check that runs as root
proves nothing, because root bypasses the mode bits. When the
provisioning cannot escalate (no `sudo` and the invoking user is not
root) the check **fails loudly** instead of pretending it verified
something: run the provisioning as root, or as a user that can `sudo`.
A host with *no* runner user at all is a different case, and it is not
a skip — see below.

### The runner-user check

The provisioning ends with a check that the **runner user** — the owner of
the runner home, never hardcoded — can really run `gh --version` under the
default job `PATH`, executed *as that user*. Root bypasses the mode bits,
so a root-only check would pass for a binary the runner user cannot
execute: every job on the host would then die with `gh: command not found`
(exit 127) while the provisioning reported success.

The check runs `gh` **by name**, not by its absolute path: a binary that
is not on the `PATH` a job gets is a binary the jobs never find, and the
`gh` that `PATH` resolves has to be the one that was installed — an older
`gh` somewhere else on the `PATH` would be the one the job actually runs.

The runner home is named by the `RUNNER_HOMES` knob with **absolute
paths** — the same knob `install-disk-cleanup.sh` uses — because
provisioning runs as root and root's home holds no runner directory:

```bash
RUNNER_HOMES=/home/runner/actions-runner gh-runners provision
```

A runner home under the provisioning account's own home is found as well
— that is where it lives on a host that is provisioned by the account
that owns the runner. On Linux the homes one level below `/home` are
scanned too (on macOS, `/Users`), so a root-run provision finds the
fleet runners without a hardcoded path. `RUNNER_HOME_PARENTS` overrides
that scan; an explicitly empty value scans nothing. Every runner home
on the host is checked, not just the first one: two runner homes on one
host can belong to different users. A runner home **owned by root** is skipped — root is not a runner
user, and a check that ran as root would verify nothing — and the next
runner home on the host is used instead.

When no runner home is found — or when every runner home on the host is
owned by root — the provisioning **says so loudly** (`no runner home
found — the runner user check did not run`) and checks the install the
other way round: the binary has to be executable by *every*
user on the host, because every job on the host runs it, and the dir that
holds it has to be traversable by every user. Both are facts about the
mode, and together with the job `PATH` they say what the check for the
runner user would have said. A host that is provisioned before the runner
is installed is a normal thing to be, so this does not fail the
provisioning — point `RUNNER_HOMES` at the runner home that is going to
be used to have the runner-user check run as well.

`/usr/local/bin/gh` itself belongs to **root**, never to the user that
runs the provisioning: it is a host-wide binary, and a `gh` the runner
user owns is a `gh` that every job on the host — and every pull request
that runs on it — can replace.

Owning the file is not enough on its own, though: `unlink(2)` and
`rename(2)` are governed by the write permission on the **containing
directory**, not by the ownership or the mode of the file. A root-owned
`gh` inside a runner-writable `/usr/local/bin` can still be deleted and
replaced by the runner user. The provisioning therefore checks the
directory that holds the `gh` as well: it has to belong to root, it must
not be group or other writable, and it must not be writable by the runner
user. The provisioning fails when it is.

The directory is **verified, not taken over**. The provisioning checks it
and refuses it otherwise — it never chowns it and never chmods it, because
the mode of a host-wide directory is not the provisioning's to decide and
`/usr/local/bin` holds every host-wide binary on the host. A directory
the provisioning *creates* is created `0755` (the host's umask would
otherwise hand out a group-writable dir that the check refuses); a
directory that is already there is left exactly as it is. The check runs
*before* the binary is staged into it — a check after the fact is worth
nothing, because a directory replaced between the check and the install
is exactly the race the check exists to close. What the provisioning
does repair is the **binary** itself: its mode and its owner, on every
install path, root-owned and world executable.

## Host disk management

A self-hosted runner host fills up. The Linux ARM64 runners live in a Colima VM
with two filesystems: a 19G root (`/dev/root`) and a 98G data disk
(`/dev/vdb1`, mounted at `/mnt/lima-colima`). The 19G root is the
bottleneck — it carries the OS, the toolchain, the runner binaries and
every package cache, and it is the one that fills first. When it filled,
both Linux ARM64 runners went offline, jobs wedged in post-cleanup, and the whole
org stalled.

Two things keep that from happening again:

- **The runner's `_work` directory is bind-mounted onto the data disk.** The
  98G disk sat nearly empty while the 19G root filled, so the work area
  (checkouts, downloaded actions, the tool cache) is mounted on the data
  disk instead of the root. The two filesystems then fill independently and
  the root is no longer competing with the checkouts.
- **A cleanup routine runs every 15 minutes.** `runner-disk-cleanup.timer`
  fires `runner-disk-cleanup.service` on that heartbeat. The timer is fixed
  but the work is pressure-adaptive: below 60% disk usage nothing is swept,
  and above it the routine escalates through tiers (watch, elevated,
  critical) that halve the age thresholds and, at the top tier, prune
  everything that is older than the age floor and not in use. After each
  pass the disk is re-measured, and the routine escalates one tier and
  sweeps again if it is still over target — one pass is never assumed to
  be enough. The two filesystems are scored, tiered and escalated
  separately: a full root filesystem never makes the sweep more aggressive
  with the data disk that holds the checkouts.

### What the routine will not delete

Two independent rules keep a live job's checkout alive, and both apply at
every tier:

- **The age floor.** The runner writes into an active job's checkout
  continuously, so a live job's directory is never stale by mtime. The
  floor is never zero — the top tier prunes what is older than one hour
  (one day for the daily caches), not everything it can reach.
- **The liveness scan.** On Linux the routine reads the working directory,
  the open files, the mapped files and the **executable** of *every* live
  process straight out of `/proc` (it falls back to `lsof` elsewhere), and
  any path under a watched root counts as in use regardless of age.
  `actions/runner` never changes its own working directory, so the process
  that holds a checkout is the child it spawned — `node`, `git`, `bash`. A
  process whose working directory is `_work` itself holds every checkout
  below it and protects them all.
- **The executable image.** `/proc/<pid>/exe` is a magic symlink: it names
  the binary the process is *running*. The kernel keeps no descriptor for
  it, so it is in neither the working directory nor the descriptor list —
  a process that is executing a managed CPython leaves no trace in
  `/proc/<pid>/fd`. The installed toolchain trees are therefore checked
  against that set separately: a tree that a live process is executing is
  never removed, and the check does not depend on the tree's mtime at all.
  On macOS there is no `/proc`, and the `lsof` fallback asks for the file
  **type** as well as the name: the text segment of the running binary is
  reported with the type `txt`, which is the same information
  `/proc/<pid>/exe` and `/proc/<pid>/maps` carry on Linux.
- **A toolchain used recently is not reclaimed.** The tree's mtime is the
  sweep's staleness signal and it says nothing about use: a toolchain that
  a job uses every day was installed months ago, so its mtime is old — and
  it is exactly what the sweep deletes. The **access time** of the
  interpreter is the signal that says "it was run", and a tree whose
  interpreter was run in the last 24 hours is kept even when no process is
  running it any more. The window is short on purpose: a long one would
  protect every tree that is used at all, and the sweep would reclaim
  nothing.

**A path that is in use is never deleted, at any tier.** The in-use set is
re-collected at the start of every pass **and again immediately before
every destructive step inside the watched roots**, so a job that picks up a
checkout *during* a pass keeps it.

The paths that live **outside** the watched roots — the apt package index
and the crash dumps — are guarded by their own activity check instead: the
index is only dropped while no package manager is running, and the crash
dumps only while no coredump is being written. The claim is therefore
"every destructive step is guarded", not "every destructive step is
covered by the in-use scan".

A few directories are never swept at all, whatever their age:

- `_work/_update` — where the runner stages a self-update before copying
  the new binaries into `bin.<version>`. Removing it mid-update aborts the
  copy and can leave a runner that cannot start.
- `_work/_tool`, `_work/_actions`, `_work/_temp` — the runner's own
  bookkeeping, swept by their own age windows.
- `_diag/*.log` — the worker logs are the evidence for the "assigned, zero
  steps" signature, so they keep a minimum age at every tier.
- `~/.cache/ms-playwright` — the Playwright browsers. The E2E leg needs the
  exact binaries that were downloaded, and re-downloading them costs
  ~929 MB and a network round trip.
- A freshly downloaded update archive in the runner home — deleting it
  aborts the update it belongs to.

Docker is pruned on the data disk, and only within limits: **dangling**
images and **dangling** build cache only, never a tagged image, and
**never** a stopped container. The Docker daemon on the runner host also
serves the user's own long-lived containers, and their state is not the
routine's to destroy. The whole unused build cache (`docker builder prune
-a`, ~12 GB on the fleet host) is never dropped — every image would have
to be rebuilt from scratch.

### What the routine reclaims from the shared home

The two ARM64 Linux runners on the Colima VM (`r3dlex-runner-3` and `r3dlex-runner-4`) share **one** `$HOME`, so everything a
job installs is installed once and kept for every job that follows. The
routine sweeps that home in two classes, and they are not the same.

The knob takes a **list** of runner homes, and the routine sweeps the owner
home of *every* entry — the directory above each runner home, which is the
home of the user the runner runs as. A host with two runner homes owned by
two different users has two owner homes; sweeping only the first one left
the second user's toolchains growing without bound while the routine
reported green.

- **Download caches** — pip, uv, npm, bun, pre-commit, the cargo registry,
  the rustup downloads, the protobuf download cache, and everything else
  cold under `~/.cache`. A miss costs one fetch, so they get the short
  window (`BASE_CACHE_DAYS`, three days by default).
- **Installed toolchain trees** — the uv-managed interpreters
  (`~/.local/share/uv/python/cpython-*`), the mise installs and the rust
  toolchains. These are installed state, not a download cache: a miss
  costs a re-download of the whole toolchain. They get their own, much
  longer window (`BASE_TOOLCHAIN_DAYS`, 30 days by default) and are only
  reclaimed from the **elevated tier up** — a disk that is merely under
  watch is not worth a re-download. The tier logic scales that window like
  every other one: 15 days at the elevated tier, and the one-unit floor at
  the critical tier, where the disk has to reclaim something. A tree that
  a live process is *executing* is never reclaimed, whatever its age.

The user's `site-packages` is deliberately never swept: the `~/.local/bin`
shims (`ruff`, `black`, the archgate wrapper) are installed into it.

The liveness scan is re-run immediately before every destructive step, so
a job that picks up a checkout *during* a pass keeps it. That makes the
scan run once per candidate, and it has to stay cheap: it reads the whole
host with one `ls -l` per directory of descriptors, not a `readlink` fork
per open descriptor (~490 ms per scan on the fleet host — minutes of lock
time per pass).

### Repairing a bricked action

The runner marks a downloaded action with a watermark file *next to* the
action's version directory (`_work/_actions/<owner>/<repo>/v1.completed`
beside `.../v1/`). If the version directory is swept away and the
watermark is left behind, `actions/checkout` skips the download, the action
manifest is missing, and the step fails — forever, because nothing else
removes the watermark. The routine therefore deletes a watermark exactly
when its version directory is gone, which makes the runner download the
action again on the next job.

### Repairing a broken interpreter

`uv` inspects its managed CPython interpreters when it resolves one for a
job. A tree whose interpreter lost its execute bit (mode `0444` instead of
`0755`) makes every such inspection fail with `Permission denied (os error
13)`, which breaks CI on the fleet even though the interpreter itself is
intact and the host is otherwise healthy.

That is not a disk-pressure problem, so the repair is **not** gated on the
pressure tiers: it runs on every sweep, including the tier-0 tick, and
restores the execute bit on any managed interpreter that is missing it. The
mode it restores is `0755` — the mode `uv` itself installs — so the tree
stays consistent with its siblings instead of ending up at `0455`. The
repair is idempotent: a second run finds nothing to do.

```bash
runner-disk-cleanup.sh --status   # report only, changes nothing
runner-disk-cleanup.sh --dry-run  # report what would change, change nothing
```

### Not running twice at once

The routine takes an exclusive `flock` on `/run/runner-disk-cleanup.lock`.
The weekly `runner-cleanup.service` on the same host prunes the work tree
as well and has no in-use guard of its own, so **both units must take the
same lock**: systemd serialises a unit against itself, never against a
differently named one. The weekly unit lives outside this repository — the
lock file is the contract between the two.

The two units take the lock in different ways, on purpose. The routine
takes the lock **itself**, so the 15-minute `runner-disk-cleanup.timer`
unit deliberately carries **no outer `/usr/bin/flock`** — a unit that locks
a lock it already holds deadlocks the timer against itself. The weekly
`runner-cleanup.service` runs a script that takes no lock of its own, so
**it must keep its `flock -w 300` wrapper**. Do not "fix" one unit to look
like the other.

### Installing it

```bash
github_runners_for_repo/scripts/install-disk-cleanup.sh    # Linux
```

The installer is idempotent: it installs the script to
`/usr/local/bin/runner-disk-cleanup.sh`, writes the two systemd units, and
enables the timer. It never stops the `actions.runner.*` services — a
routine install must not take a runner offline. On macOS it installs
nothing (systemd timers are Linux-only), but the routine itself is
portable and runs there too.

The host copy at `/usr/local/bin/runner-disk-cleanup.sh` is the one that
has been proven under real disk pressure, so the installer refuses to
overwrite a host script whose content differs from the repository copy
unless you pass `--force`. With `--force` the previous host script is
backed up to `runner-disk-cleanup.sh.bak` first:

```bash
github_runners_for_repo/scripts/install-disk-cleanup.sh --force
```

### Verifying the installer without touching the fleet

The installer's defaults point at the **live** fleet: the routine goes to
`/usr/local/bin` and the runner homes are the two Colima runners. A
verification run that overrides `INSTALL_PATH` but not `RUNNER_HOMES`
therefore writes the verification's install directory into the **live**
runners' `.path` file, and every job on them then starts with a dead PATH
entry. That happened on 2026-10-28: `/tmp/verify/sandbox` ended up as the
first line of both runners' `.path`.

The installer now fails closed instead of guessing. **Without `SANDBOX`, a run
is either entirely LIVE (the live default for all three knobs) or entirely
ISOLATED (its unit files go to a directory systemd does not read).** A mix
is refused before a single file is written:

- **`SANDBOX=1`** turns the run into a verification. The runner homes, the
  install path and the unit directory are confined to `SANDBOX_ROOT`
  (default: `$TMPDIR/install-disk-cleanup-sandbox`); anything that
  resolves outside it is refused with a non-zero exit before a single
  file is touched. The timer is not enabled and the routine is not
  started.
- **The install directory changed but `RUNNER_HOMES` did not** is refused:
  the default runner homes are the live ones, so the run would write the
  verification's directory into the live runners' `.path` file.
- **The install path changed but the unit directory is still a live systemd
  directory** is refused: the run would rewrite the **live**
  `runner-disk-cleanup.service` to execute the verification's path, and the
  live timer would then fail on every tick. Naming `RUNNER_HOMES` does
  *not* make this safe — the unit directory has to move as well.
- **The unit directory is not a systemd directory but the install path is
  still the live one** is refused: enabling the timer would enable the
  **live** `runner-disk-cleanup.timer`.
- **Only `RUNNER_HOMES` was named** is refused: the install path and the
  unit directory stay at their live defaults, so the run overwrites the
  live routine, rewrites the live unit and starts the live timer.
- **`SYSTEMD_UNIT_DIRS` cannot hide a live unit directory.** The
  directories systemd reads are hard-coded. A non-sandbox run that sets
  the variable is refused.
- The install directory is only added to a `.path` file when it exists on
  disk.

So a verification run without `SANDBOX` has to name all three knobs:

```bash
RUNNER_HOMES=/tmp/verify/actions-runner-linux \
INSTALL_PATH=/tmp/verify/bin/runner-disk-cleanup.sh \
UNIT_DIR=/tmp/verify/units \
  github_runners_for_repo/scripts/install-disk-cleanup.sh
```

```bash
SANDBOX=1 SANDBOX_ROOT=/tmp/verify \
  github_runners_for_repo/scripts/install-disk-cleanup.sh
```

The installer never *prunes* a `.path` file: it only ever prepends its
install directory. The live runners carry a colon-joined line
(`/usr/games:/usr/local/games:/snap/bin`) whose fragments do not exist on
the Colima VM, and a cleanup that dropped "missing" fragments — or a whole
line because one of its fragments was missing — would silently strip PATH
entries the runners are supposed to have.

### Runner ownership

The runner service runs as a non-root user, and it has to be able to write
into its own work directory. When a root-run install creates that
directory — when the work tree is bind-mounted onto the data disk, for
instance — the directories end up root-owned and every job dies within
about three seconds with `Access to the path ... is denied`. The runner
still looks healthy, because it accepted the job and then failed to write
its work directory: the job is assigned and no step ever runs, which is
easy to mistake for a billing problem.

The installer therefore derives the owning user from the runner home
(never a hardcoded name), hands the whole runner home back to that user
recursively, and then verifies that the user can actually write into the
runner home, `_work`, `_work/_tool`, `_work/_temp`, `_work/_actions` and
`_diag` — a root-owned `_actions` or `_diag` produces the same
"assigned, zero steps" failure as a root-owned `_work`. If it cannot, the
install fails instead of reporting success. The runner's credential files
are tightened to `0600` while the installer is there, so no other user on
the host can read or rewrite them. The cleanup routine itself only ever
deletes, so it cannot leave a root-owned artefact behind.

A **root-owned** runner home is the one case where the directory's owner
cannot be the answer: chowning it to root is a no-op and the write check
would trivially pass, so the install would report success while the
non-root runner service still could not write. The installer therefore
asks the runner's own systemd unit (`actions.runner.*.service`) which user
it runs as, and uses that. If no unit names a user, the install refuses
rather than guessing.

Each runner's `.path` file is updated atomically — written to a temporary
file and renamed — and as the runner user, so the runner never reads a
half-written or root-owned path file. `provision-host.sh` writes the
runner's `.path` file the same way. The install directory is added exactly
once: the membership test folds the file into one colon-separated stream
and compares it as a **fixed string**, so a directory whose name contains
`.`, `*` or `[` is never mistaken for one that is already there.

### Job timeouts

GitHub's default job timeout is 360 minutes — a single hung job can occupy a
self-hosted runner slot for six hours across the Linux fleet (2 Colima ARM64
runners, 2 Mac mini ARM64 container runners, and 8 native Linux x64 runners; see
[Current native x64 fleet](#current-native-x64-fleet)). Every job in
`.github/workflows/` therefore sets `timeout-minutes` explicitly: 30 minutes
for test/build/lint work, 60 minutes for the `*-overflow-probe` watchers, and
5 minutes for the fleet health heartbeat.

### Hybrid lanes and GitHub-hosted overflow

Every Linux CI workflow uses the hybrid contract (ARCH-006, ARCH-009): the
self-hosted fleet is the preferred primary pool (`[self-hosted, Linux]`), a
parallel self-hosted probe watches queue pickup and primary step completion
via `tools/ci_queue_probe.py`. The required check always runs on the fleet.
Overflow work prefers GitHub-hosted, then Cloud Run
(`gcp-x64-run`), then the e2-micro (`gcp-x64-vm`). A healthy run boots no
GitHub-hosted job. The fleet heartbeat
(`runner-health.yml`) stays strictly self-hosted so it observes the real runner
tiers rather than standing in for them.

## Quick Start

```bash
# Install dependencies
uv sync

# Configure environment
cp .env.example .env
# Edit .env — set GITHUB_ACCESS_TOKEN and exactly one of GITHUB_ORG or GITHUB_REPOSITORY

# Provision the host toolchain (Node/npm, pipx, gh) — one-time per host
gh-runners provision

# Create a runner directory and install the official binary
mkdir -p ./runners/mac-1
cd ./runners/mac-1
gh-runners install        # downloads actions-runner-osx-arm64-2.334.0.tar.gz

# Configure it (fetches a JIT token, runs config.sh)
gh-runners configure --name r3dlex-runner-1

# Start it as a launchd service (persistent across reboots)
gh-runners start --service
```

Provisioning before the runner is installed is fine — the runner-user
check simply reports that it did not run and checks the `gh` install
instead. To have that check really run as the runner user, point
`RUNNER_HOMES` at the runner home and provision once more:

```bash
RUNNER_HOMES="$PWD/runners/mac-1" gh-runners provision
```

Run the same sequence in another directory for each additional runner.
The CLI does not manage multiple runners in one invocation — that's a
deliberate choice, because the official `actions/runner` is designed
for one process per directory.

## Org-level runners

Pick **org-level** when you want runners to serve every repository under an
organization (for example, all repos under `r3dlex/*`). Pick **repo-level**
when the runner should only see a single repository.

| | Repo-level | Org-level |
|---|---|---|
| `GITHUB_REPOSITORY` | `owner/repo` | (leave empty) |
| `GITHUB_ORG` | (leave empty) | `owner` |
| Token scope required | `repo` (classic) or repo-scoped fine-grained | `repo` + `admin:org` (classic) OR `Administration: Read and write` for the org (fine-grained) |
| Visible to | the one repo | every repo in the org (subject to runner-group restrictions) |
| API path | `/repos/{owner}/{repo}/actions/runners/...` | `/orgs/{org}/actions/runners/...` |

> **Label collision warning.** When you register org-level runners, every
> `runs-on: self-hosted` workflow in any repo under the org that matches
> your labels can start landing on these new runners — a silent behavior
> change for repos that did not ask for them. The default label set
> (`self-hosted,linux,x64`) matches `RunnerConfig.runner_labels` in
> `config.py` and intentionally omits `r3dlex-org` by default. Idle
> x64-5..8 may receive `r3dlex-org` later with
> `scripts/enable-x64-overflow-labels.sh` (dry-run by default, busy
> runners skipped). Probe and GCP-watch jobs use `r3dlex-control`.
> That label belongs only on runners that do not carry `Linux`;
> `scripts/provision-control-runner-label.sh` refuses a Linux runner and
> lists both org runners and repo-scoped runners for this repository.
> A repo-scoped control runner with labels exactly `self-hosted,
> r3dlex-control` is supported. The live one is `r3dlex-control-1`
> (repo runner id 33). One control runner serializes the probes, which
> is acceptable because they do not hold build slots. Register the
> control runner separately, with the owner's OK. Add a custom opt-in label via
> `RUNNER_LABELS` / `gh-runners labels` or isolate runners in a custom
> `RUNNER_GROUP` when you need dedicated routing.

> **Runner groups.** To restrict runner access to specific repos, create
> a custom runner group in the org settings and set
> `RUNNER_GROUP=<name>` in `.env`. Runners in the `Default` group are
> available to every repo in the org.

### Verification

```bash
gh-runners status
gh api orgs/<your-org>/actions/runners | jq '.runners[] | {name, status, labels: [.labels[].name]}'
```

You should see each registered runner with `status: "online"` and the
labels from your `.env`.

## Configuration

Copy `.env.example` to `.env` and fill in the values. `GITHUB_ORG` and
`GITHUB_REPOSITORY` are mutually exclusive — set exactly one.

| Variable | Required | Default | Description |
|---|---|---|---|
| `GITHUB_ACCESS_TOKEN` | Yes | — | PAT with `repo` (and `admin:org` for org-level) scopes |
| `GITHUB_ORG` | One of | — | Target org slug (case-sensitive) — mutually exclusive with `GITHUB_REPOSITORY` |
| `GITHUB_REPOSITORY` | One of | — | Target repo (`owner/repo`, case-sensitive) — mutually exclusive with `GITHUB_ORG` |
| `RUNNER_NAME_PREFIX` | No | `runner` | Prefix for runner names |
| `RUNNER_COUNT` | No | `4` | Number of runner instances |
| `RUNNER_LABELS` | No | `self-hosted,linux,x64` | Comma-separated labels for `configure --labels` |
| `RUNNER_GROUP` | No | `Default` | Runner group for `configure --runner-group` |

## CLI Commands

| Command | Description |
|---|---|
| `gh-runners provision [--non-interactive]` | Install the host toolchain jobs expect (Node/npm, pipx, gh) — idempotent |
| `gh-runners install [--target-dir DIR] [--version VER]` | Download and extract the official `actions/runner` binary |
| `gh-runners configure --name NAME [--target-dir DIR] [--labels L] [--runner-group G] [--work-dir W] [--no-replace]` | Fetch a JIT token, run `config.sh` with the resolved options |
| `gh-runners start [--target-dir DIR] [--service] [--service-user USER]` | Start the runner (foreground by default; `--service` installs `launchd`/`systemd`, `--service-user` sets the non-root Linux systemd user) |
| `gh-runners stop [--target-dir DIR]` | Stop the runner service |
| `gh-runners status` | List runners registered at the configured scope |
| `gh-runners labels --name NAME [--add L1,L2] [--remove L1,L2] [--set L1,L2]` | Inspect or mutate custom labels on a registered runner (`--set ""` clears custom labels) |
| `gh-runners remove --name NAME` | Deregister a runner by name from the configured scope |

All commands accept `--env-file` to specify a custom `.env` path.

## How It Works

1. The CLI validates configuration and verifies GitHub API access (org or repo, based on which env var is set).
2. `install` downloads `actions-runner-<os>-<arch>-<ver>.tar.gz` from the official GitHub release and extracts it into the target directory.
3. `configure` fetches a short-lived registration token from the appropriate `/orgs/{org}/actions/runners/registration-token` or `/repos/{owner}/{repo}/actions/runners/registration-token` endpoint, then invokes the binary's own `config.sh` with `--url`, `--token`, `--name`, `--labels`, `--runnergroup`, `--unattended`, and `--replace` (omitted when `--no-replace` is passed).
4. `start --service` runs the binary's `svc.sh install [<service_user>] && svc.sh start` (launchd on macOS, systemd on Linux under a verified non-root service user). Without `--service`, the CLI `exec`s `run.sh` in the foreground (refusing root / non-empty `RUNNER_ALLOW_RUNASROOT`).
5. `stop` runs `svc.sh stop && svc.sh uninstall` for service-mode runners.
6. `status` lists runners at the configured scope via the GitHub API.
7. `labels` inspects, adds, replaces, or removes custom labels on a named runner via the GitHub API.
8. `remove` looks up a runner by name and calls `DELETE` on the GitHub API.

## CI Pipelines

Twelve GitHub Actions workflows (10 CI workflows + 1 scheduled fleet heartbeat
+ 1 manual hosted job-image pilot) guard the repository. The Python CI workflows
use `uv` and run the same commands locally and in CI (no Poetry, no custom
pipeline runner).

| Workflow | Check context(s) | Required on `main` | What it does |
|---|---|---|---|
| **Lint** (`lint.yml`) | `lint` | Yes | `uv run ruff check .` + `uv run ruff format --check .` |
| **Test** (`test.yml`) | `test (3.11)`, `test (3.12)`, `test (3.13)` | Yes (all 3 legs) | `uv run pytest` across Python 3.11, 3.12, 3.13 |
| **Coverage** (`coverage.yml`) | `coverage` | Yes | `uv run pytest --cov=... --cov-fail-under=95` + drift guard |
| **Build** (`build.yml`) | `build` | Yes | `uv build` + entry-point verification |
| **archgate** (`archgate.yml`) | `archgate` | Yes | `archgate check` against `.archgate/adrs/*.rules.ts` |
| **pr-issue-link** (`pr-issue-link.yml`) | `pr-issue-link` | Yes | PR body must contain `Closes #N` / `Fixes #N` / `Resolves #N` |
| **ty** (`ty.yml`) | `ty` | Yes | `uv run ty check github_runners_for_repo` |
| **deptry-pip-audit** (`deptry-pip-audit.yml`) | `deptry-pip-audit` | Yes | `uv run deptry .` + `uv run pip-audit` |
| **secrets-scan** (`secrets-scan.yml`) | `secrets-scan` | Optional (advisory) | `gitleaks detect` over full git history with `.gitleaks.toml` |
| **ci-images** (`ci-images.yml`) | `ci-images validate (<platform>)`, `ci-images publish` | No (PR validation and push release) | Multi-arch runner/job image validation and immutable publishing |
| **ci-base-job-smoke** (`ci-base-job-smoke.yml`) | `ci-base-job smoke (<platform>)` | No (manual pilot) | Hosted job-container contract pilot; platform input defaults to AMD64 |
| **runner-health** (`runner-health.yml`) | `heartbeat (<tier>)` | Scheduled / manual | 15-minute self-hosted tier liveness, isolation & starvation probe |

The 8 required logical gates report **10 required branch-protection status-check
contexts** (`test` expands to its three Python matrix legs); `secrets-scan` runs
on every PR as an optional advisory check. See
[`docs/branch-protection.md`](docs/branch-protection.md) for the exact policy
and audit log.

### Run pipelines locally

```bash
# Install archgate + project deps (one-time)
uv tool install archgate
uv sync
uvx pre-commit install --hook-type pre-commit --hook-type pre-push

# Mirror all 8 required logical gates locally
uvx pre-commit run --all-files                    # 6 fast hooks
uvx pre-commit run --hook-stage pre-push --all-files   # + coverage + deptry-pip-audit

# Or run tools directly
uv run ruff check .              # Lint
uv run ruff format .             # Format
uv run pytest                    # Tests
uv run pytest --cov=github_runners_for_repo --cov-fail-under=95
uv run ty check github_runners_for_repo
uv run deptry .
uv run pip-audit
uv build                         # Build the wheel
archgate check                   # ADR compliance
```

See [`specs/PIPELINES.md`](specs/PIPELINES.md) for design rationale.

## Project Structure

```
github_runners_for_repo/   # Python package (CLI, config, GitHub API client, runner manager)
  scripts/                 # provision-host.sh (toolchain) + disk cleanup routine and its installer
scripts/                   # Host-side Colima x64 container-fleet provisioning (Dockerfile, entrypoint, provisioner)
tools/                     # check_pr_link.py, check_cov_threshold_drift.py, check_runner_tiers.py,
                           # check_runner_isolation.py, check_ci_base_job_registry.py, check_runner_tooling.py,
                           # ci_queue_probe.py, ci_overflow_watch.py, ci_overflow_verdict.py
tests/                     # Pytest suite (mocked unit tests + sandbox tests for shell scripts and probes)
specs/                     # Architecture and pipeline documentation
.archgate/                 # 9 ADRs + companion .rules.ts + archgate rule type definitions
.github/                   # CODEOWNERS + PR/issue templates + 12 workflows (10 CI + 1 heartbeat + 1 manual pilot)
```

## Development

```bash
uv sync                                                # Install all dependencies
uvx pre-commit run --all-files                         # Run the 6 fast pre-commit hooks
uvx pre-commit run --hook-stage pre-push --all-files   # Run pre-push hooks (coverage + deptry-pip-audit)
```

Or run tools directly:

```bash
uv run pytest             # Run tests
uv run pytest --cov       # Run tests with coverage
uv run ruff check .       # Lint
uv run ruff format .      # Format
```

## License

MIT
