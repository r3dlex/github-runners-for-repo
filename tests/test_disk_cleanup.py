"""Sandbox tests for the runner disk-cleanup routine.

These drive github_runners_for_repo/scripts/cleanup-host-disk.sh directly
against a throw-away runner home. They are the regression tests for the two
defects that made the routine destructive:

  - a tier-3 sweep could delete a LIVE job's checkout, because the age
    window collapsed to zero (removing the mtime backstop) and because the
    liveness filter only looked at the runner's own command line, which
    never holds the checkout;
  - an orphaned action watermark ("<version>.completed") bricked
    actions/checkout forever, because the sweep only removed directories
    and the runner skips the download when the watermark is present.

The script is SOURCED by these tests, not executed, so the sweep functions
can be driven in isolation without the system-level prune (journal, apt,
docker) running against the machine that hosts the test.
"""

from __future__ import annotations

import os
import platform
import select
import shlex
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "github_runners_for_repo"
    / "scripts"
    / "cleanup-host-disk.sh"
)

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "github_runners_for_repo"
    / "scripts"
    / "install-disk-cleanup.sh"
)

DAY = 86400.0

# The identity the fixtures use for a runner account.
#
# It is SYNTHETIC on purpose. The installer treats a ROOT-owned runner
# home specially — it looks for the runner service's unit and refuses
# when there is none — so a fixture built out of "the user that runs the
# test" asks a different question on a host where the tests run as root
# than on a laptop. The fleet's containerised runners run their jobs as
# root, and the suite was green on a laptop and red there for exactly
# this reason.
RUNNER_USER = "runneruser"


# An `id` stub for the installer.
#
# The installer asks `id` whether the user a runner service unit names
# EXISTS on this host — a unit can name an account that is not there,
# and that is not a user to chown anything to. The fixtures use a
# synthetic account, so the answer has to come from the sandbox and not
# from the host's passwd database: otherwise the test only passes on a
# host that happens to have an account with that name.
#
# The group query is answered too: the owner the installer resolves has
# to carry a group, and the account is not in the host's database.
def _id_stub(*users: str) -> str:
    """Build an `id` stub that recognizes only the given synthetic users."""
    if not users:
        raise ValueError("_id_stub requires at least one user")
    names = " | ".join(f"1:{user}:" for user in users)
    groups = " | ".join(f"2:-gn:{user}" for user in users)
    return (
        'id() { case "$#:${1:-}:${2:-}" in '
        f"{names}) return 0 ;; "
        f"{groups}) printf '%s\\n' root ;; "
        "*) return 1 ;; "
        "esac; }; "
    )


SYNTHETIC_ID_STUB = _id_stub(RUNNER_USER)


def _make_runnable(binary: Path) -> None:
    """Make a COPIED binary executable on macOS.

    A copy of an Apple platform binary keeps its signature but is killed
    with SIGKILL the moment it is executed outside its original location:
    the platform loader refuses the relocated signed image, so the process
    dies before it can hold anything. The signature is removed and an
    ad-hoc one applied instead, which is what a locally built binary
    looks like.

    On Linux there is no such restriction, so the copy runs as it is.
    """
    if platform.system() != "Darwin":
        return
    subprocess.run(
        ["codesign", "--remove-signature", str(binary)],
        check=False,
        capture_output=True,
    )
    result = subprocess.run(
        ["codesign", "-s", "-", str(binary)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"could not sign {binary}: {result.stderr}"


def _age(path: Path, days: float) -> None:
    """Backdate a path and everything under it.

    The sweep decides "stale" with `find -newermt`, which looks at the
    directory AND its contents, so both have to be backdated for a fixture
    to look old.
    """
    stamp = time.time() - days * DAY
    for target in [path, *sorted(path.rglob("*"))]:
        os.utime(target, (stamp, stamp))


def _env(home: Path, tmp_path: Path) -> dict[str, str]:
    """Environment that pins the routine to the sandbox.

    Every threshold is 0, so `tier_for_pct` returns the top tier whatever
    the real disk usage is: the tests exercise the most aggressive sweep.
    """
    env = os.environ.copy()
    env.update(
        {
            "RUNNER_HOMES": str(home),
            "HOME_DIR": str(tmp_path),
            # No data mount: the work is scored on the filesystem that holds
            # the sandbox, which is what the percentages above assume.
            "DATA_MOUNT": str(tmp_path / "no-data-mount"),
            "TMP_DIR": str(tmp_path / "tmp"),
            "LOCK_FILE": str(tmp_path / "cleanup.lock"),
            "WATCH_PCT": "0",
            "ELEVATED_PCT": "0",
            "CRITICAL_PCT": "0",
            "TARGET_PCT": "0",
            "MAX_PASSES": "1",
        }
    )
    return env


def _sweep(
    home: Path,
    tmp_path: Path,
    tier: int = 3,
    dry_run: bool = False,
    collect: bool = True,
) -> str:
    """Run the sweep path of the routine over the sandbox runner home.

    This is the same sequence `main` runs: collect the live paths, prune the
    work tree at the given tier, then repair the orphaned action
    watermarks.

    `collect` controls the liveness scan. It is switched off in the tests
    that are about the AGE floor, so that a checkout can only survive
    because of its age and not because something else happens to be holding
    it — the two protections are proven independently.
    """
    source = f'source "$CLEANUP_SCRIPT"{" --dry-run" if dry_run else ""}'
    collect_cmd = "collect_inuse; " if collect else ""
    script = (
        f"{source}; "
        f"{collect_cmd}"
        'prune_runner_work "$RUNNER_HOME" "$TIER"; '
        'prune_orphan_action_markers "$RUNNER_HOME/_work/_actions"'
    )
    env = _env(home, tmp_path)
    env.update(
        {
            "CLEANUP_SCRIPT": str(SCRIPT),
            "RUNNER_HOME": str(home),
            "TIER": str(tier),
        }
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"sweep failed: {result.returncode}\n{result.stderr}"
    return result.stdout


def _sweep_caches(home: Path, tmp_path: Path, tier: int = 3, dry_run: bool = False) -> str:
    """Run the cache sweep of the routine over the sandbox home.

    The cache sweep is the one that reclaims the shared home: the download
    caches and the installed toolchain trees.
    """
    source = f'source "$CLEANUP_SCRIPT"{" --dry-run" if dry_run else ""}'
    script = f'{source}; prune_caches "$TIER"'
    env = _env(home, tmp_path)
    env.update({"CLEANUP_SCRIPT": str(SCRIPT), "TIER": str(tier)})
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"cache sweep failed: {result.returncode}\n{result.stderr}"
    return result.stdout


@pytest.fixture
def runner_home(tmp_path: Path) -> Path:
    home = tmp_path / "actions-runner-linux"
    (home / "_work").mkdir(parents=True)
    (tmp_path / "tmp").mkdir()
    return home


class TestActionWatermark:
    """BLOCKER 2: an orphaned watermark must never brick actions/checkout.

    The runner writes the watermark as a SIBLING of the version directory
    (_work/_actions/<owner>/<repo>/v1.completed next to .../v1/). The
    version directory is a directory, so a sweep that prunes directories
    leaves the watermark behind — and the runner then skips the download
    with the action manifest missing, forever.
    """

    def test_pruned_version_takes_its_watermark_with_it(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        actions = runner_home / "_work" / "_actions" / "owner" / "repo"
        version = actions / "v1"
        version.mkdir(parents=True)
        marker = actions / "v1.completed"
        marker.write_text("")
        _age(actions, 30)

        _sweep(runner_home, tmp_path, collect=False)

        assert not version.exists(), "the stale action version should be pruned"
        assert not marker.exists(), (
            "the watermark of a pruned action version must be removed with it, "
            "otherwise actions/checkout skips the download forever"
        )

    def test_watermark_survives_while_its_version_directory_exists(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        actions = runner_home / "_work" / "_actions" / "owner" / "repo"
        version = actions / "v2"
        version.mkdir(parents=True)
        marker = actions / "v2.completed"
        marker.write_text("")

        _sweep(runner_home, tmp_path, collect=False)

        assert version.exists()
        assert marker.exists(), (
            "a watermark whose version directory is still there is doing its "
            "job and must not be removed"
        )

    def test_orphan_watermark_from_an_earlier_run_is_repaired(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        actions = runner_home / "_work" / "_actions" / "owner" / "repo"
        actions.mkdir(parents=True)
        marker = actions / "v3.completed"
        marker.write_text("")

        _sweep(runner_home, tmp_path, collect=False)

        assert not marker.exists(), (
            "a watermark whose version directory is already gone is the brick "
            "this routine has to repair"
        )


class TestTier3Floor:
    """BLOCKER 1: a tier-3 sweep must never delete a live job's checkout."""

    def test_recent_checkout_survives_tier3(self, runner_home: Path, tmp_path: Path) -> None:
        checkout = runner_home / "_work" / "recent-repo"
        checkout.mkdir()
        (checkout / "file.txt").write_text("work in progress")

        # The liveness scan is off: the checkout survives because of the
        # age floor, not because something happens to be holding it.
        _sweep(runner_home, tmp_path, tier=3, collect=False)

        assert checkout.exists(), (
            "the tier-3 age floor must keep a checkout the runner is still writing to"
        )

    def test_live_checkout_held_by_a_process_is_not_pruned(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        checkout = runner_home / "_work" / "live-repo"
        checkout.mkdir()
        # Old enough that only the liveness check can save it.
        _age(checkout, 30)

        # actions/runner never changes its own working directory: the
        # checkout is held by the CHILD it spawned, whose cwd is the
        # checkout. This is what the /proc scan has to find.
        holder = subprocess.Popen(["sleep", "30"], cwd=checkout)
        try:
            time.sleep(0.5)
            output = _sweep(runner_home, tmp_path, tier=3)
        finally:
            holder.terminate()
            holder.wait()

        assert checkout.exists(), (
            f"a checkout held by a live process must never be pruned: {output}"
        )

    def test_stale_unused_checkout_is_still_pruned_at_tier3(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        checkout = runner_home / "_work" / "abandoned-repo"
        checkout.mkdir()
        _age(checkout, 30)

        _sweep(runner_home, tmp_path, tier=3)

        assert not checkout.exists(), (
            "the age floor must not stop the sweep from reclaiming an abandoned checkout"
        )


class TestDryRun:
    """MAJOR 3: --dry-run has to be dry."""

    def test_dry_run_removes_nothing(self, runner_home: Path, tmp_path: Path) -> None:
        checkout = runner_home / "_work" / "abandoned-repo"
        checkout.mkdir()
        _age(checkout, 30)

        output = _sweep(runner_home, tmp_path, tier=3, dry_run=True, collect=False)

        assert checkout.exists(), "--dry-run must not remove anything"
        assert "would prune" in output


class TestRunnerPathFile:
    """MAJOR 5: the install directory belongs in .path exactly once.

    The membership test used to be a colon-delimited token match against
    the whole file while the installer writes one entry per line, so the
    entry never matched and was prepended again on every single run (three
    lines, then four, then five).
    """

    @staticmethod
    def _update(home: Path, install_path: Path) -> None:
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(home),
                "INSTALL_PATH": str(install_path),
                # The unit directory is moved out of systemd's way: an
                # install that changes the install path while leaving the
                # units in a live systemd directory is refused (it would
                # rewrite the live runner-disk-cleanup.service).
                "UNIT_DIR": str(home.parent / "units"),
            }
        )
        script = (
            'source "$INSTALLER"; '
            f"dir_owner() {{ echo {RUNNER_USER}; }}; "
            "dir_group() { echo root; }; "
            'as_user() { shift; "$@"; }; '
            "ensure_runner_path"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env={**env, "INSTALLER": str(INSTALLER)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"ensure_runner_path failed: {result.stderr}"

    def test_install_dir_is_added_exactly_once(self, tmp_path: Path) -> None:
        home = tmp_path / "actions-runner-linux"
        home.mkdir()
        path_file = home / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")
        install_path = tmp_path / "opt" / "bin" / "runner-disk-cleanup.sh"
        install_path.parent.mkdir(parents=True)

        self._update(home, install_path)
        self._update(home, install_path)

        text = path_file.read_text()
        assert text.count(str(install_path.parent)) == 1, (
            f"the install directory must be added exactly once, got {text!r}"
        )
        # runsvc.sh does PATH=$(cat .path). One line, colon-joined, or the
        # newline glues the new dir to the first old entry and both leave PATH.
        assert text.count("\n") == 1 and text.endswith("\n"), text
        assert "/usr/local/bin:/usr/bin" in text

    def test_entry_inside_a_colon_joined_line_is_not_duplicated(self, tmp_path: Path) -> None:
        home = tmp_path / "actions-runner-linux"
        home.mkdir()
        path_file = home / ".path"
        install_path = tmp_path / "opt" / "bin" / "runner-disk-cleanup.sh"
        install_path.parent.mkdir(parents=True)
        # The format the runners actually have: several directories on one
        # colon-joined line.
        path_file.write_text(f"{install_path.parent}:/usr/bin\n")

        self._update(home, install_path)

        lines = path_file.read_text().splitlines()
        assert lines == [f"{install_path.parent}:/usr/bin"], (
            f"an entry that is already there must not be added again, got {lines}"
        )

    def test_the_colon_joined_line_of_the_live_runners_survives(self, tmp_path: Path) -> None:
        """A line is never dropped because one of its fragments is missing.

        The live runners carry a colon-joined line whose fragments
        (/usr/games, /usr/local/games, /snap/bin) do not exist on the
        Colima VM. A cleanup that pruned "missing" fragments — or a whole
        line because a fragment was missing — would silently strip PATH
        entries the runners are supposed to have.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()
        path_file = home / ".path"
        joined = "/usr/games:/usr/local/games:/snap/bin"
        path_file.write_text(f"{joined}\n")
        install_path = tmp_path / "opt" / "bin" / "runner-disk-cleanup.sh"
        install_path.parent.mkdir(parents=True)

        self._update(home, install_path)

        text = path_file.read_text()
        assert joined in text, f"the colon-joined fragments must survive the install, got {text!r}"
        assert text.startswith(str(install_path.parent) + ":"), text

    def test_a_fragment_with_glob_characters_is_not_taken_for_present(self, tmp_path: Path) -> None:
        """The membership test must compare FIXED strings.

        The fragment was interpolated into a `case` pattern, so it was a
        glob: the install directory "opt[1]" made the pattern match the
        DIFFERENT directory "opt1", the entry was judged to be there
        already, and the runner never got the routine on its PATH.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()
        path_file = home / ".path"
        install_path = tmp_path / "opt[1]" / "bin" / "runner-disk-cleanup.sh"
        install_path.parent.mkdir(parents=True)
        # A DIFFERENT directory whose name the glob would match.
        path_file.write_text(f"{tmp_path / 'opt1' / 'bin'}\n")

        self._update(home, install_path)

        content = path_file.read_text()
        assert str(install_path.parent) in content, (
            f"the install directory must be added: {content!r}"
        )

    def test_a_missing_install_directory_is_not_added(self, tmp_path: Path) -> None:
        """The guarantee has to be alive: a dead entry helps nobody.

        The install directory is what the runner resolves the routine by,
        so it has to exist before it goes into a .path file.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()
        path_file = home / ".path"
        path_file.write_text("/usr/local/bin\n")
        install_path = tmp_path / "verify" / "missing" / "runner-disk-cleanup.sh"

        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(home),
                "INSTALL_PATH": str(install_path),
                "UNIT_DIR": str(home.parent / "units"),
            }
        )
        script = (
            'source "$INSTALLER"; '
            f"dir_owner() {{ echo {RUNNER_USER}; }}; "
            "dir_group() { echo root; }; "
            'as_user() { shift; "$@"; }; '
            "ensure_runner_path"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env={**env, "INSTALLER": str(INSTALLER)},
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, f"ensure_runner_path failed: {result.stderr}"
        assert path_file.read_text() == "/usr/local/bin\n", (
            "a directory that does not exist must not go into a .path file"
        )
        assert "does not exist" in result.stdout, f"the skip has to be logged, got {result.stdout}"


def _installer(overrides: dict[str, str], command: str) -> subprocess.CompletedProcess[str]:
    """Source the installer with the given environment overrides.

    Every knob the installer reads is removed from the inherited
    environment first, so a test can assert what happens when the
    operator did NOT set it.
    """
    env = os.environ.copy()
    for knob in (
        "SANDBOX",
        "SANDBOX_ROOT",
        "RUNNER_HOMES",
        "HOME_DIR",
        "DATA_MOUNT",
        "INSTALL_PATH",
        "UNIT_DIR",
        "SYSTEMD_UNIT_DIRS",
    ):
        env.pop(knob, None)
    env.update(overrides)
    env["INSTALLER"] = str(INSTALLER)
    return subprocess.run(
        ["bash", "-c", command],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _bash_binaries() -> list[str]:
    """Distinct executable bash interpreters on this host (e.g. bash 5.x and /bin/bash 3.2)."""
    candidates: list[str] = []
    seen: set[Path] = set()
    for raw in (shutil.which("bash"), "/bin/bash"):
        if not raw:
            continue
        path = Path(raw)
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        candidates.append(str(path))
    assert candidates, "at least one bash binary must be available"
    return candidates


class TestResolvePath:
    """resolve_path is the canonicalizer every live-path guard compares against.

    A missing tail is collapsed lexically, so a symlink that enters the
    path only through that collapse — /etc is /private/etc on macOS, and
    a UNIT_DIR whose ".."s climb back into /etc/systemd/system — has to
    be resolved by a further pass, or the guard accepts a run that
    rewrites a live unit directory.
    """

    def _resolve(self, cwd: Path, path: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["INSTALLER"] = str(INSTALLER)
        # The installer parses "$@" at the top level even when sourced, so
        # the path goes into the command string instead of a positional.
        return subprocess.run(
            [
                "bash",
                "-c",
                f'source "$INSTALLER"; resolve_path {shlex.quote(path)}',
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            cwd=cwd,
        )

    def test_a_symlink_entering_through_the_missing_tail_is_resolved(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        path = tmp_path / "missing" / ".." / "link" / "sub"

        result = self._resolve(tmp_path, str(path))

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(real / "sub")

    def test_a_dotdot_that_climbs_back_into_a_symlink_is_resolved(self, tmp_path: Path) -> None:
        real = tmp_path / "realetc"
        real.mkdir()
        link = tmp_path / "linketc"
        link.symlink_to(real)
        path = link / "missing" / ".." / "systemd" / "system"

        result = self._resolve(tmp_path, str(path))

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(real / "systemd" / "system")

    def test_a_fully_existing_symlink_still_resolves_in_one_pass(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)

        result = self._resolve(tmp_path, str(link / "sub"))

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(real / "sub")


class TestInstallerSandbox:
    """A sandbox run must never mutate the live fleet.

    The live defect: a verification that overrode INSTALL_PATH but not
    RUNNER_HOMES wrote the verification's install directory into the LIVE
    Colima runners' .path file, so every job on them started with a dead
    PATH entry. The installer now fails closed instead of guessing.
    """

    def test_sandbox_refuses_a_runner_home_outside_the_sandbox(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox"
        live = tmp_path / "actions-runner-linux"
        live.mkdir()
        path_file = live / ".path"
        path_file.write_text("/usr/local/bin\n")

        result = _installer(
            {
                "SANDBOX": "1",
                "SANDBOX_ROOT": str(sandbox),
                "RUNNER_HOMES": str(live),
                "INSTALL_PATH": str(sandbox / "bin" / "runner-disk-cleanup.sh"),
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "a sandbox run that reaches outside the sandbox root must fail closed"
        )
        assert "sandbox" in result.stdout.lower(), (
            f"the refusal has to say why, got {result.stdout}"
        )
        assert path_file.read_text() == "/usr/local/bin\n", (
            "the runner home outside the sandbox must not be touched"
        )

    def test_sandbox_refuses_an_install_path_outside_the_sandbox(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox"

        result = _installer(
            {
                "SANDBOX": "1",
                "SANDBOX_ROOT": str(sandbox),
                "INSTALL_PATH": "/usr/local/bin/runner-disk-cleanup.sh",
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "a sandbox run must not install into the host's /usr/local/bin"
        )
        assert "sandbox" in result.stdout.lower(), (
            f"the refusal has to say why, got {result.stdout}"
        )

    def test_sandbox_forces_the_runner_homes_into_the_sandbox(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox"

        result = _installer(
            {"SANDBOX": "1", "SANDBOX_ROOT": str(sandbox)},
            'source "$INSTALLER"; printf "HOMES=%s\\n" "${RUNNER_HOME_LIST[*]}"',
        )

        assert result.returncode == 0, result.stderr
        marked = [line for line in result.stdout.splitlines() if line.startswith("HOMES=")]
        assert marked, f"the runner homes have to be reported, got {result.stdout}"
        homes = marked[0][len("HOMES=") :].split()
        assert homes, "the sandbox must still have a runner home"
        for home in homes:
            assert str(sandbox) in home, f"{home} must live inside the sandbox"

    def test_sandbox_refuses_a_dotdot_escape(self, tmp_path: Path) -> None:
        """A missing component must not hide ".." from the containment check.

        /sandbox/missing/../../victim is /victim. The old resolver appended
        the missing tail unchanged, the string prefix check passed, and
        mkdir created the missing component and followed "..".
        """
        sandbox = tmp_path / "sandbox"
        victim = tmp_path / "victim"
        result = _installer(
            {
                "SANDBOX": "1",
                "SANDBOX_ROOT": str(sandbox),
                "UNIT_DIR": f"{sandbox}/missing/../../victim/units",
                "INSTALL_PATH": f"{sandbox}/missing/../../victim/bin/runner-disk-cleanup.sh",
                "RUNNER_HOMES": f"{sandbox}/missing/../../victim/runner",
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "a sandbox path that canonicalizes outside the sandbox must be refused"
        )
        assert "sandbox" in result.stdout.lower(), result.stdout
        assert not victim.exists(), "the escape must be refused before anything is created"

    def test_sandbox_prepare_refuses_a_dotdot_escape(self, tmp_path: Path) -> None:
        """The write itself re-checks. A path mutated after source must not mkdir out."""
        sandbox = tmp_path / "sandbox"
        victim = tmp_path / "victim"
        result = _installer(
            {"SANDBOX": "1", "SANDBOX_ROOT": str(sandbox)},
            'source "$INSTALLER"; '
            f'INSTALL_PATH="{sandbox}/missing/../../victim/bin/runner-disk-cleanup.sh"; '
            f'UNIT_DIR="{sandbox}/missing/../../victim/units"; '
            f'RUNNER_HOME_LIST=("{sandbox}/missing/../../victim/runner"); '
            "sandbox_prepare",
        )

        assert result.returncode != 0, result.stdout + result.stderr
        assert not victim.exists(), "sandbox_prepare must not create the escaped path"

    def test_sandbox_refuses_a_symlinked_root(self, tmp_path: Path) -> None:
        """A symlinked SANDBOX_ROOT must not become the containment root."""
        target = tmp_path / "victim"
        target.mkdir()
        link = tmp_path / "sandbox-link"
        link.symlink_to(target)

        result = _installer(
            {"SANDBOX": "1", "SANDBOX_ROOT": str(link)},
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, "a symlinked sandbox root must be refused"
        assert "symlink" in result.stdout.lower(), result.stdout
        assert not (target / "bin").exists()
        assert not (target / "systemd").exists()

    def test_sandbox_refuses_a_symlink_followed_by_dotdot(self, tmp_path: Path) -> None:
        """mkdir follows a symlink and then applies "..". Collapsing first hides the link."""
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        link = sandbox / "link"
        link.symlink_to(outside)

        result = _installer(
            {
                "SANDBOX": "1",
                "SANDBOX_ROOT": str(sandbox),
                "UNIT_DIR": f"{sandbox}/link/../units",
                "INSTALL_PATH": f"{sandbox}/link/../bin/runner-disk-cleanup.sh",
                "RUNNER_HOMES": f"{sandbox}/link/../runner",
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, result.stdout
        assert "symlink" in result.stdout.lower(), result.stdout
        assert not (outside / "units").exists()
        assert not (tmp_path / "units").exists()

    def test_a_dotdot_unit_dir_is_not_treated_as_isolated(self, tmp_path: Path) -> None:
        """A non-sandbox UNIT_DIR that canonicalizes onto systemd is live.

        The old resolver left the ".." in the missing tail, so
        is_systemd_unit_dir answered false and the run was accepted as
        isolated.
        """
        missing = tmp_path / "missing"
        ups = len(missing.parts) - 1
        unit = missing.joinpath(*([".."] * ups), "etc", "systemd", "system")

        result = _installer(
            {
                "UNIT_DIR": str(unit),
                "INSTALL_PATH": str(tmp_path / "bin" / "runner-disk-cleanup.sh"),
                "RUNNER_HOMES": str(tmp_path / "runner"),
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            f"{unit} canonicalizes to a live systemd directory and must be refused, "
            f"got {result.stdout}"
        )
        assert "systemd" in result.stdout.lower() or "live" in result.stdout.lower(), result.stdout

    def test_overriding_only_the_install_path_does_not_touch_the_live_runners(
        self, tmp_path: Path
    ) -> None:
        """The live incident, as a regression test.

        RUNNER_HOMES is not set, so the defaults point at the LIVE
        runners. The install directory is a verification directory, so
        without a guard this run would put that directory into the live
        runners' .path file.
        """
        result = _installer(
            {"INSTALL_PATH": str(tmp_path / "verify" / "sandbox" / "runner-disk-cleanup.sh")},
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "changing the install directory without naming the runner homes "
            "would write it into the LIVE runners' .path file"
        )
        assert "RUNNER_HOMES" in result.stdout, (
            f"the refusal has to name the knob the operator has to set, got {result.stdout}"
        )

    def test_naming_the_runner_homes_explicitly_is_not_enough(self, tmp_path: Path) -> None:
        """BLOCKER 2: the documented flow must not rewrite the live unit.

        The documentation told the operator that naming RUNNER_HOMES was
        enough to make a verification run safe. It is not: the unit
        directory was still the live /etc/systemd/system, so the run
        rewrote the LIVE runner-disk-cleanup.service to execute the
        verification's path. The live timer then failed on every tick and
        the root filesystem filled up.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()

        result = _installer(
            {
                "RUNNER_HOMES": str(home),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "UNIT_DIR": "/etc/systemd/system",
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "a run that changes the install path while its units still go "
            "to a live systemd directory must be refused"
        )
        assert "UNIT_DIR" in result.stdout, (
            f"the refusal has to name the knob the operator has to set, got {result.stdout}"
        )

    def test_a_fully_isolated_run_is_allowed(self, tmp_path: Path) -> None:
        """The guard must not block the legitimate isolated run.

        A verification run names the runner homes, the install path AND a
        unit directory that systemd does not read. Nothing live is
        touched, so it is allowed.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()

        result = _installer(
            {
                "RUNNER_HOMES": str(home),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "UNIT_DIR": str(tmp_path / "units"),
            },
            'source "$INSTALLER"',
        )

        assert result.returncode == 0, f"{result.stdout}{result.stderr}"

    def test_the_live_run_is_still_allowed(self, tmp_path: Path) -> None:
        """The live defaults are a coherent run and must not be refused."""
        result = _installer({}, 'source "$INSTALLER"')

        assert result.returncode == 0, f"{result.stdout}{result.stderr}"

    def test_overriding_only_the_runner_homes_is_refused(self, tmp_path: Path) -> None:
        """Naming RUNNER_HOMES alone still mutates the live fleet.

        The install path and the unit directory stay at their live
        defaults, so the run overwrites the live routine, rewrites the
        live unit and starts the live timer. The operator named a scratch
        home and believes the run is scoped to it.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()

        result = _installer(
            {"RUNNER_HOMES": str(home)},
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "changing only the runner homes would overwrite the LIVE routine "
            "and start the LIVE timer"
        )
        assert "RUNNER_HOMES" in result.stdout, (
            f"the refusal has to name the knob that was set, got {result.stdout}"
        )

    def test_systemd_unit_dirs_cannot_hide_the_live_unit_directory(self, tmp_path: Path) -> None:
        """An environment variable must not make /etc/systemd/system look non-live.

        SYSTEMD_UNIT_DIRS used to be the whole answer to "is this a live
        unit directory". Setting it to a sandbox path made the guard say
        no, and the run then rewrote the live unit.
        """
        home = tmp_path / "actions-runner-linux"
        home.mkdir()

        result = _installer(
            {
                "RUNNER_HOMES": str(home),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "UNIT_DIR": "/etc/systemd/system",
                "SYSTEMD_UNIT_DIRS": str(tmp_path / "fake-systemd"),
            },
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "SYSTEMD_UNIT_DIRS must not be able to hide the live unit directory"
        )
        assert "SYSTEMD_UNIT_DIRS" in result.stdout, (
            f"the refusal has to name the knob that hid the live directory, got {result.stdout}"
        )

    def test_units_outside_systemd_with_the_live_install_path_are_refused(
        self, tmp_path: Path
    ) -> None:
        """The mirror image: an isolated unit directory cannot enable the
        LIVE timer.

        The unit files would go somewhere systemd never reads, but the
        install path is still the live one, so the run would enable the
        LIVE runner-disk-cleanup.timer while the operator believes the run
        is isolated.
        """
        result = _installer(
            {"UNIT_DIR": str(tmp_path / "units")},
            'source "$INSTALLER"',
        )

        assert result.returncode != 0, (
            "a run that moves the units away from systemd but keeps the live "
            "install path must be refused"
        )
        assert "INSTALL_PATH" in result.stdout, (
            f"the refusal has to name the knob the operator has to set, got {result.stdout}"
        )

    def test_fix_runner_ownership_leaves_a_home_outside_the_sandbox_alone(
        self, tmp_path: Path
    ) -> None:
        """The ownership fix is a recursive chown — it stays in the sandbox."""
        sandbox = tmp_path / "sandbox"
        inside = sandbox / "actions-runner-linux"
        inside.mkdir(parents=True)
        outside = tmp_path / "actions-runner-linux"
        outside.mkdir()
        marker = outside / "keep-me"
        marker.write_text("untouched")

        result = _installer(
            {"SANDBOX": "1", "SANDBOX_ROOT": str(sandbox)},
            # SUDO is emptied so the test can never block on a password
            # prompt: the guard has to fire before any chown is attempted.
            f'source "$INSTALLER"; SUDO=""; RUNNER_HOME_LIST=("{outside}"); fix_runner_ownership',
        )

        assert "outside the sandbox" in result.stdout, (
            f"the ownership fix must refuse a home outside the sandbox, got {result.stdout}"
        )
        assert marker.exists(), "the home outside the sandbox must be left alone"


class TestTiers:
    """The tier ladder itself."""

    def test_tier3_uses_a_one_unit_floor_not_zero(self, tmp_path: Path) -> None:
        script = (
            'source "$CLEANUP_SCRIPT"; '
            'scaled_age "$BASE_STALE_HOURS" 3; '
            'scaled_age "$BASE_ACTIONS_DAYS" 3'
        )
        env = _env(tmp_path / "actions-runner-linux", tmp_path)
        env["CLEANUP_SCRIPT"] = str(SCRIPT)
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.split() == ["1", "1"], (
            "tier 3 must floor the age window at one unit, never zero"
        )

    def test_tier2_halves_the_window(self, tmp_path: Path) -> None:
        script = 'source "$CLEANUP_SCRIPT"; scaled_age "$BASE_STALE_HOURS" 2'
        env = _env(tmp_path / "actions-runner-linux", tmp_path)
        env["CLEANUP_SCRIPT"] = str(SCRIPT)
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == "3"


def _uv_tree(tmp_path: Path) -> tuple[Path, Path]:
    """Build a fake uv managed-Python tree.

    uv keeps its managed interpreters under
    ``<user home>/.local/share/uv/python/<tree>/bin/``, and the repair looks
    for them one level ABOVE the runner home, so the runner home has to sit
    in the same user home.

    Returns the runner home and the tree's bin directory.
    """
    user_home = tmp_path / "home"
    runner_home = user_home / "actions-runner-linux"
    runner_home.mkdir(parents=True)
    bin_dir = (
        user_home
        / ".local"
        / "share"
        / "uv"
        / "python"
        / "cpython-3.14.5-linux-aarch64-gnu"
        / "bin"
    )
    bin_dir.mkdir(parents=True)
    return runner_home, bin_dir


def _repair(runner_home: Path, tmp_path: Path, dry_run: bool = False) -> str:
    """Run repair_uv_interpreters against the fake tree."""
    env = _env(runner_home, tmp_path)
    env["CLEANUP_SCRIPT"] = str(SCRIPT)
    source = f'source "$CLEANUP_SCRIPT"{" --dry-run" if dry_run else ""}'
    result = subprocess.run(
        ["bash", "-c", f"{source}; repair_uv_interpreters"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"repair failed: {result.returncode}\n{result.stderr}"
    return result.stdout


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


class TestUvInterpreterRepair:
    """A managed interpreter that lost its execute bit breaks every uv call.

    uv inspects its managed interpreters when it resolves one for a job. A
    tree whose interpreter is mode 0444 makes that inspection fail with
    "Permission denied (os error 13)", which breaks CI on the fleet even
    though the interpreter itself is intact. It is not a disk-pressure
    problem, so the repair is not gated on the pressure tiers.
    """

    def test_non_executable_interpreter_is_repaired(self, tmp_path: Path) -> None:
        runner_home, bin_dir = _uv_tree(tmp_path)
        interp = bin_dir / "python3.14"
        interp.write_text("#!/bin/sh\n")
        interp.chmod(0o444)

        output = _repair(runner_home, tmp_path)

        assert _mode(interp) == 0o755, (
            f"the execute bit must be restored, mode is {oct(_mode(interp))}"
        )
        assert "restored the execute bit" in output

    def test_dry_run_reports_but_does_not_mutate(self, tmp_path: Path) -> None:
        runner_home, bin_dir = _uv_tree(tmp_path)
        interp = bin_dir / "python3.14"
        interp.write_text("#!/bin/sh\n")
        interp.chmod(0o444)

        output = _repair(runner_home, tmp_path, dry_run=True)

        assert _mode(interp) == 0o444, "--dry-run must not change the mode"
        assert "would restore the execute bit" in output

    def test_non_interpreter_file_is_left_alone(self, tmp_path: Path) -> None:
        runner_home, bin_dir = _uv_tree(tmp_path)
        other = bin_dir / "README"
        other.write_text("not an interpreter")
        other.chmod(0o444)

        _repair(runner_home, tmp_path)

        assert _mode(other) == 0o444, "a file that is not an interpreter must not be touched"

    def test_second_run_repairs_nothing(self, tmp_path: Path) -> None:
        runner_home, bin_dir = _uv_tree(tmp_path)
        interp = bin_dir / "python3.14"
        interp.write_text("#!/bin/sh\n")
        interp.chmod(0o444)

        _repair(runner_home, tmp_path)
        output = _repair(runner_home, tmp_path)

        assert "restored the execute bit" not in output, (
            "the repair must be idempotent: the second run has nothing to do"
        )

    def test_executable_interpreter_is_left_alone(self, tmp_path: Path) -> None:
        runner_home, bin_dir = _uv_tree(tmp_path)
        interp = bin_dir / "python3.14"
        interp.write_text("#!/bin/sh\n")
        interp.chmod(0o755)

        output = _repair(runner_home, tmp_path)

        assert _mode(interp) == 0o755
        assert "restored the execute bit" not in output

    def test_an_explicitly_named_owner_home_is_repaired(self, tmp_path: Path) -> None:
        """Every owner home is repaired, not only the runner homes' parents.

        The routine sweeps the owner home of every runner home AND the
        owner home that was named with HOME_DIR — the knob exists for a
        host whose runner home is not directly under the user's home.
        The uv trees of that home are reclaimed by the sweep, so their
        interpreters have to be repaired too: a tree whose interpreter
        lost the execute bit breaks every uv call on the host, and the
        repair is not a disk-pressure matter.
        """
        runner_home = tmp_path / "home" / "actions-runner-linux"
        runner_home.mkdir(parents=True)
        bin_dir = (
            tmp_path
            / ".local"
            / "share"
            / "uv"
            / "python"
            / "cpython-3.14.5-linux-aarch64-gnu"
            / "bin"
        )
        bin_dir.mkdir(parents=True)
        interp = bin_dir / "python3.14"
        interp.write_text("#!/bin/sh\n")
        interp.chmod(0o444)

        _repair(runner_home, tmp_path)

        assert _mode(interp) == 0o755, (
            f"the execute bit must be restored, mode is {oct(_mode(interp))}"
        )

    def test_a_relative_home_dir_is_repaired_even_after_cd_root(self, tmp_path: Path) -> None:
        """Relative HOME_DIR is normalized against $PWD before cd /."""
        runner_home = tmp_path / "home" / "actions-runner-linux"
        runner_home.mkdir(parents=True)
        owner = tmp_path / "owner"
        bin_dir = (
            owner
            / ".local"
            / "share"
            / "uv"
            / "python"
            / "cpython-3.14.5-linux-aarch64-gnu"
            / "bin"
        )
        bin_dir.mkdir(parents=True)
        interp = bin_dir / "python3.14"
        interp.write_text("#!/bin/sh\n")
        interp.chmod(0o444)

        env = _env(runner_home, tmp_path)
        env["HOME_DIR"] = "./owner/"
        env["CLEANUP_SCRIPT"] = str(SCRIPT)
        result = subprocess.run(
            ["bash", "-c", 'source "$CLEANUP_SCRIPT"; cd /; repair_uv_interpreters'],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"repair failed: {result.returncode}\n{result.stderr}"
        assert _mode(interp) == 0o755, (
            f"the execute bit must be restored after cd /, mode is {oct(_mode(interp))}"
        )


class TestNeverPruned:
    """Directories the sweep must never touch, whatever their age."""

    def test_self_update_staging_dir_is_never_pruned(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        staging = runner_home / "_work" / "_update"
        staging.mkdir(parents=True)
        (staging / "bin.2.334.0").mkdir()
        _age(staging, 30)

        _sweep(runner_home, tmp_path, tier=3, collect=False)

        assert staging.exists(), (
            "_work/_update is where the runner stages a self-update: deleting "
            "it mid-update aborts the copy and can leave a runner that cannot "
            "start"
        )

    def test_recent_worker_log_is_kept(self, runner_home: Path, tmp_path: Path) -> None:
        diag = runner_home / "_diag"
        diag.mkdir()
        worker_log = diag / "Worker_2026-10-28.log"
        worker_log.write_text("runner worker log")

        _sweep(runner_home, tmp_path, tier=3, collect=False)

        assert worker_log.exists(), (
            "the worker logs are the evidence for the 'assigned, zero steps' "
            "signature; they must not be wiped regardless of disk pressure"
        )

    def test_fresh_update_archive_is_kept(self, runner_home: Path, tmp_path: Path) -> None:
        archive = runner_home / "actions-runner-linux-x64-2.334.0.tar.gz"
        archive.write_text("runner archive")

        _sweep(runner_home, tmp_path, tier=1, collect=False)

        assert archive.exists(), (
            "the runner downloads its own update archive into the runner "
            "home; deleting a fresh one aborts the update it belongs to"
        )


class TestRunnerOwnerDerivation:
    """The owner of the runner home is only a proxy for the runner user.

    A root-owned runner home is the failure state the installer repairs. The
    owner of the directory cannot be the answer in that case: the recursive
    chown becomes a no-op and the write check trivially passes, so the
    install reports success while the non-root runner service still cannot
    write. The runner service's own unit names the real user.
    """

    @staticmethod
    def _resolve(
        tmp_path: Path, home_owner: str, unit_user: str | None
    ) -> subprocess.CompletedProcess[str]:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir(exist_ok=True)
        runner_home = tmp_path / "runner"
        runner_home.mkdir(exist_ok=True)
        if unit_user is not None:
            (unit_dir / "actions.runner.test.service").write_text(
                f"[Service]\nUser={unit_user}\nWorkingDirectory={runner_home}\n"
            )
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(runner_home),
                "UNIT_DIR": str(unit_dir),
                # The install path is a sandbox path as well: a run that
                # points the unit directory away from systemd while leaving
                # the install path at the live default is a mixed run and
                # is refused (see the installer's guard).
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "INSTALLER": str(INSTALLER),
            }
        )
        script = (
            'source "$INSTALLER"; '
            f"dir_owner() {{ echo {home_owner}; }}; "
            "dir_group() { echo root; }; "
            f"{SYNTHETIC_ID_STUB}"
            'runner_owner_and_group "${RUNNER_HOME_LIST[0]}"'
        )
        return subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_root_owned_home_uses_the_runner_service_user(self, tmp_path: Path) -> None:
        result = self._resolve(tmp_path, "root", RUNNER_USER)

        assert result.returncode == 0, result.stderr
        resolved = result.stdout.strip().splitlines()[-1].split()
        assert resolved[0] == RUNNER_USER, (
            f"a root-owned runner home must resolve to the runner service's user, got {resolved}"
        )

    def test_root_owned_home_without_a_unit_is_refused(self, tmp_path: Path) -> None:
        result = self._resolve(tmp_path, "root", None)

        assert result.returncode != 0, (
            "without a runner service unit the real user cannot be known, so "
            "the install must refuse rather than chown to root and report "
            "success"
        )
        # The refusal is on stderr: the function answers on stdout, and a
        # message on that stream is captured with the answer.
        assert "root-owned" in result.stderr and "root-owned" not in result.stdout

    def test_normal_owner_is_used_unchanged(self, tmp_path: Path) -> None:
        """A home that belongs to an ordinary account is left alone.

        The owner is a SYNTHETIC name, not the account that happens to
        run the test: on a host where the tests run as root the real
        account IS root, and root is the one owner the installer treats
        specially — it looks for the runner service's unit and refuses
        when there is none. A fixture built out of "whoever runs the
        test" therefore asks a different question on every host.
        """
        result = self._resolve(tmp_path, RUNNER_USER, None)

        assert result.returncode == 0, result.stderr
        resolved = result.stdout.strip().splitlines()[-1].split()
        assert resolved[0] == RUNNER_USER

    def test_service_unit_user_is_parsed_with_spaces(self, tmp_path: Path) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        runner_home = tmp_path / "runner"
        runner_home.mkdir(exist_ok=True)
        (unit_dir / "actions.runner.test.service").write_text(
            f"[Service]\nUser = {RUNNER_USER}\nWorkingDirectory={runner_home}\n"
        )
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(runner_home),
                "UNIT_DIR": str(unit_dir),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "INSTALLER": str(INSTALLER),
            }
        )
        script = f'source "$INSTALLER"; {SYNTHETIC_ID_STUB} runner_service_user "$RUNNER_HOMES"'
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.stdout.strip() == RUNNER_USER

    def test_runner_service_user_is_the_unit_for_that_home(self, tmp_path: Path) -> None:
        """The first unit on the host is not every runner's unit."""
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        home = tmp_path / "runner-b"
        home.mkdir()
        other = tmp_path / "runner-a"
        other.mkdir()
        (unit_dir / "actions.runner.a.service").write_text(
            f"[Service]\nUser=alice\nWorkingDirectory={other}\n"
        )
        (unit_dir / "actions.runner.b.service").write_text(
            f"[Service]\nUser=bob\nWorkingDirectory={home}\n"
        )
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(home),
                "UNIT_DIR": str(unit_dir),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "INSTALLER": str(INSTALLER),
                "HOME_UNDER_TEST": str(home),
            }
        )
        script = 'source "$INSTALLER"; id() { return 0; }; runner_service_user "$HOME_UNDER_TEST"'
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == "bob", (
            f"the unit whose WorkingDirectory is the runner home must win, got {result.stdout}"
        )

    def test_an_existing_root_owned_home_without_a_unit_fails_the_install(
        self, tmp_path: Path
    ) -> None:
        """The install itself refuses. Returning 1 from the helper is not enough
        if the caller warns and continues and then reports success.
        """
        runner = tmp_path / "runner"
        runner.mkdir()
        result = _installer(
            {
                "RUNNER_HOMES": str(runner),
                "INSTALL_PATH": str(tmp_path / "bin" / "runner-disk-cleanup.sh"),
                "UNIT_DIR": str(tmp_path / "units"),
            },
            'source "$INSTALLER"; '
            "dir_owner() { echo root; }; "
            "dir_group() { echo root; }; "
            "fix_runner_ownership",
        )

        assert result.returncode != 0, (
            "an existing root-owned home with no unit must fail the install"
        )
        assert "root-owned" in result.stdout


class TestInUseSnapshot:
    """NEW-7: the liveness check is re-evaluated, not a one-shot snapshot.

    The set of live paths is collected at the top of a pass. A job that
    picks up a checkout AFTER that snapshot is not in the set, so a sweep
    that decides on the snapshot alone deletes the checkout of a job that
    is running right now. The check therefore has to be re-run immediately
    before every destructive step.
    """

    @staticmethod
    def _sweep_with_late_liveness(home: Path, tmp_path: Path, live: Path, tier: int = 3) -> str:
        """Sweep in which `live` becomes held AFTER the pass snapshot.

        `collect_inuse` is replaced with a deterministic double: the first
        call — the snapshot taken at the top of the pass — reports nothing,
        every later call reports `live` as held by a running job. A sweep
        that decides on the snapshot alone removes the checkout; a sweep
        that re-collects immediately before the destructive step keeps it.
        """
        script = "\n".join(
            [
                'source "$CLEANUP_SCRIPT"',
                "_calls=0",
                "collect_inuse() {",
                "  _calls=$((_calls + 1))",
                '  if [ "$_calls" -ge 2 ]; then',
                '    INUSE_PATHS=("$LIVE_CHECKOUT")',
                "  else",
                "    INUSE_PATHS=()",
                "  fi",
                "}",
                "collect_inuse",
                'prune_runner_work "$RUNNER_HOME" "$TIER"',
            ]
        )
        env = _env(home, tmp_path)
        env.update(
            {
                "CLEANUP_SCRIPT": str(SCRIPT),
                "RUNNER_HOME": str(home),
                "TIER": str(tier),
                "LIVE_CHECKOUT": str(live),
            }
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"sweep failed: {result.stderr}"
        return result.stdout

    def test_a_checkout_that_becomes_live_after_the_snapshot_survives(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """A job that starts during the pass must keep its checkout."""
        checkout = runner_home / "_work" / "late-repo"
        checkout.mkdir()
        (checkout / "file.txt").write_text("work in progress")
        # Old enough that only the liveness check can save it.
        _age(checkout, 30)

        output = self._sweep_with_late_liveness(runner_home, tmp_path, checkout, tier=3)

        assert checkout.exists(), (
            "a checkout that a running job picked up during the sweep must "
            f"not be deleted: {output}"
        )

    def test_a_file_held_open_by_a_live_process_protects_the_checkout(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """Protection comes from HOLDING the path, not from naming it.

        The holder's working directory is somewhere else and its command
        line mentions nothing about the checkout: the only thing that ties
        it to the checkout is the open file descriptor, which is what the
        /proc (Linux) and lsof (macOS) scans look for.
        """
        checkout = runner_home / "_work" / "fd-repo"
        checkout.mkdir()
        target = checkout / "artifact.bin"
        target.write_text("build output")
        _age(checkout, 30)

        holder = subprocess.Popen(
            ["bash", "-c", 'exec 9<"$1"; sleep 30', "_", str(target)],
            cwd=tmp_path,
        )
        try:
            time.sleep(0.5)
            output = _sweep(runner_home, tmp_path, tier=3)
        finally:
            holder.terminate()
            holder.wait()

        assert checkout.exists(), (
            f"a checkout whose file is held open by a live process must not be pruned: {output}"
        )

    def test_a_process_that_only_names_the_path_does_not_protect_it(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The detection is not a command-line match.

        A process whose command line mentions the checkout but holds
        nothing open in it is not a live job. Documenting this pins the
        contract: protection comes from the working directory or an open
        descriptor, so the scan cannot be fooled into protecting a stale
        checkout by name.
        """
        checkout = runner_home / "_work" / "named-repo"
        checkout.mkdir()
        _age(checkout, 30)

        holder = subprocess.Popen(
            ["bash", "-c", "sleep 30", "_", str(checkout)],
            cwd=tmp_path,
        )
        try:
            time.sleep(0.5)
            output = _sweep(runner_home, tmp_path, tier=3)
        finally:
            holder.terminate()
            holder.wait()

        assert not checkout.exists(), (
            "a checkout that nothing holds open is prunable even when a "
            f"process mentions it on its command line: {output}"
        )


class TestSweepExclusions:
    """NEW-7: the runner's own directories are excluded BEFORE the prune.

    The exclusion is a `continue` in the candidate loop, so the directory
    is never handed to the pruner at all — not "offered and then skipped".
    """

    @staticmethod
    def _excluded(runner_home: Path) -> list[str]:
        return ["_tool", "_actions", "_temp", "_PipelineMapping", "_update"]

    def test_the_runner_s_own_directories_are_never_offered_to_the_pruner(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """Every excluded directory survives, and is never even considered.

        The directories are left empty on purpose: the routine prunes the
        CHILDREN of _temp, _tool and _actions by design (per-job temp dirs,
        tool cache, action versions), so only the roots themselves are
        excluded. An empty, stale root is exactly what the checkout loop
        would delete if the exclusion were missing.
        """
        for name in self._excluded(runner_home):
            directory = runner_home / "_work" / name
            directory.mkdir(parents=True, exist_ok=True)
            _age(directory, 30)

        output = _sweep(runner_home, tmp_path, tier=3)

        for name in self._excluded(runner_home):
            directory = runner_home / "_work" / name
            assert directory.exists(), f"{name} must never be pruned"
            assert str(directory) not in output, (
                f"{name} must be excluded before the destructive step, not "
                f"offered to it and skipped afterwards: {output}"
            )


def _managed_interpreter(home: Path, version: str = "3.11") -> Path:
    """A uv managed CPython tree under the sandbox home."""
    tree = home / ".local" / "share" / "uv" / "python" / f"cpython-{version}-linux-aarch64-gnu"
    (tree / "bin").mkdir(parents=True)
    interpreter = tree / "bin" / "python3"
    interpreter.write_text("#!/bin/sh\n")
    # The interpreter is executable, like the real one: the recency check
    # only looks at executables, and a fixture that is not one would not
    # exercise it.
    interpreter.chmod(0o755)
    return tree


def _mise_install(home: Path, version: str = "3.12") -> Path:
    """A mise-installed interpreter under the sandbox home."""
    install = home / ".local" / "share" / "mise" / "installs" / "python" / version
    (install / "bin").mkdir(parents=True)
    (install / "bin" / "python").write_text("#!/bin/sh\n")
    return install


def _rust_toolchain(home: Path, name: str = "stable-aarch64") -> Path:
    """A rustup toolchain under the sandbox home."""
    toolchain = home / ".rustup" / "toolchains" / name
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "bin" / "cargo").write_text("#!/bin/sh\n")
    return toolchain


class TestToolchainCaches:
    """The installed toolchain trees are what grows the root filesystem.

    The two Colima runners share ONE home, so every interpreter a job
    resolves is installed once and kept for every job that follows: ten
    managed CPythons, the mise installs and the rust toolchains were all
    still there while the routine swept only the download caches. The root
    filesystem filled up in spite of it.
    """

    def test_a_stale_managed_interpreter_is_pruned(self, runner_home: Path, tmp_path: Path) -> None:
        tree = _managed_interpreter(tmp_path)
        _age(tree, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not tree.exists(), (
            "a managed interpreter nobody has touched for months has to be "
            "reclaimed: it is what fills the root filesystem"
        )

    def test_a_stale_mise_install_is_pruned(self, runner_home: Path, tmp_path: Path) -> None:
        install = _mise_install(tmp_path)
        _age(install, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not install.exists(), "a stale mise install has to be reclaimed"

    def test_a_stale_rust_toolchain_is_pruned(self, runner_home: Path, tmp_path: Path) -> None:
        toolchain = _rust_toolchain(tmp_path)
        _age(toolchain, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not toolchain.exists(), "a stale rust toolchain has to be reclaimed"

    def test_a_fresh_managed_interpreter_survives(self, runner_home: Path, tmp_path: Path) -> None:
        """The age floor still protects a tree that was just installed."""
        tree = _managed_interpreter(tmp_path)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert tree.exists(), (
            "a managed interpreter that was just installed must survive: the "
            "next job that resolves it would have to download it again"
        )

    def test_a_managed_interpreter_held_by_a_live_process_survives(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The liveness guard applies to the toolchains as well.

        The interpreter of a running job is an open file of that job. A
        sweep that removed it would pull the interpreter out from under the
        process that is executing it.
        """
        tree = _managed_interpreter(tmp_path)
        _age(tree, 60)
        target = tree / "bin" / "python3"

        holder = subprocess.Popen(
            ["bash", "-c", 'exec 9<"$1"; sleep 30', "_", str(target)],
            cwd=tmp_path,
        )
        try:
            time.sleep(0.5)
            _sweep_caches(runner_home, tmp_path, tier=3)
        finally:
            holder.terminate()
            holder.wait()

        assert tree.exists(), "a toolchain a live process holds open must never be pruned"

    def test_the_toolchain_sweep_waits_for_real_pressure(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """Nothing is reclaimed while the disk is merely under watch.

        A miss costs a re-download of the whole toolchain, and the routine
        is meant to cost almost nothing while the disk is still fine. The
        toolchain trees are therefore only reclaimed from the elevated tier
        up.
        """
        tree = _managed_interpreter(tmp_path)
        _age(tree, 60)

        _sweep_caches(runner_home, tmp_path, tier=1)

        assert tree.exists(), (
            "the watch tier must not touch the installed toolchains: only a "
            "disk under real pressure justifies a re-download"
        )

    def test_the_user_site_packages_is_never_pruned(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The shims in ~/.local/bin depend on the site-packages.

        ruff, black and the archgate wrapper are installed into the user's
        site-packages and resolved by name. Removing it breaks every tool
        the runners resolve that way.
        """
        site_packages = tmp_path / ".local" / "lib" / "python3.11" / "site-packages"
        (site_packages / "pkg").mkdir(parents=True)
        (site_packages / "pkg" / "__init__.py").write_text("")
        _age(site_packages, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert site_packages.exists(), (
            "the user's site-packages must never be swept: the ~/.local/bin "
            "shims are installed into it"
        )


class TestCacheExclusions:
    """The caches that are not caches."""

    def test_the_playwright_browsers_are_never_pruned(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The E2E leg needs the exact browsers that were downloaded.

        ~/.cache/ms-playwright holds ~929 MB of chromium, headless shell
        and ffmpeg. The generic ~/.cache sweep only kept it while
        something inside it was fresh, so a few days without a browser
        install was enough for the tree to disappear — and the next E2E
        job then failed with "Executable doesn't exist at
        ~/.cache/ms-playwright/chromium-1208/...".
        """
        browsers = tmp_path / ".cache" / "ms-playwright" / "chromium-1208"
        browsers.mkdir(parents=True)
        (browsers / "chrome").write_text("binary")
        _age(browsers, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert browsers.exists(), (
            "the Playwright browsers must never be swept: the E2E leg needs "
            "the binaries that were downloaded"
        )

    def test_the_proto_download_cache_is_pruned(self, runner_home: Path, tmp_path: Path) -> None:
        """The protobuf download cache is a pure download cache."""
        cache = tmp_path / ".proto" / "cache"
        cache.mkdir(parents=True)
        (cache / "descriptor.bin").write_text("cache entry")
        _age(cache, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not cache.exists(), "the protobuf download cache has to be reclaimed"

    def test_a_cold_cache_is_still_pruned(self, runner_home: Path, tmp_path: Path) -> None:
        """The generic sweep still reclaims everything else under ~/.cache."""
        cache = tmp_path / ".cache" / "something-cold"
        cache.mkdir(parents=True)
        (cache / "entry").write_text("cache entry")
        _age(cache, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not cache.exists(), "a cold cache entry has to be reclaimed"


def _proto_tool(home: Path, lang: str = "node", version: str = "26.5.0") -> Path:
    """An installed proto tool, the shape proto puts on disk.

    proto installs its tools under ~/.proto/tools/<language>/<version>,
    and ~/.proto/bin holds symlinks into them.
    """
    tool = home / ".proto" / "tools" / lang / version
    (tool / "bin").mkdir(parents=True)
    (tool / "bin" / lang).write_text("binary")
    return tool


def _poetry_virtualenv(home: Path, name: str = "project-abc123") -> Path:
    """A poetry virtualenv, the shape poetry puts on disk.

    poetry keeps the virtualenvs it builds under
    ~/.cache/pypoetry/virtualenvs, next to the download caches.
    """
    venv = home / ".cache" / "pypoetry" / "virtualenvs" / name
    venv.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr\n")
    return venv


def _poetry_download_cache(home: Path) -> Path:
    """The download cache poetry keeps next to its virtualenvs."""
    artifacts = home / ".cache" / "pypoetry" / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / "entry").write_text("cache entry")
    return artifacts


class TestInstalledState:
    """What is installed state is not a download cache.

    A download cache is a pure download: a miss costs one fetch. An
    installed tree is not: a miss costs the whole tree again. The two
    used to be classified wrongly, in both directions.

    - ~/.proto/tools holds the INSTALLED proto toolchains (go, node,
      pnpm, python), and the sweep never touched them at all: 1.4 GB
      of installed state on the fleet host, growing without bound while
      the routine reported green. Only ~/.proto/cache - the download
      cache - was swept.

    - a poetry virtualenv is installed state too, but it lives under
      ~/.cache, so the generic download-cache sweep took it with the
      three-day window. The next job that used the project then had to
      resolve and install every dependency again.

    The installed trees get the toolchain window (a month by default,
    and only from the elevated tier up), the download caches keep the
    short one.
    """

    def test_a_stale_proto_tool_is_pruned(self, runner_home: Path, tmp_path: Path) -> None:
        """The installed proto tools are what fills the home directory."""
        tool = _proto_tool(tmp_path)
        _age(tool, 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not tool.exists(), (
            "an installed proto tool nobody has touched for months has to "
            "be reclaimed: it is installed state, not a download"
        )

    def test_the_proto_tools_wait_for_real_pressure(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The watch tier must not touch the installed state.

        A miss costs a re-install of the whole toolchain, and the routine
        is meant to cost almost nothing while the disk is still fine.
        """
        tool = _proto_tool(tmp_path)
        _age(tool, 60)

        _sweep_caches(runner_home, tmp_path, tier=1)

        assert tool.exists(), (
            "the watch tier must not touch the installed toolchains: only a "
            "disk under real pressure justifies a re-install"
        )

    def test_the_proto_download_cache_is_still_pruned(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The download cache keeps the 3-day cache window, not the 30-day toolchain one."""
        cache = tmp_path / ".proto" / "cache"
        cache.mkdir(parents=True)
        (cache / "descriptor.bin").write_text("cache entry")
        _age(cache, 10)

        _sweep_caches(runner_home, tmp_path, tier=1)

        assert not cache.exists(), "the protobuf download cache has to be reclaimed at 10d/tier=1"

    @pytest.mark.parametrize("tier", [1, 2])
    def test_a_ten_day_old_proto_tool_survives_before_critical_pressure(
        self, runner_home: Path, tmp_path: Path, tier: int
    ) -> None:
        """A 10-day-old proto tool survives both watch (30d) and elevated (15d) tiers."""
        tool = _proto_tool(tmp_path)
        _age(tool, 10)

        _sweep_caches(runner_home, tmp_path, tier=tier)

        assert tool.exists(), (
            "a 10-day-old installed proto tool must survive at watch (30d) and elevated (15d) tiers"
        )

    def test_a_poetry_virtualenv_is_not_swept_as_a_download_cache(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """A virtualenv is installed state, even though it lives in a cache.

        The generic sweep would take it with the three-day download
        window, at the WATCH tier: the next job that used the project
        would have to resolve and install every dependency again.
        """
        venv = _poetry_virtualenv(tmp_path)
        _age(tmp_path / ".cache" / "pypoetry", 60)

        _sweep_caches(runner_home, tmp_path, tier=1)

        assert venv.exists(), (
            "a poetry virtualenv is installed state, not a download: "
            "deleting it costs a full dependency resolution and install"
        )

    def test_a_stale_poetry_virtualenv_is_pruned_under_pressure(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """Under real pressure the installed state is reclaimed too."""
        venv = _poetry_virtualenv(tmp_path)
        _age(tmp_path / ".cache" / "pypoetry", 60)

        _sweep_caches(runner_home, tmp_path, tier=3)

        assert not venv.exists(), (
            "a poetry virtualenv nobody has touched for months has to be "
            "reclaimed under real pressure"
        )

    def test_the_poetry_download_cache_is_still_pruned(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The downloads poetry keeps next to the virtualenvs keep the 3-day window."""
        artifacts = _poetry_download_cache(tmp_path)
        _age(artifacts, 10)
        os.utime(tmp_path / ".cache" / "pypoetry", None)

        _sweep_caches(runner_home, tmp_path, tier=1)

        assert not artifacts.exists(), (
            "the poetry download cache has to be reclaimed at 10d/tier=1 even when "
            "~/.cache/pypoetry itself is fresh: a miss costs one fetch"
        )

    @pytest.mark.parametrize("tier", [1, 2])
    def test_a_ten_day_old_poetry_virtualenv_survives_while_sibling_artifacts_are_pruned(
        self, runner_home: Path, tmp_path: Path, tier: int
    ) -> None:
        """Installed virtualenvs keep the toolchain window while sibling downloads go.

        Even when ~/.cache/pypoetry itself has a fresh mtime, sweeping
        one directory at a time reclaims the 10-day-old download cache
        at tier 1 (3d) and tier 2 (1d) while keeping the 10-day-old
        virtualenv under the 30d/15d toolchain window.
        """
        venv = _poetry_virtualenv(tmp_path)
        artifacts = _poetry_download_cache(tmp_path)
        _age(venv, 10)
        _age(artifacts, 10)
        os.utime(tmp_path / ".cache" / "pypoetry", None)

        _sweep_caches(runner_home, tmp_path, tier=tier)

        assert venv.exists(), (
            "a 10-day-old poetry virtualenv must survive at watch (30d) and elevated (15d) tiers"
        )
        assert not artifacts.exists(), (
            "the 10-day-old poetry download cache must be reclaimed even when "
            "~/.cache/pypoetry itself has a fresh mtime"
        )


def _has_all_flag(calls: list[str]) -> bool:
    """True when any of the recorded calls carries docker's "all" flag.

    docker spells it "-a", "-af" or "--all" depending on the subcommand,
    so the flag is looked for as a whole word.
    """
    return any(flag in {"-a", "-af", "--all"} for call in calls for flag in call.split())


class TestDockerPruneScope:
    """The docker prune stays inside the promise the documentation makes.

    The routine runs on a daemon that hosts the user's own long-lived
    containers. Only DANGLING images and DANGLING build cache are removed:
    "docker builder prune -a" drops the whole unused build cache, which is
    ~12 GB on the fleet host and rebuilds every image from scratch.
    """

    @staticmethod
    def _run_with_standins(tmp_path: Path, command: str) -> list[str]:
        """Run a cleanup bash command with recording stand-ins for the host tools.

        The stand-ins for `rm`, `journalctl`, `apt-get` and `docker` record
        their arguments instead of doing anything, so the test never
        touches the machine it runs on.
        """
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        record = tmp_path / "calls.log"
        for name in ("docker", "rm", "journalctl", "apt-get"):
            stand_in = fake_bin / name
            stand_in.write_text(
                f'#!/bin/sh\nprintf "%s %s\\n" "{name}" "$*" >> "$CALL_RECORD"\nexit 0\n'
            )
            stand_in.chmod(0o755)

        env = _env(tmp_path / "runner", tmp_path)
        env.update(
            {
                "CLEANUP_SCRIPT": str(SCRIPT),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "CALL_RECORD": str(record),
            }
        )
        result = subprocess.run(
            ["bash", "-c", f'source "$CLEANUP_SCRIPT"; {command}'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{command} failed: {result.stderr}"
        if not record.exists():
            return []
        return record.read_text().splitlines()

    @classmethod
    def _prune_system(cls, tmp_path: Path, root_tier: int = 0) -> list[str]:
        return cls._run_with_standins(tmp_path, f"prune_system {root_tier}")

    @classmethod
    def _sweep_once(cls, tmp_path: Path, data_tier: int = 0, root_tier: int = 0) -> list[str]:
        return cls._run_with_standins(tmp_path, f"sweep_once {data_tier} {root_tier}")

    @staticmethod
    def _assert_dangling_docker_prune_only(calls: list[str]) -> None:
        image_calls = [c for c in calls if c.startswith("docker image prune")]
        builder_calls = [c for c in calls if c.startswith("docker builder prune")]
        assert image_calls, f"the dangling images have to be pruned: {calls}"
        assert not _has_all_flag(image_calls), (
            f"a tagged image belongs to the user and must not be removed: {calls}"
        )
        assert builder_calls, f"the dangling build cache has to be pruned: {calls}"
        assert not _has_all_flag(builder_calls), (
            f"only the DANGLING build cache may be removed: {calls}"
        )

    def test_only_dangling_images_are_pruned(self, tmp_path: Path) -> None:
        calls = self._prune_system(tmp_path)
        image_calls = [c for c in calls if c.startswith("docker image prune")]
        assert image_calls, f"the images have to be pruned: {calls}"
        assert not _has_all_flag(image_calls), (
            f"a tagged image belongs to the user and must not be removed: {calls}"
        )

    def test_the_whole_unused_build_cache_is_not_pruned(self, tmp_path: Path) -> None:
        calls = self._prune_system(tmp_path)
        builder_calls = [c for c in calls if c.startswith("docker builder prune")]
        assert builder_calls, f"the build cache has to be pruned: {calls}"
        assert not _has_all_flag(builder_calls), (
            f"only the DANGLING build cache may be removed: {calls}"
        )

    def test_no_container_is_ever_pruned(self, tmp_path: Path) -> None:
        calls = self._prune_system(tmp_path)
        assert not [c for c in calls if c.startswith("docker container prune")], (
            f"a stopped container is the user's state, not cache: {calls}"
        )

    @pytest.mark.parametrize("root_tier", [0, 3])
    def test_the_docker_prune_is_not_tier_gated(self, tmp_path: Path, root_tier: int) -> None:
        """The prune is deliberately not tier-gated.

        Docker's storage is neither the checkout disk nor the root
        filesystem's caches, so neither tier applies to it: the routine
        pruned it on every tick. What keeps that safe is the SCOPE -
        dangling objects only, and only the ones older than DOCKER_AGE -
        and not a tier. The parameter that carried the data tier was
        never read, and the comment promised a gate that was not there.
        """
        calls = self._prune_system(tmp_path, root_tier=root_tier)
        self._assert_dangling_docker_prune_only(calls)

    @pytest.mark.parametrize(("data_tier", "root_tier"), [(0, 0), (3, 0), (0, 3)])
    def test_the_docker_prune_does_not_take_the_data_tier(
        self, tmp_path: Path, data_tier: int, root_tier: int
    ) -> None:
        """Neither filesystem's tier governs the docker prune in sweep_once."""
        calls = self._sweep_once(tmp_path, data_tier=data_tier, root_tier=root_tier)
        self._assert_dangling_docker_prune_only(calls)


class TestProcCollector:
    """The two /proc collectors have to return the same set.

    The scan runs before every destructive step, so it has to be cheap:
    a readlink fork per open descriptor costs ~490 ms on the fleet host,
    which is minutes of lock time per pass. The fast collector reads the
    whole host with a handful of processes instead — but it may only
    return the same paths, or a live checkout could be deleted.
    """

    @staticmethod
    def _collect(
        home: Path,
        tmp_path: Path,
        function: str,
        *,
        proc_root: Path | None = None,
    ) -> list[str]:
        env = _env(home, tmp_path)
        env.update({"CLEANUP_SCRIPT": str(SCRIPT), "COLLECTOR": function})
        if proc_root is not None:
            env["PROC_ROOT"] = str(proc_root)
        script = (
            'source "$CLEANUP_SCRIPT"; '
            "INUSE_PATHS=(); "
            "EXEC_PATHS=(); "
            '"$COLLECTOR"; '
            'printf "%s\\n" "${INUSE_PATHS[@]:-}"'
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"collector failed: {result.stderr}"
        return sorted(line for line in result.stdout.splitlines() if line)

    def test_both_collectors_return_the_same_paths(self, runner_home: Path, tmp_path: Path) -> None:
        if not Path("/proc/self").exists():
            pytest.skip("the /proc collector only runs on Linux")

        checkout = runner_home / "_work" / "live-repo"
        checkout.mkdir(parents=True)
        target = checkout / "artifact.bin"
        target.write_text("build output")

        holder = subprocess.Popen(
            [
                "bash",
                "-c",
                'exec 9<"$1" && printf "ready\\n" && exec sleep 300',
                "_",
                str(target),
            ],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None and holder.stderr is not None
            ready_fds, _, _ = select.select([holder.stdout], [], [], 10.0)
            ready_line = holder.stdout.readline().strip() if ready_fds else ""
            if ready_line != "ready" or holder.poll() is not None:
                pre_exit = holder.poll()
                holder.terminate()
                try:
                    _out, err = holder.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    _out, err = holder.communicate()
                pytest.fail(
                    "holder subprocess did not open target descriptor before scan "
                    f"(exit={pre_exit}, ready={ready_line!r}, stderr={err!r})"
                )
            fast = self._collect(runner_home, tmp_path, "collect_inuse_proc_ls")
            slow = self._collect(runner_home, tmp_path, "collect_inuse_proc_readlink")
            assert holder.poll() is None, (
                "holder subprocess exited before both /proc scans completed "
                f"(returncode={holder.returncode})"
            )
        finally:
            holder.terminate()
            try:
                holder.wait(timeout=5)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait()
            if holder.stdout is not None:
                holder.stdout.close()
            if holder.stderr is not None:
                holder.stderr.close()

        resolved_target = str(target.resolve())
        resolved_cwd = str(tmp_path.resolve())
        assert fast == slow, f"the two collectors must return the same paths: {fast} != {slow}"
        assert any(resolved_target in path for path in fast), (
            f"the open descriptor must be found: {fast}"
        )
        assert resolved_cwd in fast, f"the holder working directory must be found: {fast}"

    def test_both_collectors_return_the_same_paths_against_synthetic_proc(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        checkout = runner_home / "_work" / "live-repo"
        checkout.mkdir(parents=True)
        target = checkout / "artifact.bin"
        target.write_text("build output")
        watched_exe = tmp_path / "toolchain" / "bin" / "worker"
        watched_exe.parent.mkdir(parents=True)
        watched_exe.write_text("")
        deleted_exe = tmp_path / "toolchain" / "bin" / "old-worker"
        watched_lib = tmp_path / "toolchain" / "lib" / "libworker.so"
        watched_lib.parent.mkdir(parents=True)
        watched_lib.write_text("")
        deleted_lib = tmp_path / "toolchain" / "lib" / "libold.so"

        proc = _fake_proc(tmp_path)
        pid1 = _fake_pid(proc, "101")
        (pid1 / "cwd").symlink_to(checkout.resolve())
        (pid1 / "exe").symlink_to(watched_exe.resolve())
        (pid1 / "fd").mkdir()
        (pid1 / "fd" / "3").symlink_to(target.resolve())
        (pid1 / "fd" / "4").symlink_to("/dev/null")
        (pid1 / "fd" / "5").symlink_to("socket:[4242]")
        (pid1 / "maps").write_text(
            f"7f000000-7f001000 r-xp 00000000 08:01 123 {watched_lib.resolve()}\n"
            f"7f001000-7f002000 r-xp 00000000 08:01 124 {deleted_lib.resolve()} (deleted)\n"
            "7f002000-7f003000 r-xp 00000000 08:01 125 /lib/libc.so.6\n"
        )

        pid2 = _fake_pid(proc, "202")
        (pid2 / "cwd").symlink_to("/usr")
        (pid2 / "exe").symlink_to(f"{deleted_exe.resolve()} (deleted)")
        (pid2 / "fd").mkdir()
        (pid2 / "fd" / "0").symlink_to("/dev/null")

        fast = self._collect(runner_home, tmp_path, "collect_inuse_proc_ls", proc_root=proc)
        slow = self._collect(runner_home, tmp_path, "collect_inuse_proc_readlink", proc_root=proc)

        expected = sorted(
            [
                str(checkout.resolve()),
                str(target.resolve()),
                str(watched_exe.resolve()),
                str(deleted_exe.resolve()),
                str(watched_lib.resolve()),
                str(deleted_lib.resolve()),
            ]
        )
        assert fast == slow, f"the two collectors must return the same paths: {fast} != {slow}"
        assert fast == expected, f"unexpected watched paths collected: {fast} != {expected}"


def _fake_proc(tmp_path: Path) -> Path:
    """A synthetic /proc for the liveness collectors.

    PROC_ROOT is the routine's own knob for the process filesystem. The
    liveness rules are the safety net of this routine, so they have to be
    provable on every platform — not only on the Linux fleet, where the
    real /proc happens to exist.
    """
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    return proc


def _fake_pid(proc: Path, pid: str, comm: str = "runner") -> Path:
    """A process directory in the synthetic /proc."""
    d = proc / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "comm").write_text(f"{comm}\n")
    return d


class TestExecutableLiveness:
    """BLOCKER 1: the executable of a live process must protect its tree.

    The liveness guard could not see a RUNNING executable: both
    collectors only read /proc/<pid>/cwd and /proc/<pid>/fd/*, and
    /proc/<pid>/exe is a magic symlink — the kernel keeps no descriptor
    for the executable image. The toolchain sweep deletes exactly that
    class of path (a managed CPython, a mise install, a rust toolchain),
    so the guard did not protect the paths this routine adds.
    """

    @staticmethod
    def _sweep_caches_with_proc(home: Path, tmp_path: Path, proc: Path, tier: int = 3) -> str:
        """Run the cache sweep against a synthetic /proc."""
        env = _env(home, tmp_path)
        env.update(
            {
                "CLEANUP_SCRIPT": str(SCRIPT),
                "TIER": str(tier),
                "PROC_ROOT": str(proc),
            }
        )
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$CLEANUP_SCRIPT"; collect_inuse; prune_caches "$TIER"',
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"cache sweep failed: {result.stderr}"
        return result.stdout

    def test_a_managed_interpreter_a_live_process_runs_survives(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The tree that a job is EXECUTING must never be swept.

        The interpreter of a running job is not an open file of that
        job: the kernel keeps no descriptor for the executable image, so
        /proc/<pid>/fd says nothing about it. Without reading
        /proc/<pid>/exe the sweep deletes the interpreter out from under
        the process that is running it, and every child the job spawns
        afterwards fails with ENOENT.
        """
        tree = _managed_interpreter(tmp_path)
        _age(tree, 60)
        target = tree / "bin" / "python3"

        proc = _fake_proc(tmp_path)
        pid = _fake_pid(proc, "4242")
        (pid / "exe").symlink_to(target)

        output = self._sweep_caches_with_proc(runner_home, tmp_path, proc)

        assert tree.exists(), (
            f"the managed interpreter a live process is running must never be swept: {output}"
        )

    @staticmethod
    def _exec_paths(proc: Path, home: Path, tmp_path: Path, collector: str) -> list[str]:
        env = _env(home, tmp_path)
        env.update({"CLEANUP_SCRIPT": str(SCRIPT), "PROC_ROOT": str(proc)})
        script = (
            'source "$CLEANUP_SCRIPT"; INUSE_PATHS=(); EXEC_PATHS=(); '
            '"$COLLECTOR"; printf "%s\\n" "${EXEC_PATHS[@]:-}"'
        )
        env["COLLECTOR"] = collector
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"collector failed: {result.stderr}"
        return [line for line in result.stdout.splitlines() if line]

    def test_both_collectors_see_the_executable_of_a_live_process(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """Both collectors have to look at /proc/<pid>/exe.

        The two collectors are proven to return the same set, so both
        have to read the executable — otherwise the fast collector would
        report a live interpreter as free and the slow one would protect
        it, and which one runs depends on whether the host has `ls`.
        """
        tree = _managed_interpreter(tmp_path)
        target = tree / "bin" / "python3"

        proc = _fake_proc(tmp_path)
        pid = _fake_pid(proc, "4242")
        (pid / "exe").symlink_to(target)

        for collector in ("collect_inuse_proc_ls", "collect_inuse_proc_readlink"):
            found = self._exec_paths(proc, runner_home, tmp_path, collector)
            assert str(target) in found, (
                f"{collector} must see the executable of a live process: {found}"
            )

    def test_a_symlink_target_containing_an_arrow_is_not_truncated(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """A path that contains " -> " must survive the collection.

        "ls -l" prints "name -> target", and the target was taken after
        the FIRST " -> " in the line. A target that itself contains
        " -> " was truncated, and a truncated path matches nothing — a
        silently broken liveness check.
        """
        weird = tmp_path / "weird -> dir"
        weird.mkdir()

        proc = _fake_proc(tmp_path)
        pid = _fake_pid(proc, "4242")
        (pid / "fd").mkdir()
        (pid / "fd" / "3").symlink_to(weird)

        env = _env(runner_home, tmp_path)
        env.update({"CLEANUP_SCRIPT": str(SCRIPT), "PROC_ROOT": str(proc)})
        script = (
            'source "$CLEANUP_SCRIPT"; INUSE_PATHS=(); EXEC_PATHS=(); '
            'collect_inuse_proc_ls; printf "%s\\n" "${INUSE_PATHS[@]:-}"'
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"collector failed: {result.stderr}"
        collected = [line for line in result.stdout.splitlines() if line]
        assert str(weird) in collected, (
            f"a target that contains ' -> ' must not be truncated: {collected}"
        )

    def test_a_running_interpreter_survives_the_toolchain_sweep(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The same rule, with a REAL process.

        The synthetic /proc proves the rule is implemented; this proves
        it end to end: the kernel points /proc/<pid>/exe at the binary
        the process is running, and the sweep has to leave that binary
        alone.
        """
        tree = _managed_interpreter(tmp_path)
        target = tree / "bin" / "python3"
        # A REAL interpreter, so the kernel's /proc/<pid>/exe names it.
        #
        # The interpreter that runs the tests is copied rather than a
        # system binary: /bin/sleep is a coreutils MULTICALL on some
        # hosts (cargo installs one, and /bin/sleep is a symlink to it),
        # and a multicall dispatches on the name of the executable it was
        # started under - a copy named "python3" is told to run a program
        # it does not have, exits 1, and the test fails while proving
        # nothing. On macOS framework builds (Homebrew, python.org),
        # bin/python3 is a launcher stub that execv()s Python.app outside
        # the tree, so copy the underlying framework executable when present.
        #
        # The content is copied and the mode set explicitly: copy2 also
        # copies the extended attributes, which a copy onto another
        # volume refuses.
        source_binary = Path(sys.executable)
        if platform.system() == "Darwin":
            framework_python = (
                Path(sys.base_prefix) / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
            )
            if framework_python.is_file():
                source_binary = framework_python
        shutil.copyfile(source_binary, target)
        target.chmod(0o755)
        _make_runnable(target)
        # The tree is aged AFTER the copy: a fresh file would survive the
        # sweep on its mtime alone and the test would prove nothing.
        _age(tree, 60)

        # A relocated interpreter computes its prefix from its own path,
        # and the copy has none - so point PYTHONHOME at the original
        # prefix/exec_prefix and expose LIBDIR for --enable-shared builds
        # that resolve libpython via RUNPATH/LD_LIBRARY_PATH (modern
        # uv-managed python-build-standalone statically links libpython).
        env = dict(os.environ, PYTHONHOME=f"{sys.base_prefix}:{sys.base_exec_prefix}")
        libdir = sysconfig.get_config_var("LIBDIR")
        if libdir:
            lib_var = "DYLD_LIBRARY_PATH" if platform.system() == "Darwin" else "LD_LIBRARY_PATH"
            existing = env.get(lib_var)
            env[lib_var] = f"{libdir}:{existing}" if existing else str(libdir)

        holder = subprocess.Popen(
            [str(target), "-S", "-c", "import time; print('ready', flush=True); time.sleep(30)"],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None and holder.stderr is not None
            ready_fds, _, _ = select.select([holder.stdout], [], [], 10.0)
            ready_line = holder.stdout.readline().strip() if ready_fds else ""
            if ready_line != "ready" or holder.poll() is not None:
                holder.terminate()
                try:
                    _out, err = holder.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    _out, err = holder.communicate()
                pytest.fail(
                    "the fixture binary did not reach ready state, so the test would prove "
                    f"nothing (exit={holder.returncode}, ready={ready_line!r}, stderr={err!r})"
                )
            # Age the tree AGAIN, now that the interpreter has started and
            # signaled readiness. Executing it updates its access time on
            # a filesystem mounted with relatime, and the "used recently"
            # rule would then keep the tree on its own. Re-aging ensures
            # liveness (not recency) is what preserves the tree.
            _age(tree, 60)
            output = _sweep_caches(runner_home, tmp_path, tier=3)
        finally:
            holder.terminate()
            try:
                holder.wait(timeout=5)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait()
            if holder.stdout is not None:
                holder.stdout.close()
            if holder.stderr is not None:
                holder.stderr.close()

        assert "used recently" not in output, (
            f"the fixture must be preserved by liveness, not recency: {output}"
        )
        assert tree.exists(), (
            f"the interpreter a live process is running must never be swept: {output}"
        )

    def test_a_toolchain_used_recently_is_not_swept(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """The second line of defence: a recently RUN interpreter is kept.

        The tree's mtime is the sweep's staleness signal and it says
        nothing about use. A toolchain that a job uses every day was
        installed months ago, so its mtime is old — and it is exactly
        what the sweep deletes. The interpreter's access time is the
        signal that says "it was run", and it is the only one that
        survives the process that ran it exiting.
        """
        tree = _managed_interpreter(tmp_path)
        interpreter = tree / "bin" / "python3"
        _age(tree, 60)
        # Executed just now: the access time is fresh, the mtime is not.
        now = time.time()
        os.utime(interpreter, (now, now - 60 * DAY))

        output = _sweep_caches(runner_home, tmp_path, tier=3)

        assert tree.exists(), (
            f"a toolchain whose interpreter was run today must not be reclaimed: {output}"
        )

    def test_an_interpreter_that_starts_during_the_sweep_survives(
        self, runner_home: Path, tmp_path: Path
    ) -> None:
        """A job that starts the interpreter before the delete keeps the tree.

        The sweep asks whether the tree is being executed, then re-reads
        the live processes immediately before the delete. A job that
        starts in between is absent from the first answer. The delete
        has to ask again, or it removes the interpreter the job is running.
        """
        tree = _managed_interpreter(tmp_path)
        _age(tree, 60)
        script = "\n".join(
            [
                'source "$CLEANUP_SCRIPT"',
                "collect_inuse() {",
                '  EXEC_PATHS=("$LIVE_TREE/bin/python3")',
                "  INUSE_PATHS=()",
                "}",
                'prune_caches "$TIER"',
            ]
        )
        env = _env(runner_home, tmp_path)
        env.update(
            {
                "CLEANUP_SCRIPT": str(SCRIPT),
                "TIER": "3",
                "LIVE_TREE": str(tree),
            }
        )

        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert tree.exists(), (
            f"an interpreter a job started during the sweep must not be deleted: {result.stdout}"
        )


class TestOwnerHomeSweep:
    """MEDIUM 1: every owner home is swept, not just the first one.

    The knob takes a LIST. A host with two runner homes owned by two
    different users has two owner homes, and sweeping only the first one
    left the second user's toolchains growing without bound while the
    routine reported green.
    """

    def test_the_toolchains_of_every_owner_home_are_swept(self, tmp_path: Path) -> None:
        owner_a = tmp_path / "owner-a"
        owner_b = tmp_path / "owner-b"
        home_a = owner_a / "actions-runner-linux"
        home_b = owner_b / "actions-runner-linux"
        home_a.mkdir(parents=True)
        home_b.mkdir(parents=True)

        tree_b = _managed_interpreter(owner_b)
        _age(tree_b, 60)

        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": f"{home_a} {home_b}",
                "HOME_DIR": str(owner_a),
                "DATA_MOUNT": str(tmp_path / "no-data-mount"),
                "TMP_DIR": str(tmp_path / "tmp"),
                "LOCK_FILE": str(tmp_path / "cleanup.lock"),
                "WATCH_PCT": "0",
                "ELEVATED_PCT": "0",
                "CRITICAL_PCT": "0",
                "TARGET_PCT": "0",
                "MAX_PASSES": "1",
                "CLEANUP_SCRIPT": str(SCRIPT),
                "TIER": "3",
            }
        )
        result = subprocess.run(
            ["bash", "-c", 'source "$CLEANUP_SCRIPT"; collect_inuse; prune_caches "$TIER"'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"cache sweep failed: {result.stderr}"

        assert not tree_b.exists(), (
            f"the owner home of the SECOND runner home must be swept too: {result.stdout}"
        )


class TestSystemPruneGuards:
    """MEDIUM 2: the system prune is guarded by activity, not by hope.

    The apt package index and the crash dumps live outside every watched
    root, so the in-use scan says nothing about them. They used to be
    dropped unconditionally, while the documentation promised that
    every destructive step is guarded.
    """

    @staticmethod
    def _prune_system(
        tmp_path: Path,
        comm: str | None,
        *,
        coredump_dir: Path | None = None,
    ) -> list[str]:
        """Run prune_system with recording stand-ins for the host tools.

        `rm`, `journalctl`, `apt-get` and `docker` record their arguments
        instead of doing anything, so the test never touches the machine
        it runs on.
        """
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        record = tmp_path / "calls.log"
        for name in ("docker", "rm", "journalctl", "apt-get"):
            stand_in = fake_bin / name
            stand_in.write_text(
                f'#!/bin/sh\nprintf "%s %s\\n" "{name}" "$*" >> "$CALL_RECORD"\nexit 0\n'
            )
            stand_in.chmod(0o755)

        proc = _fake_proc(tmp_path)
        if comm is not None:
            _fake_pid(proc, "4242", comm)

        env = _env(tmp_path / "runner", tmp_path)
        env.update(
            {
                "CLEANUP_SCRIPT": str(SCRIPT),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "CALL_RECORD": str(record),
                "PROC_ROOT": str(proc),
            }
        )
        if coredump_dir is not None:
            coredump_dir.mkdir(parents=True, exist_ok=True)
            env["COREDUMP_DIR"] = str(coredump_dir)
        result = subprocess.run(
            ["bash", "-c", 'source "$CLEANUP_SCRIPT"; prune_system 2'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"prune_system failed: {result.stderr}"
        if not record.exists():
            return []
        return record.read_text().splitlines()

    def test_the_apt_index_is_kept_while_a_package_manager_runs(self, tmp_path: Path) -> None:
        """A job that installs a package needs the index it installs FROM."""
        calls = self._prune_system(tmp_path, "apt-get")

        assert not [c for c in calls if "/var/lib/apt/lists" in c], (
            f"the apt index must not be dropped while apt is running: {calls}"
        )

    def test_the_apt_index_is_dropped_when_no_package_manager_runs(self, tmp_path: Path) -> None:
        """The guard is an activity check, not a permanent exemption."""
        calls = self._prune_system(tmp_path, "bash")

        assert [c for c in calls if "/var/lib/apt/lists" in c], (
            f"the apt index has to be reclaimed when nothing is installing: {calls}"
        )

    def test_a_coredump_being_written_is_kept(self, tmp_path: Path) -> None:
        """The kernel reports systemd-coredump as systemd-coredum.

        /proc/<pid>/comm holds 15 characters. The helper's name is 16, so
        a literal comparison against systemd-coredump never matches and
        the sweep deletes the dump it is writing.
        """
        dump_dir = tmp_path / "coredump"
        calls = self._prune_system(tmp_path, "systemd-coredum", coredump_dir=dump_dir)

        assert not [c for c in calls if str(dump_dir) in c], (
            f"a coredump being written must not be deleted: {calls}"
        )

    def test_crash_dumps_are_pruned_when_nothing_is_writing_one(self, tmp_path: Path) -> None:
        """The guard is an activity check, not a permanent exemption."""
        dump_dir = tmp_path / "coredump"
        calls = self._prune_system(tmp_path, "bash", coredump_dir=dump_dir)

        assert [c for c in calls if str(dump_dir) in c], (
            f"crash dumps have to be reclaimed when nothing is writing one: {calls}"
        )

    def test_a_fifteen_character_package_manager_name_still_guards(self, tmp_path: Path) -> None:
        """Truncating the comparison must not miss a name that already fits.

        unattended-upgrades is reported as unattended-upgr — exactly 15
        characters. The apt index still has to be kept while it runs.
        """
        calls = self._prune_system(tmp_path, "unattended-upgr")

        assert not [c for c in calls if "/var/lib/apt/lists" in c], (
            f"the apt index must not be dropped while unattended-upgrades runs: {calls}"
        )


class TestRunnerHomePaths:
    """LOW: a runner home is always an absolute path.

    A relative value makes every path derived from it relative as well,
    and the cache sweep would then delete paths relative to the unit's
    working directory (/).
    """

    def test_a_relative_runner_home_is_made_absolute(self, tmp_path: Path) -> None:
        env = _env(tmp_path / "actions-runner-linux", tmp_path)
        env.update({"CLEANUP_SCRIPT": str(SCRIPT), "RUNNER_HOMES": "relative/actions-runner"})
        result = subprocess.run(
            ["bash", "-c", 'source "$CLEANUP_SCRIPT"; printf "%s\\n" "${RUNNER_HOME_LIST[@]}"'],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        entries = [line for line in result.stdout.splitlines() if line]
        assert entries, "the runner home must be listed"
        for entry in entries:
            assert entry.startswith("/"), (
                f"a relative runner home would make the sweep delete paths relative to /: {entry}"
            )

    def test_resolve_knob_path_from_root_trailing_dot_and_whitespace(self, tmp_path: Path) -> None:
        runner_home = tmp_path / "owner" / "actions-runner-linux"
        env = _env(runner_home, tmp_path)
        env.update(
            {
                "CLEANUP_SCRIPT": str(SCRIPT),
                "RUNNER_HOMES": "tmp ./tmp/. /tmp/.",
                "HOME_DIR": "   ",
            }
        )
        script = "\n".join(
            [
                'source "$CLEANUP_SCRIPT"',
                'printf "list:%s\\n" "${RUNNER_HOME_LIST[@]}"',
                'printf "owners:%s\\n" "${OWNER_HOME_LIST[@]}"',
                'printf "home:%s\\n" "$HOME_DIR"',
                'for arg in "foo" "./foo/." "foo/./" "/." "/" "." "   "; do',
                '  printf "knob:%s\\n" "$(resolve_knob_path "$arg")"',
                "done",
            ]
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            cwd="/",
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert lines == [
            "list:/tmp",
            "list:/tmp",
            "list:/tmp",
            "owners:/",
            "home:/",
            "knob:/foo",
            "knob:/foo",
            "knob:/foo",
            "knob:/",
            "knob:/",
            "knob:/",
            "knob:",
        ], f"unexpected knob resolution output: {lines}"

    def test_whitespace_only_home_dir_is_skipped(self, tmp_path: Path) -> None:
        owner = tmp_path / "owner"
        runner_home = owner / "actions-runner-linux"
        env = _env(runner_home, tmp_path)
        env.update({"CLEANUP_SCRIPT": str(SCRIPT), "HOME_DIR": "   "})
        result = subprocess.run(
            ["bash", "-c", 'source "$CLEANUP_SCRIPT"; printf "%s\\n" "${OWNER_HOME_LIST[@]}"'],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [str(owner)], (
            f"whitespace-only HOME_DIR must be skipped: {result.stdout!r}"
        )


class TestUnitFileWrite:
    """LOW: the unit files are replaced, not truncated in place.

    `tee` truncates the live unit in place, and a daemon-reload that
    races the write loads a half-written unit. A rename(2) within the
    directory is atomic, so systemd only ever sees the complete unit.
    """

    def test_the_unit_files_are_replaced_atomically(self, tmp_path: Path) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        service = unit_dir / "runner-disk-cleanup.service"
        service.write_text("old content\n")

        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(tmp_path / "runner"),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
                "UNIT_DIR": str(unit_dir),
                "UNIT_FILE": str(service),
                "INSTALLER": str(INSTALLER),
            }
        )
        script = (
            # SUDO is emptied so the test can never block on a password
            # prompt: the unit files are written into a sandbox
            # directory, so no privilege is needed.
            'exec 9<"$UNIT_FILE"; source "$INSTALLER"; SUDO=""; install_units; '
            'printf "READER:"; cat <&9'
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"install_units failed: {result.stderr}"

        reader_output = result.stdout.split("READER:", 1)[-1]
        assert "old content" in reader_output, (
            "the unit file was truncated in place instead of replaced: a "
            f"reader that holds it open sees the new content: {reader_output!r}"
        )
        assert not list(unit_dir.glob(".runner-disk-cleanup.*")), (
            "the temporary unit files must be renamed away, not left behind"
        )

    def test_an_install_path_with_a_space_is_one_execstart_argument(self, tmp_path: Path) -> None:
        """A space in the install path must not split ExecStart.

        systemd splits an unquoted ExecStart on whitespace. The path is
        one program, so the unit has to quote it.
        """
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        install_path = tmp_path / "my dir" / "runner-disk-cleanup.sh"
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(tmp_path / "actions-runner-linux"),
                "INSTALL_PATH": str(install_path),
                "UNIT_DIR": str(unit_dir),
                "INSTALLER": str(INSTALLER),
            }
        )
        result = subprocess.run(
            ["bash", "-c", 'source "$INSTALLER"; SUDO=""; install_units'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        service = (unit_dir / "runner-disk-cleanup.service").read_text()
        assert f'ExecStart="{install_path}"' in service, (
            f"ExecStart must be one quoted argument, got:\n{service}"
        )

    def test_an_install_path_with_a_newline_is_refused(self, tmp_path: Path) -> None:
        """A newline in the install path must not inject unit directives.

        Quoting does not help: the newline is a new line in the unit
        file, so whatever follows it is a directive. The install is
        refused and no unit file is written.
        """
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        install_path = f"{tmp_path}/verify/runner-disk-cleanup.sh\nNice=0"
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(tmp_path / "actions-runner-linux"),
                "INSTALL_PATH": install_path,
                "UNIT_DIR": str(unit_dir),
                "INSTALLER": str(INSTALLER),
            }
        )
        result = subprocess.run(
            ["bash", "-c", 'source "$INSTALLER"; SUDO=""; install_units'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        service = unit_dir / "runner-disk-cleanup.service"
        assert result.returncode != 0, "a newline in INSTALL_PATH must be refused"
        assert "INSTALL_PATH" in result.stdout, (
            f"the refusal has to name the path, got {result.stdout}"
        )
        assert not service.exists(), "a refused install must not write the unit file"

    def test_an_install_path_with_a_quote_is_refused(self, tmp_path: Path) -> None:
        """A quote in the install path must not split ExecStart."""
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        install_path = f'{tmp_path}/verify/foo"bar/runner-disk-cleanup.sh'
        env = os.environ.copy()
        env.update(
            {
                "RUNNER_HOMES": str(tmp_path / "actions-runner-linux"),
                "INSTALL_PATH": install_path,
                "UNIT_DIR": str(unit_dir),
                "INSTALLER": str(INSTALLER),
            }
        )
        result = subprocess.run(
            ["bash", "-c", 'source "$INSTALLER"; SUDO=""; install_units'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        service = unit_dir / "runner-disk-cleanup.service"
        assert result.returncode != 0, "a quote in INSTALL_PATH must be refused"
        assert "INSTALL_PATH" in result.stdout, result.stdout
        assert not service.exists(), "a refused install must not write the unit file"


class TestSystemdUnitResolution:
    """`systemctl` unit commands must pass unit basenames and reject unit shadowing.

    On Ubuntu 24.04 (systemd 255), passing `/etc/systemd/system/foo.service`
    to `systemctl start` causes systemd to mangle the leading-slash path into
    an `etc-systemd-system-foo.service.mount` unit, failing the install.
    Both `enable_timer` and `run_once` verify `FragmentPath` by unit basename
    first so a higher-priority unit directory cannot silently shadow `UNIT_DIR`.
    """

    @staticmethod
    def _write_systemctl_stub(tmp_path: Path) -> tuple[Path, Path]:
        stub_dir = tmp_path / "bin"
        stub_dir.mkdir(exist_ok=True)
        log = tmp_path / "systemctl.log"
        stub = stub_dir / "systemctl"
        stub.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$STUB_SYSTEMCTL_LOG"\n'
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            "    -* ) ;;\n"
            '    */* ) printf "systemd-255: unit path %s mangled to .mount\\n" "$arg" >&2; exit 1 ;;\n'
            "  esac\n"
            "done\n"
            'if [ "${1:-}" = "show" ]; then\n'
            '  [ "${STUB_SHOW_RC:-0}" -eq 0 ] || exit "${STUB_SHOW_RC}"\n'
            '  for last in "$@"; do :; done\n'
            '  if [ -n "${STUB_FRAGMENT_OVERRIDE+x}" ]; then\n'
            '    printf "FragmentPath=%s\\n" "$STUB_FRAGMENT_OVERRIDE"\n'
            "  else\n"
            '    printf "FragmentPath=%s/%s\\n" "$STUB_FRAGMENT_DIR" "$last"\n'
            "  fi\n"
            "fi\n"
            "exit 0\n"
        )
        stub.chmod(0o755)
        return stub_dir, log

    @pytest.mark.parametrize("bash_bin", _bash_binaries())
    @pytest.mark.parametrize("unit_dir", ["/etc/systemd/system", "/run/systemd/system"])
    def test_enable_and_start_pass_unit_basenames_never_full_paths(
        self, tmp_path: Path, unit_dir: str, bash_bin: str
    ) -> None:
        stub_dir, log = self._write_systemctl_stub(tmp_path)
        env = os.environ.copy()
        for knob in (
            "SANDBOX",
            "SANDBOX_ROOT",
            "RUNNER_HOMES",
            "HOME_DIR",
            "DATA_MOUNT",
            "INSTALL_PATH",
            "UNIT_DIR",
            "SYSTEMD_UNIT_DIRS",
        ):
            env.pop(knob, None)
        env.update(
            {
                "PATH": f"{stub_dir}{os.pathsep}{env.get('PATH', '')}",
                "STUB_SYSTEMCTL_LOG": str(log),
                "STUB_FRAGMENT_DIR": unit_dir,
                "UNIT_DIR": unit_dir,
                "INSTALLER": str(INSTALLER),
            }
        )
        result = subprocess.run(
            [
                bash_bin,
                "-c",
                'source "$INSTALLER"; SUDO=""; enable_timer; run_once',
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        calls = log.read_text().splitlines()
        assert calls == [
            "daemon-reload",
            "show -p FragmentPath -- runner-disk-cleanup.timer",
            "enable --now runner-disk-cleanup.timer",
            "show -p FragmentPath -- runner-disk-cleanup.service",
            "start runner-disk-cleanup.service",
        ], f"systemctl must receive unit basenames only, got {calls}"

    @pytest.mark.parametrize(
        ("extra_env", "expected_msg"),
        [
            (
                {"STUB_FRAGMENT_DIR": "/etc/systemd/system"},
                "shadowing",
            ),
            (
                {"STUB_FRAGMENT_OVERRIDE": ""},
                "FragmentPath",
            ),
            (
                {"STUB_FRAGMENT_OVERRIDE": "relative/runner-disk-cleanup.timer"},
                "non-absolute FragmentPath",
            ),
            (
                {"STUB_SHOW_RC": "1"},
                "could not query systemd FragmentPath",
            ),
        ],
    )
    def test_shadowed_or_missing_fragment_path_fails_closed_before_enable_or_start(
        self, tmp_path: Path, extra_env: dict[str, str], expected_msg: str
    ) -> None:
        stub_dir, log = self._write_systemctl_stub(tmp_path)
        env = os.environ.copy()
        for knob in (
            "SANDBOX",
            "SANDBOX_ROOT",
            "RUNNER_HOMES",
            "HOME_DIR",
            "DATA_MOUNT",
            "INSTALL_PATH",
            "UNIT_DIR",
            "SYSTEMD_UNIT_DIRS",
        ):
            env.pop(knob, None)
        env.update(
            {
                "PATH": f"{stub_dir}{os.pathsep}{env.get('PATH', '')}",
                "STUB_SYSTEMCTL_LOG": str(log),
                "UNIT_DIR": "/run/systemd/system",
                "INSTALLER": str(INSTALLER),
                **extra_env,
            }
        )
        result = subprocess.run(
            ["bash", "-c", 'source "$INSTALLER"; SUDO=""; enable_timer; run_once'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode != 0, result.stdout + result.stderr
        assert expected_msg in result.stdout, result.stdout
        calls = log.read_text().splitlines()
        assert not any(c.startswith(("enable ", "start ")) for c in calls), calls

    def test_isolated_unit_dir_skips_systemctl_and_passes_configured_env_to_direct_status(
        self, tmp_path: Path
    ) -> None:
        stub_dir = tmp_path / "bin"
        stub_dir.mkdir()
        systemctl_stub = stub_dir / "systemctl"
        systemctl_stub.write_text('#!/bin/sh\nprintf "UNEXPECTED_SYSTEMCTL\\n" >&2\nexit 99\n')
        systemctl_stub.chmod(0o755)

        install_path = tmp_path / "isolated-bin" / "runner-disk-cleanup.sh"
        install_path.parent.mkdir(parents=True)
        status_record = tmp_path / "status-env.txt"
        install_path.write_text(
            "#!/bin/sh\n"
            'printf "ARGS=%s\\nHOMES=%s\\nHOME_DIR=%s\\nDATA_MOUNT=%s\\n" '
            '"$*" "${RUNNER_HOMES-UNSET}" "${HOME_DIR-UNSET}" "${DATA_MOUNT-UNSET}" '
            '> "$STATUS_RECORD"\n'
            "exit 0\n"
        )
        install_path.chmod(0o755)
        owner_home = tmp_path / "owner-home"
        owner_home.mkdir()
        unit_dir = tmp_path / "isolated-units"
        unit_dir.mkdir()

        env = os.environ.copy()
        for knob in ("SANDBOX", "SANDBOX_ROOT", "SYSTEMD_UNIT_DIRS"):
            env.pop(knob, None)
        env.update(
            {
                "PATH": f"{stub_dir}{os.pathsep}{env.get('PATH', '')}",
                "INSTALL_PATH": str(install_path),
                "UNIT_DIR": str(unit_dir),
                "INSTALLER": str(INSTALLER),
                "STATUS_RECORD": str(status_record),
            }
        )
        result = subprocess.run(
            [
                "bash",
                "-c",
                f'source "$INSTALLER" --runner-homes "" --home-dir {shlex.quote(str(owner_home))} '
                '--data-mount ""; SUDO=""; enable_timer; run_once',
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        recorded = status_record.read_text().splitlines()
        assert recorded == [
            "ARGS=--status",
            "HOMES=",
            f"HOME_DIR={owner_home.resolve()}",
            "DATA_MOUNT=",
        ], f"direct status verification must receive configured host env, got {recorded}"


class TestInstallerIdentity:
    """The installer has to switch to the RIGHT user, and fail closed.

    The runner service runs as a non-root user, and everything the
    installer leaves behind under a runner home has to belong to that
    user: a root-owned `.path` file or a group-readable `.credentials`
    file is exactly the class of defect this installer exists to repair.

    Behaviors pinned by this class:

    - the `.path` file is written as the runner service's user (named by
      the runner's unit), not as the owner of the runner home, using a
      `mktemp` temporary file created by that user in the runner home
      and preserving `0644` permissions;
    - the runner's service unit is looked for across systemd unit
      directories, not only in `UNIT_DIR` (and under `SANDBOX=1`,
      `runner_service_user` scans `UNIT_DIR` and `SYSTEMD_UNIT_DIRS`
      instead of `LIVE_SYSTEMD_UNIT_DIRS`);
    - a failure to tighten `.credentials` / `.credentials_rsaparams` to
      `0600` fails the install rather than warning, and symlinked
      credential files fail closed without modifying their targets;
    - work directories (`_work/_tool`, `_work/_temp`, `_work/_actions`)
      that cannot be created are reported rather than swallowed.
    """

    @staticmethod
    def _runner_unit(unit_dir: Path, runner_home: Path, user: str | None = None) -> None:
        unit_dir.mkdir(parents=True, exist_ok=True)
        if user is None:
            return
        (unit_dir / "actions.runner.test.service").write_text(
            f"[Service]\nUser={user}\nWorkingDirectory={runner_home}\n"
        )

    def _env(self, tmp_path: Path, **extra: str) -> dict[str, str]:
        """The environment of an entirely ISOLATED run.

        The installer refuses a run that mixes the live defaults with a
        sandbox value, so all three knobs are named: the runner homes,
        the unit directory and the install path. That is the shape of a
        verification run, and it touches nothing live.
        """
        env = os.environ.copy()
        for knob in ("SANDBOX", "SANDBOX_ROOT", "SYSTEMD_UNIT_DIRS", "HOME_DIR", "DATA_MOUNT"):
            env.pop(knob, None)
        env.update(
            {
                "RUNNER_HOMES": str(tmp_path / "runner"),
                "UNIT_DIR": str(tmp_path / "units"),
                "INSTALL_PATH": str(tmp_path / "verify" / "runner-disk-cleanup.sh"),
            }
        )
        env.update(extra)
        env["INSTALLER"] = str(INSTALLER)
        return env

    def test_the_path_file_is_written_as_the_runner_service_user(self, tmp_path: Path) -> None:
        """A root-owned runner home is the case this installer repairs.

        The `.path` file has to belong to the user the runner service
        runs as - the user named by the runner's own unit - and not to
        the owner of the runner home, which is root in exactly that
        case.
        """
        runner_home = tmp_path / "runner"
        runner_home.mkdir()
        path_file = runner_home / ".path"
        path_file.write_text("/usr/bin\n")
        unit_dir = tmp_path / "units"
        self._runner_unit(unit_dir, runner_home, RUNNER_USER)
        install_dir = tmp_path / "verify"
        install_dir.mkdir()
        record = tmp_path / "record.txt"
        users = tmp_path / "users.txt"

        env = self._env(
            tmp_path,
            RUNNER_HOMES=str(runner_home),
            UNIT_DIR=str(unit_dir),
            INSTALL_PATH=str(install_dir / "runner-disk-cleanup.sh"),
            RECORD=str(record),
            USERS=str(users),
        )
        script = (
            'source "$INSTALLER"; SUDO=""; '
            # The runner home is root-owned: the case the installer repairs.
            "dir_owner() { echo root; }; "
            "dir_group() { echo root; }; "
            f"{SYNTHETIC_ID_STUB}"
            'as_user() { printf "%s\\n" "$1" >> "$USERS"; '
            'printf "%s\\n" "$*" >> "$RECORD"; shift; "$@"; }; '
            "ensure_runner_path"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        recorded_users = users.read_text().splitlines()
        assert recorded_users and set(recorded_users) == {RUNNER_USER}, (
            f"the .path file has to be written as {RUNNER_USER}, got {recorded_users!r}"
        )
        recorded = record.read_text()
        assert "mktemp" in recorded, recorded
        assert "chmod -- 0644" in recorded, recorded
        assert "mv -f --" in recorded, recorded
        mode = path_file.stat().st_mode & 0o777
        assert mode == 0o644, f"the .path file must preserve 0o644 permissions, got {oct(mode)}"
        assert str(install_dir) in path_file.read_text()

    def test_the_runner_unit_is_found_in_the_systemd_unit_directories(self, tmp_path: Path) -> None:
        """The unit directory this run writes to is not the only place.

        The runner's own unit lives where systemd reads it. A run whose
        unit directory is elsewhere (an isolated verification) still has
        to find the unit that names the user the runner runs as.
        """
        runner_home = tmp_path / "runner"
        runner_home.mkdir()
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        live_units = tmp_path / "live-units"
        self._runner_unit(live_units, runner_home, RUNNER_USER)

        env = self._env(
            tmp_path,
            RUNNER_HOMES=str(runner_home),
            UNIT_DIR=str(unit_dir),
            LIVE_UNITS=str(live_units),
        )
        script = (
            'source "$INSTALLER"; SUDO=""; '
            f"{SYNTHETIC_ID_STUB}"
            'LIVE_SYSTEMD_UNIT_DIRS="$LIVE_UNITS"; '
            'runner_service_user "${RUNNER_HOME_LIST[0]}"'
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == RUNNER_USER, (
            f"the runner's unit has to be found where systemd reads it, got {result.stdout!r}"
        )

    def test_credentials_that_cannot_be_tightened_fail_the_install(self, tmp_path: Path) -> None:
        """The credentials must not be readable by other users.

        The host has other non-root users, and `chmod -R u+rwX` never
        removes group or other write. A failure to tighten
        `.credentials` was a warning, so the install reported success
        with credentials that every local user can read.
        """
        runner_home = tmp_path / "runner"
        (runner_home / "_work").mkdir(parents=True)
        (runner_home / ".credentials").write_text("secret\n")
        (runner_home / ".credentials_rsaparams").write_text("secret\n")

        env = self._env(tmp_path, RUNNER_HOMES=str(runner_home))
        script = (
            'source "$INSTALLER"; SUDO=""; '
            f"dir_owner() {{ echo {RUNNER_USER}; }}; "
            "dir_group() { echo root; }; "
            # The chown is not what is under test, and the test does not
            # run as root.
            "chown() { :; }; "
            "chmod() { "
            # Only the credential files themselves fail: the recursive
            # chmod has to work, or the test would prove something else.
            'case "$*" in */.credentials) return 1 ;; esac; '
            'command chmod "$@"; }; '
            "fix_runner_ownership"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        assert result.returncode != 0, (
            "credentials that cannot be tightened must fail the install: " + output
        )
        assert ".credentials" in output and "could not restrict" in output

    def test_the_work_directories_that_cannot_be_created_are_reported(self, tmp_path: Path) -> None:
        """A swallowed mkdir is a silent "assigned, zero steps".

        The runner creates `_work/_tool`, `_work/_temp` and
        `_work/_actions` itself, but it has to be able to: a root-owned
        one produces exactly the failure this installer repairs. The
        mkdir was swallowed with `|| true`, so nothing said so.
        """
        runner_home = tmp_path / "runner"
        (runner_home / "_work").mkdir(parents=True)
        # A FILE where the directory has to be: mkdir -p cannot create it.
        (runner_home / "_work" / "_tool").write_text("not a directory\n")

        env = self._env(tmp_path, RUNNER_HOMES=str(runner_home))
        script = (
            'source "$INSTALLER"; SUDO=""; '
            f"dir_owner() {{ echo {RUNNER_USER}; }}; "
            "dir_group() { echo root; }; "
            'as_user() { shift; "$@"; }; '
            "chown() { :; }; "
            "fix_runner_ownership"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        assert result.returncode == 0, output
        assert "WARN:" in output and "could not create" in output and "_tool" in output, (
            "a work directory that could not be created has to be reported: " + output
        )

    def test_the_path_temp_file_is_created_by_the_runner_user(self, tmp_path: Path) -> None:
        """The temp file must not be named after the installer.

        `$path_file.tmp.$$` is a name every local user can guess. The
        temp file is created in the runner home and renamed over the
        `.path` file, so its name has to be one the installer alone
        picked.
        """
        runner_home = tmp_path / "runner"
        runner_home.mkdir()
        path_file = runner_home / ".path"
        path_file.write_text("/usr/bin\n")
        path_file.chmod(0o644)
        unit_dir = tmp_path / "units"
        self._runner_unit(unit_dir, runner_home, RUNNER_USER)
        install_dir = tmp_path / "verify"
        install_dir.mkdir()
        record = tmp_path / "record.txt"
        users = tmp_path / "users.txt"

        env = self._env(
            tmp_path,
            RUNNER_HOMES=str(runner_home),
            UNIT_DIR=str(unit_dir),
            INSTALL_PATH=str(install_dir / "runner-disk-cleanup.sh"),
            RECORD=str(record),
            USERS=str(users),
        )
        script = (
            'source "$INSTALLER"; SUDO=""; '
            "dir_owner() { echo root; }; "
            "dir_group() { echo root; }; "
            f"{SYNTHETIC_ID_STUB}"
            'as_user() { printf "%s\\n" "$1" >> "$USERS"; '
            'printf "%s\\n" "$*" >> "$RECORD"; shift; "$@"; }; '
            "ensure_runner_path"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        recorded_users = users.read_text().splitlines()
        assert recorded_users and set(recorded_users) == {RUNNER_USER}, recorded_users
        recorded = record.read_text()
        assert "mktemp" in recorded, (
            f"the temp file has to be created with mktemp, the installer asked for: {recorded!r}"
        )
        assert str(runner_home) in recorded, (
            "the temp file has to be created in the runner home, so that the "
            f"rename is atomic, the installer asked for: {recorded!r}"
        )
        assert ".tmp." not in recorded, (
            f"the temp file must not be named after the installer: {recorded!r}"
        )
        mode = path_file.stat().st_mode & 0o777
        assert mode == 0o644, f"the .path file must preserve 0o644 permissions, got {oct(mode)}"

    def test_sandbox_runner_service_user_honors_systemd_unit_dirs(self, tmp_path: Path) -> None:
        sandbox_root = tmp_path / "sandbox"
        runner_home = sandbox_root / "runner"
        runner_home.mkdir(parents=True)
        unit_dir = sandbox_root / "units"
        unit_dir.mkdir()
        systemd_dir = sandbox_root / "systemd"
        self._runner_unit(systemd_dir, runner_home, RUNNER_USER)
        live_dir = tmp_path / "live-systemd"
        self._runner_unit(live_dir, runner_home, "nobody")

        env = self._env(
            tmp_path,
            SANDBOX="1",
            SANDBOX_ROOT=str(sandbox_root),
            RUNNER_HOMES=str(runner_home),
            UNIT_DIR=str(unit_dir),
            INSTALL_PATH=str(sandbox_root / "bin" / "runner-disk-cleanup.sh"),
            SYSTEMD_UNIT_DIRS=str(systemd_dir),
            LIVE_DIR=str(live_dir),
        )
        # Recognize `nobody` too so sub-case 2 proves LIVE_SYSTEMD_UNIT_DIRS
        # was ignored rather than failing because `id nobody` was stubbed out.
        script = (
            'source "$INSTALLER"; '
            f"{_id_stub(RUNNER_USER, 'nobody')}"
            'LIVE_SYSTEMD_UNIT_DIRS="$LIVE_DIR"; '
            'runner_service_user "${RUNNER_HOME_LIST[0]}"'
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip().splitlines()[-1] == RUNNER_USER, (
            "SANDBOX=1 must scan SYSTEMD_UNIT_DIRS instead of LIVE_SYSTEMD_UNIT_DIRS, "
            f"got {result.stdout!r}"
        )

        # Sub-case 2: empty UNIT_DIR, empty SYSTEMD_UNIT_DIRS, and a matching
        # unit (User=nobody) in LIVE_SYSTEMD_UNIT_DIRS must fail and ignore nobody.
        ignored_env = self._env(
            tmp_path,
            SANDBOX="1",
            SANDBOX_ROOT=str(sandbox_root),
            RUNNER_HOMES=str(runner_home),
            UNIT_DIR=str(unit_dir),
            INSTALL_PATH=str(sandbox_root / "bin" / "runner-disk-cleanup.sh"),
            SYSTEMD_UNIT_DIRS="",
            LIVE_DIR=str(live_dir),
        )
        ignored_result = subprocess.run(
            ["bash", "-c", script],
            env=ignored_env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert ignored_result.returncode != 0, (
            "SANDBOX=1 with empty UNIT_DIR/SYSTEMD_UNIT_DIRS must not fall back to "
            f"LIVE_SYSTEMD_UNIT_DIRS, got stdout={ignored_result.stdout!r} "
            f"stderr={ignored_result.stderr!r}"
        )
        assert "nobody" not in ignored_result.stdout, (
            f"SANDBOX=1 must ignore LIVE_SYSTEMD_UNIT_DIRS, got stdout={ignored_result.stdout!r}"
        )

    def test_symlinked_credentials_fail_closed_without_modifying_target(
        self, tmp_path: Path
    ) -> None:
        runner_home = tmp_path / "runner"
        (runner_home / "_work").mkdir(parents=True)
        outside_target = tmp_path / "outside-secret"
        outside_target.write_text("do-not-chmod\n")
        outside_target.chmod(0o644)
        (runner_home / ".credentials").symlink_to(outside_target)

        env = self._env(tmp_path, RUNNER_HOMES=str(runner_home))
        script = (
            'source "$INSTALLER"; SUDO=""; '
            f"dir_owner() {{ echo {RUNNER_USER}; }}; "
            "dir_group() { echo root; }; "
            "chown() { :; }; "
            "fix_runner_ownership"
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        assert result.returncode != 0, f"symlinked .credentials must fail closed: {output}"
        assert ".credentials" in output and "refusing symlinked credential file" in output
        assert (outside_target.stat().st_mode & 0o777) == 0o644, (
            "symlink target permissions must not be modified, "
            f"got {oct(outside_target.stat().st_mode & 0o777)}"
        )


# --------------------------------------------------------------- user switch
#
# The installer has to run commands as the user the runner service runs
# as: it creates the runner's work tree, writes the runner's .path file,
# and — above all — VERIFIES that the runner user can write into that
# tree. The verification is what makes the install trustworthy, and it
# can only be run as the runner user.
#
# The switch used to be sudo and nothing else. A root host without sudo
# — a minimal container image has none — could therefore not switch at
# all: the verification failed, the install aborted with "the runner user
# cannot write its work directory", and the host was perfectly capable
# of switching users with setpriv, runuser or su.

# The `id` of the sandbox. The installer asks it who is running (the
# invoking user), whether a user exists, and what the target's group is.
ID_STUB = """#!/usr/bin/env bash
case "$1" in
  -u)
    [ "$#" -eq 1 ] || exit 1
    printf '%s\\n' "$STUB_ID_UID"
    ;;
  -un)
    [ "$#" -eq 1 ] || exit 1
    printf '%s\\n' "$STUB_ID_NAME"
    ;;
  -g)
    [ "$#" -eq 2 ] || exit 1
    [ "$2" = "$STUB_PASSWD_NAME" ] || exit 1
    printf '%s\\n' "$STUB_ID_GID"
    ;;
  -gn)
    [ "$#" -eq 2 ] || exit 1
    [ "$2" = "$STUB_PASSWD_NAME" ] || exit 1
    printf '%s\\n' "$STUB_ID_GROUP"
    ;;
  *)
    if [ "$#" -eq 1 ] && [ "$1" = "$STUB_PASSWD_NAME" ]; then
      exit 0
    fi
    exit 1
    ;;
esac
"""

# A passwd database of the sandbox's own: `getent passwd -- <name>`
# answers from it by username OR numeric uid (matching real getent),
# and any other key exits 2.
GETENT_STUB = """#!/usr/bin/env bash
if [ "$1" != "passwd" ]; then exit 2; fi
name=""
for arg in "$@"; do
  case "$arg" in
    -*) continue ;;
  esac
  name="$arg"
done
[ -n "$name" ] || exit 2
if [ "$name" = "$STUB_PASSWD_NAME" ] || [ "$name" = "$STUB_PASSWD_UID" ]; then
  printf '%s:x:%s:%s::%s:/bin/sh\\n' "$STUB_PASSWD_NAME" "$STUB_PASSWD_UID" "$STUB_PASSWD_GID" "$STUB_PASSWD_HOME"
  exit 0
fi
exit 2
"""

# setpriv: record the switch and run the command.
SETPRIV_STUB = """#!/usr/bin/env bash
printf 'setpriv %s\\n' "$*" >> "$STUB_CALLS"
user=""
cmd=()
after=0
for arg in "$@"; do
  if [ "$after" = "1" ]; then cmd+=("$arg"); continue; fi
  case "$arg" in
    --reuid=*) user="${arg#--reuid=}" ;;
    --) after=1 ;;
    -*) ;;
    *) cmd+=("$arg"); after=1 ;;
  esac
done
printf 'switched:%s\\n' "$user" >> "$STUB_CALLS"
exec "${cmd[@]}"
"""

# A setpriv that cannot switch: the account does not exist, or the
# helper is not allowed to change the uid.
SETPRIV_STUB_THAT_CANNOT_SWITCH = """#!/usr/bin/env bash
printf 'setpriv %s\\n' "$*" >> "$STUB_CALLS"
printf 'setpriv: failed to set uid\\n' >&2
exit 1
"""

# runuser: `runuser -u <user> -- <cmd...>`
RUNUSER_STUB = """#!/usr/bin/env bash
printf 'runuser %s\\n' "$*" >> "$STUB_CALLS"
user=""
args=()
after=0
expect_user=0
for arg in "$@"; do
  if [ "$after" = "1" ]; then args+=("$arg"); continue; fi
  if [ "$expect_user" = "1" ]; then user="$arg"; expect_user=0; continue; fi
  case "$arg" in
    -u) expect_user=1 ;;
    --) after=1 ;;
  esac
done
printf 'switched:%s\\n' "$user" >> "$STUB_CALLS"
exec "${args[@]}"
"""

# A runuser that cannot switch.
RUNUSER_STUB_THAT_CANNOT_SWITCH = """#!/usr/bin/env bash
printf 'runuser %s\\n' "$*" >> "$STUB_CALLS"
printf 'runuser: failed to switch user\\n' >&2
exit 1
"""

# su: `su -s /bin/sh -c "<command>" <user>`
SU_STUB = """#!/usr/bin/env bash
printf 'su %s\\n' "$*" >> "$STUB_CALLS"
cmd=""
user=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -s) shift 2 ;;
    -c) cmd="$2"; shift 2 ;;
    *) user="$1"; shift ;;
  esac
done
printf 'switched:%s\\n' "$user" >> "$STUB_CALLS"
exec /bin/sh -c "$cmd"
"""

# A su that cannot switch.
SU_STUB_THAT_CANNOT_SWITCH = """#!/usr/bin/env bash
printf 'su %s\\n' "$*" >> "$STUB_CALLS"
printf 'su: failed to switch user\\n' >&2
exit 1
"""

# sudo: `sudo [-n] -u <user> -- <cmd...>`
SUDO_STUB = """#!/usr/bin/env bash
printf 'sudo %s\\n' "$*" >> "$STUB_CALLS"
user=""
args=()
after=0
expect_user=0
for arg in "$@"; do
  if [ "$after" = "1" ]; then args+=("$arg"); continue; fi
  if [ "$expect_user" = "1" ]; then user="$arg"; expect_user=0; continue; fi
  case "$arg" in
    -u) expect_user=1 ;;
    -n) ;;
    --) after=1 ;;
  esac
done
printf 'switched:%s\\n' "$user" >> "$STUB_CALLS"
exec "${args[@]}"
"""

# The owner of a directory, as the sandbox says it is.
#
# The owner is SYNTHETIC on purpose. The installer treats a ROOT-owned
# runner home specially — it looks for the runner service's unit and
# refuses when there is none — so a fixture built out of "whoever runs
# the test" asks a different question on a host where the tests run as
# root than on a laptop.
STAT_STUB = """#!/usr/bin/env bash
case "$1" in
  -c)
    case "$2" in
      %U) printf '%s\\n' "$STUB_DIR_OWNER" ;;
      %u) printf '%s\\n' "$STUB_DIR_UID" ;;
      %G) printf '%s\\n' "$STUB_DIR_GROUP" ;;
      %g) printf '%s\\n' "$STUB_DIR_GID" ;;
      *) exit 1 ;;
    esac
    ;;
  -f)
    case "$2" in
      %Su) printf '%s\\n' "$STUB_DIR_OWNER" ;;
      %u) printf '%s\\n' "$STUB_DIR_UID" ;;
      %Sg) printf '%s\\n' "$STUB_DIR_GROUP" ;;
      %g) printf '%s\\n' "$STUB_DIR_GID" ;;
      *) exit 1 ;;
    esac
    ;;
  *)
    exit 1
    ;;
esac
"""


def _installer_function_source(*names: str) -> str:
    """Extract the named shell functions from install-disk-cleanup.sh.

    The functions are copied verbatim out of the script, so the test
    drives the shipped code and not a copy of it. A function the script
    does not have is emitted as an empty definition instead of raising:
    a test written against a newer script then still RUNS against an
    older one and fails on the BEHAVIOUR it is about.
    """
    lines = INSTALLER.read_text().splitlines()
    chunks = []
    for name in names:
        start = next(
            (i for i, line in enumerate(lines) if line.startswith(f"{name}() {{")),
            None,
        )
        if start is None:
            chunks.append(f"{name}() {{ :; }}")
            continue
        end = next(i for i in range(start, len(lines)) if lines[i] == "}")
        chunks.append("\n".join(lines[start : end + 1]))
    return "\n".join(chunks)


def _switch_sandbox(
    tmp_path: Path,
    helpers: tuple[str, ...] = (),
    *,
    root: bool = True,
    target: str = "runneruser",
    home: str = "/home/runneruser",
) -> dict[str, str]:
    """A PATH that holds the tools a user switch needs, and nothing else.

    The host's own /usr/bin is NOT on the PATH: a host with sudo
    installed would answer differently from a host without it, and the
    question the test asks is exactly "what happens when sudo is
    missing". A minimal container image has no sudo at all.
    """
    bin_dir = tmp_path / "switch-bin"
    bin_dir.mkdir(parents=True)
    # bash is in the sandbox because the stubs carry a `#!/usr/bin/env
    # bash` shebang, and `env` resolves the interpreter through the
    # PATH it is given. The rest are the tools the commands under test
    # shell out to — the sandbox PATH is the only PATH they get.
    for tool in (
        "bash",
        "cat",
        "chmod",
        "chown",
        "cut",
        "dirname",
        "env",
        "head",
        "install",
        "mkdir",
        "mv",
        "readlink",
        "rm",
        "sed",
        "sh",
        "tee",
        "touch",
        "tr",
        "uname",
    ):
        real = shutil.which(tool)
        assert real is not None, f"{tool} is not on this host"
        (bin_dir / tool).symlink_to(real)

    for name, body in (
        ("id", ID_STUB),
        ("getent", GETENT_STUB),
        ("stat", STAT_STUB),
        ("setpriv", SETPRIV_STUB),
        ("runuser", RUNUSER_STUB),
        ("su", SU_STUB),
        ("sudo", SUDO_STUB),
    ):
        if name not in helpers and name not in ("id", "getent", "stat"):
            continue
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)

    return {
        "PATH": str(bin_dir),
        "STUB_CALLS": str(tmp_path / "switch-calls.log"),
        "STUB_ID_UID": "0" if root else "1000",
        "STUB_ID_NAME": "root" if root else "invoker",
        "STUB_ID_GID": "1000",
        "STUB_ID_GROUP": "runnergroup",
        "STUB_PASSWD_NAME": target,
        "STUB_PASSWD_UID": "1000",
        "STUB_PASSWD_GID": "1000",
        "STUB_PASSWD_HOME": home,
        "STUB_DIR_OWNER": target,
        "STUB_DIR_UID": "1000",
        "STUB_DIR_GROUP": "runnergroup",
        "STUB_DIR_GID": "1000",
    }


def _run_installer_function(
    env: dict[str, str], command: str, *functions: str
) -> subprocess.CompletedProcess[str]:
    """Drive the named installer functions in the sandbox PATH."""
    script = "\n".join(
        [
            "log() { printf '[install-disk-cleanup] %s\\n' \"$*\"; }",
            "log_stderr() { printf '[install-disk-cleanup] %s\\n' \"$*\" >&2; }",
            # The installer builds this list at the top level; the
            # extracted functions read it.
            'RUNNER_HOME_LIST=("${RUNNER_HOMES:-}")',
            _installer_function_source(
                "target_home",
                "quote_for_shell",
                "dir_owner",
                "dir_group",
                "runner_service_user",
                "runner_owner_and_group",
                "as_user",
                "verify_runner_writable",
                *functions,
            ),
            command,
        ]
    )
    return subprocess.run(
        # The bash is resolved from the HOST's PATH: the sandbox PATH is
        # the point of the test, and it holds no shell.
        [shutil.which("bash") or "/bin/bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestInstallerUserSwitch:
    """The installer has to be able to become the runner user.

    The verification that makes the install trustworthy — "the runner
    user can write into its own work tree" — can only be run as the
    runner user. The switch used to be sudo and nothing else, so a root
    host without sudo could not verify anything and the install aborted
    on a host that could switch users perfectly well with setpriv,
    runuser or su.
    """

    def test_a_root_host_without_sudo_can_still_switch_users(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("setpriv",))

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo SWITCHED"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert "SWITCHED" in result.stdout, (
            f"the command has to run as the target user, got {result.stdout!r}"
        )

    def test_the_switch_helpers_are_tried_in_order(self, tmp_path: Path) -> None:
        """setpriv, then runuser, then su, and sudo last.

        sudo comes last because it is the one that can ask for a
        password; the other three cannot, and a root host does not need
        one.
        """
        env = _switch_sandbox(tmp_path, helpers=("setpriv", "runuser", "su", "sudo"))

        result = _run_installer_function(env, 'as_user runneruser sh -c "true"')

        assert result.returncode == 0, result.stdout + result.stderr
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        assert calls[0].startswith("setpriv"), f"setpriv is the first helper, got {calls}"

    def test_a_helper_that_cannot_switch_falls_through_to_the_next_one(
        self, tmp_path: Path
    ) -> None:
        env = _switch_sandbox(tmp_path, helpers=("setpriv", "runuser"))
        # The first helper cannot change the uid at all.
        (Path(env["PATH"]) / "setpriv").write_text(SETPRIV_STUB_THAT_CANNOT_SWITCH)
        (Path(env["PATH"]) / "setpriv").chmod(0o755)

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo SWITCHED"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert "SWITCHED" in result.stdout
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        assert any(call.startswith("runuser") for call in calls), (
            f"the next helper has to be tried, got {calls}"
        )

    def test_the_command_gets_the_target_identity(self, tmp_path: Path) -> None:
        """The environment is the target's, not the invoking user's.

        setpriv keeps the WHOLE invoking environment (HOME=/root
        included), so a command that runs as the runner user and reads
        its home would act on root's files.
        """
        target_home = (tmp_path / "home" / "runneruser").resolve()
        target_home.mkdir(parents=True)
        env = _switch_sandbox(tmp_path, helpers=("setpriv",), home=str(target_home))
        env.update(
            {
                "HOME": "/root",
                "USER": "root",
                "LOGNAME": "root",
                "XDG_CONFIG_HOME": "/root/.config",
            }
        )
        probe = tmp_path / "identity.sh"
        probe.write_text(
            'printf "%s|%s|%s|%s|%s\\n" "$HOME" "$USER" "$LOGNAME" "${XDG_CONFIG_HOME-UNSET}" "$PWD"\n'
        )

        result = _run_installer_function(env, f'as_user runneruser sh "{probe}"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert (
            result.stdout.strip() == f"{target_home}|runneruser|runneruser|UNSET|{target_home}"
        ), f"the command has to run with the target identity and cwd, got {result.stdout!r}"

    def test_a_failed_command_is_not_reported_as_a_failed_switch(self, tmp_path: Path) -> None:
        """The two failures are different and the caller has to tell them apart.

        The command ran and failed; the switch worked. Reporting a failed
        switch for a failed command sends the operator looking at the
        wrong thing.
        """
        env = _switch_sandbox(tmp_path, helpers=("setpriv",))

        result = _run_installer_function(env, "as_user runneruser sh -c 'exit 42'")

        assert result.returncode == 42, (
            f"the status of the command has to survive the switch, got {result.returncode}"
        )

    def test_a_host_with_no_way_to_switch_users_fails_closed(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=())

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo SWITCHED"')

        assert result.returncode == 2, (
            f"a host that cannot switch users has to say so, got {result.returncode}"
        )
        assert "ERROR" in result.stderr, result.stderr
        assert "ERROR" not in result.stdout, result.stdout
        assert result.stdout == "", f"diagnostics must stay off stdout, got {result.stdout!r}"

    def test_the_write_check_does_not_need_sudo(self, tmp_path: Path) -> None:
        """The verification the install fails on must not depend on sudo.

        This is the check that makes the install trustworthy: the runner
        user has to be able to write into its own work tree. It is also
        the check that aborts the install, so a host whose switch needs
        sudo alone aborts on a perfectly healthy runner.
        """
        runner_home = tmp_path / "runner"
        runner_home.mkdir()
        env = _switch_sandbox(tmp_path, helpers=("setpriv",))
        env.update(
            {
                "RUNNER_HOMES": str(runner_home),
                "UNIT_DIR": str(tmp_path / "units"),
            }
        )

        result = _run_installer_function(env, "verify_runner_writable")

        assert result.returncode == 0, result.stdout + result.stderr
        assert "verified" in result.stdout, result.stdout

    def test_runuser_execution_path(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("runuser",))

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo VIA_RUNUSER"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "VIA_RUNUSER"
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        assert calls[0].startswith("runuser -u runneruser -- ")

    def test_su_execution_path(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("su",))

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo VIA_SU"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "VIA_SU"
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        assert calls[0].startswith("su -s /bin/sh -c ")

    def test_quote_for_shell_and_su_roundtrip_single_quotes(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("su",))

        quoted = _run_installer_function(env, 'quote_for_shell "it\'s a test"')
        assert quoted.returncode == 0, quoted.stdout + quoted.stderr
        assert quoted.stdout == "'it'\\''s a test'", quoted.stdout

        su_result = _run_installer_function(
            env,
            'as_user runneruser sh -c \'printf "%s" "$1"\' _ "it\'s a test"',
        )
        assert su_result.returncode == 0, su_result.stdout + su_result.stderr
        assert su_result.stdout == "it's a test", su_result.stdout

    def test_sudo_execution_path_when_root_uses_non_interactive(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("sudo",), root=True)

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo VIA_SUDO"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "VIA_SUDO"
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        assert calls[0].startswith("sudo -n -u runneruser -- "), calls

    def test_full_fallback_chain_setpriv_runuser_su_sudo(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("setpriv", "runuser", "su", "sudo"))
        bin_dir = Path(env["PATH"])
        for name, stub in (
            ("setpriv", SETPRIV_STUB_THAT_CANNOT_SWITCH),
            ("runuser", RUNUSER_STUB_THAT_CANNOT_SWITCH),
            ("su", SU_STUB_THAT_CANNOT_SWITCH),
        ):
            path = bin_dir / name
            path.write_text(stub)
            path.chmod(0o755)

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo FALLBACK_OK"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "FALLBACK_OK"
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        invoked_helpers = []
        for line in calls:
            if line.startswith("switched:"):
                continue
            helper = line.split()[0]
            if not invoked_helpers or invoked_helpers[-1] != helper:
                invoked_helpers.append(helper)
        assert invoked_helpers == ["setpriv", "runuser", "su", "sudo"], calls
        assert any(line.startswith("sudo -n -u runneruser -- ") for line in calls), calls
        assert result.stderr.count("WARN:") == 3, result.stderr
        assert "WARN:" not in result.stdout, result.stdout

    def test_non_root_uses_sudo_n_and_skips_root_helpers(self, tmp_path: Path) -> None:
        env = _switch_sandbox(
            tmp_path,
            helpers=("setpriv", "runuser", "su", "sudo"),
            root=False,
        )

        result = _run_installer_function(env, 'as_user runneruser sh -c "echo NON_ROOT_OK"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "NON_ROOT_OK"
        calls = Path(env["STUB_CALLS"]).read_text().splitlines()
        assert all(not c.startswith(("setpriv", "runuser", "su ")) for c in calls), calls
        assert calls[0].startswith("sudo -n -u runneruser -- "), calls

    def test_unknown_target_user_runs_in_root_dir_with_home_unset(self, tmp_path: Path) -> None:
        env = _switch_sandbox(tmp_path, helpers=("runuser",))
        probe = tmp_path / "unknown.sh"
        probe.write_text('printf "%s|%s|%s|%s\\n" "${HOME-UNSET}" "$USER" "$LOGNAME" "$PWD"\n')

        result = _run_installer_function(env, f'as_user ghostuser sh "{probe}"')

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "UNSET|ghostuser|ghostuser|/", result.stdout

    def test_setpriv_is_skipped_when_id_g_is_empty_or_non_numeric(self, tmp_path: Path) -> None:
        for label, bad_gid in (("empty", ""), ("non-numeric", "not-a-gid")):
            case_dir = tmp_path / label
            case_dir.mkdir()
            env_fallback = _switch_sandbox(case_dir / "fb", helpers=("setpriv", "runuser"))
            env_fallback["STUB_ID_GID"] = bad_gid
            fb_result = _run_installer_function(
                env_fallback, 'as_user runneruser sh -c "echo FALLBACK"'
            )
            assert fb_result.returncode == 0, fb_result.stdout + fb_result.stderr
            assert fb_result.stdout.strip() == "FALLBACK"
            assert "WARN:" in fb_result.stderr and "setpriv" in fb_result.stderr
            assert "WARN:" not in fb_result.stdout
            fb_calls = Path(env_fallback["STUB_CALLS"]).read_text().splitlines()
            assert not any(c.startswith("setpriv") for c in fb_calls), fb_calls
            assert any(c.startswith("runuser -u runneruser -- ") for c in fb_calls), fb_calls

            env_only = _switch_sandbox(case_dir / "only", helpers=("setpriv",))
            env_only["STUB_ID_GID"] = bad_gid
            only_result = _run_installer_function(env_only, 'as_user runneruser sh -c "echo NEVER"')
            assert only_result.returncode == 2, only_result.stdout + only_result.stderr
            assert not Path(env_only["STUB_CALLS"]).exists(), (
                "setpriv must never be invoked without a resolved numeric gid"
            )
            assert "ERROR:" in only_result.stderr
            assert only_result.stdout == ""

        fail_env = _switch_sandbox(tmp_path / "exit-nonzero", helpers=("setpriv",))
        id_path = Path(fail_env["PATH"]) / "id"
        updated_id = ID_STUB.replace(
            "printf '%s\\n' \"$STUB_ID_GID\"",
            'printf "1000\\n"; exit 1',
        )
        assert updated_id != ID_STUB
        id_path.write_text(updated_id)
        id_path.chmod(0o755)
        fail_result = _run_installer_function(fail_env, 'as_user runneruser sh -c "echo NEVER"')
        assert fail_result.returncode == 2, fail_result.stdout + fail_result.stderr
        assert not Path(fail_env["STUB_CALLS"]).exists(), (
            "setpriv must never be invoked when id -g exits non-zero"
        )
        assert "WARN:" in fail_result.stderr and "setpriv" in fail_result.stderr
        assert fail_result.stdout == ""

    def test_target_home_allows_sssd_user_and_rejects_numeric_uid(self, tmp_path: Path) -> None:
        sssd_env = _switch_sandbox(
            tmp_path / "sssd",
            target="runner@example.com",
            home="/home/runner@example.com",
        )
        sssd_result = _run_installer_function(sssd_env, 'target_home "runner@example.com"')
        assert sssd_result.returncode == 0, sssd_result.stdout + sssd_result.stderr
        assert sssd_result.stdout == "/home/runner@example.com"

        uid_env = _switch_sandbox(tmp_path / "uid", target="runneruser", home="/home/runneruser")
        for candidate in ("1000", "0", "-0"):
            uid_result = _run_installer_function(uid_env, f'target_home "{candidate}"')
            assert uid_result.returncode != 0, (
                f"numeric/dirstack token {candidate!r} must not resolve to a home, "
                f"got {uid_result.stdout!r}"
            )

        unknown_sssd = _run_installer_function(uid_env, 'target_home "other@example.com"')
        assert unknown_sssd.returncode != 0

    def test_verify_runner_writable_reports_switch_failure_distinctly(self, tmp_path: Path) -> None:
        runner_home = tmp_path / "runner"
        runner_home.mkdir()
        env = _switch_sandbox(tmp_path, helpers=())
        env.update(
            {
                "RUNNER_HOMES": str(runner_home),
                "UNIT_DIR": str(tmp_path / "units"),
            }
        )

        result = _run_installer_function(env, "verify_runner_writable")

        assert result.returncode == 2, result.stdout + result.stderr
        assert "could not switch to runneruser" in result.stdout
        assert "cannot write" not in result.stdout
        assert "ERROR:" in result.stderr

    def test_run_install_reports_switch_failure_distinctly(self, tmp_path: Path) -> None:
        runner_home = tmp_path / "runner"
        runner_home.mkdir()
        env = _switch_sandbox(tmp_path, helpers=())
        env.update(
            {
                "RUNNER_HOMES": str(runner_home),
                "UNIT_DIR": str(tmp_path / "units"),
                "SANDBOX": "0",
            }
        )
        command = "\n".join(
            [
                "sandbox_prepare() { :; }",
                "install_script() { :; }",
                "install_units() { :; }",
                "fix_runner_ownership() { :; }",
                'ensure_runner_path() { printf "SHOULD_NOT_RUN\\n"; exit 99; }',
                "run_install",
            ]
        )

        result = _run_installer_function(env, command, "run_install")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "could not switch to the runner user to verify write permissions" in result.stdout
        assert "cannot write its work directory" not in result.stdout
        assert "SHOULD_NOT_RUN" not in result.stdout
        assert "ERROR:" in result.stderr


class TestEmptyRunnerHomes:
    """Explicitly empty `RUNNER_HOMES=""` means zero native runner homes (Docker-only hosts)."""

    @pytest.mark.parametrize("bash_bin", _bash_binaries())
    def test_cleanup_empty_runner_homes_sweeps_caches_and_docker_without_default_warnings(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        owner_home = tmp_path / "container-host-home"
        cold_cache = owner_home / ".cache" / "cold-downloads"
        cold_cache.mkdir(parents=True)
        (cold_cache / "blob.bin").write_text("stale")
        _age(cold_cache, 60)

        playwright_cache = owner_home / ".cache" / "ms-playwright" / "chromium"
        playwright_cache.mkdir(parents=True)
        (playwright_cache / "chrome").write_text("keep")
        _age(playwright_cache, 60)

        uv_bin = (
            owner_home
            / ".local"
            / "share"
            / "uv"
            / "python"
            / "cpython-3.12.9-linux-x86_64-gnu"
            / "bin"
        )
        uv_bin.mkdir(parents=True)
        uv_interp = uv_bin / "python3.12"
        uv_interp.write_text("#!/bin/sh\n")
        uv_interp.chmod(0o444)

        scratch_tmp = tmp_path / "tmp"
        scratch_tmp.mkdir()
        stale_tmp = scratch_tmp / "stale.tmp"
        stale_tmp.write_text("old")
        _age(stale_tmp, 10)

        coredump_dir = tmp_path / "coredump"
        coredump_dir.mkdir()

        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        calls_log = tmp_path / "calls.log"
        for tool in ("docker", "journalctl", "apt-get", "flock"):
            stand_in = fake_bin / tool
            stand_in.write_text(
                f'#!/bin/sh\nprintf "%s %s\\n" "{tool}" "$*" >> "$CALL_RECORD"\nexit 0\n'
            )
            stand_in.chmod(0o755)

        proc = _fake_proc(tmp_path)
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{fake_bin}{os.pathsep}{env.get('PATH', '')}",
                "CALL_RECORD": str(calls_log),
                "PROC_ROOT": str(proc),
                "RUNNER_HOMES": "",
                "HOME_DIR": str(owner_home),
                "DATA_MOUNT": "",
                "TMP_DIR": str(scratch_tmp),
                "COREDUMP_DIR": str(coredump_dir),
                "LOCK_FILE": str(tmp_path / "cleanup.lock"),
                "WATCH_PCT": "0",
                "ELEVATED_PCT": "0",
                "CRITICAL_PCT": "0",
                "TARGET_PCT": "0",
                "MAX_PASSES": "1",
            }
        )

        result = subprocess.run(
            [bash_bin, str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        assert result.returncode == 0, output
        assert "redlexgilgamesh.guest" not in output, output
        assert "WARN:" not in output, output
        assert not cold_cache.exists(), "cold cache under HOME_DIR must be swept"
        assert playwright_cache.exists(), "ms-playwright browsers must remain protected"
        assert not stale_tmp.exists(), "aged regular file in TMP_DIR must be swept"
        assert _mode(uv_interp) == 0o755, "broken uv interpreter execute bit must be repaired"

        calls = calls_log.read_text().splitlines()
        assert any(c.startswith("docker image prune -f") for c in calls), calls
        assert any(c.startswith("docker builder prune -f") for c in calls), calls

    def test_cleanup_unset_runner_homes_keeps_default_fleet_homes(self, tmp_path: Path) -> None:
        env = _env(tmp_path / "unused", tmp_path)
        env.pop("RUNNER_HOMES", None)
        env["CLEANUP_SCRIPT"] = str(SCRIPT)

        result = subprocess.run(
            ["bash", "-c", 'source "$CLEANUP_SCRIPT"; printf "%s\\n" "${RUNNER_HOME_LIST[@]}"'],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        homes = result.stdout.splitlines()
        assert len(homes) == 2 and all("redlexgilgamesh.guest" in h for h in homes), homes

    @pytest.mark.parametrize("bash_bin", _bash_binaries())
    def test_installer_empty_runner_homes_skips_runner_mutations_and_persists_empty_env(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        sandbox_root = tmp_path / "sandbox"
        env = os.environ.copy()
        for knob in (
            "INSTALL_PATH",
            "UNIT_DIR",
            "SYSTEMD_UNIT_DIRS",
            "HOME_DIR",
            "DATA_MOUNT",
        ):
            env.pop(knob, None)
        env.update(
            {
                "SANDBOX": "1",
                "SANDBOX_ROOT": str(sandbox_root),
                "RUNNER_HOMES": "",
            }
        )

        sandbox_result = subprocess.run(
            [bash_bin, str(INSTALLER)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        sandbox_out = sandbox_result.stdout + sandbox_result.stderr
        assert sandbox_result.returncode == 0, sandbox_out
        assert "redlexgilgamesh.guest" not in sandbox_out, sandbox_out
        assert "WARN:" not in sandbox_out and "ERROR:" not in sandbox_out, sandbox_out
        sandbox_unit = (sandbox_root / "systemd" / "runner-disk-cleanup.service").read_text()
        assert 'Environment="RUNNER_HOMES="' in sandbox_unit, sandbox_unit

        isolated_dir = tmp_path / "isolated"
        install_path = isolated_dir / "bin" / "runner-disk-cleanup.sh"
        unit_dir = isolated_dir / "units"
        owner_home = isolated_dir / "owner"
        install_path.parent.mkdir(parents=True)
        unit_dir.mkdir(parents=True)
        owner_home.mkdir(parents=True)

        iso_env = os.environ.copy()
        for knob in ("SANDBOX", "SANDBOX_ROOT", "SYSTEMD_UNIT_DIRS", "RUNNER_HOMES"):
            iso_env.pop(knob, None)
        iso_env.update(
            {
                "INSTALL_PATH": str(install_path),
                "UNIT_DIR": str(unit_dir),
                "PROC_ROOT": str(_fake_proc(tmp_path)),
                "INSTALLER": str(INSTALLER),
            }
        )
        iso_result = subprocess.run(
            [
                bash_bin,
                "-c",
                f'source "$INSTALLER" --runner-homes "" --home-dir {shlex.quote(str(owner_home))} '
                '--data-mount ""; SUDO=""; '
                "install_script; install_units; fix_runner_ownership; "
                "verify_runner_writable; ensure_runner_path; enable_timer; run_once",
            ],
            env=iso_env,
            capture_output=True,
            text=True,
            check=False,
        )
        iso_out = iso_result.stdout + iso_result.stderr
        assert iso_result.returncode == 0, iso_out
        assert "redlexgilgamesh.guest" not in iso_out, iso_out
        assert "WARN:" not in iso_out and "ERROR:" not in iso_out, iso_out
        iso_unit = (unit_dir / "runner-disk-cleanup.service").read_text()
        assert 'Environment="RUNNER_HOMES="' in iso_unit, iso_unit
        assert f'Environment="HOME_DIR={owner_home.resolve()}"' in iso_unit, iso_unit
        assert 'Environment="DATA_MOUNT="' in iso_unit, iso_unit


class TestLiveHostConfigAndUnitPersistence:
    """Live hosts with custom runner layouts opt in via `--live` and persist unit `Environment=`."""

    @pytest.mark.parametrize("bash_bin", _bash_binaries())
    def test_live_flag_allows_custom_host_config_via_env_or_cli(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        r1 = tmp_path / "runners" / "r1"
        r2 = tmp_path / "runners" / "r2"
        owner = tmp_path / "owner"
        data_mount = tmp_path / "data-disk"
        for d in (r1, r2, owner, data_mount):
            d.mkdir(parents=True, exist_ok=True)

        base_env = os.environ.copy()
        for knob in (
            "SANDBOX",
            "SANDBOX_ROOT",
            "RUNNER_HOMES",
            "HOME_DIR",
            "DATA_MOUNT",
            "INSTALL_PATH",
            "UNIT_DIR",
            "SYSTEMD_UNIT_DIRS",
        ):
            base_env.pop(knob, None)
        base_env["INSTALLER"] = str(INSTALLER)

        env_style = {
            **base_env,
            "RUNNER_HOMES": f"{r1} {r2}",
            "HOME_DIR": str(owner),
            "DATA_MOUNT": str(data_mount),
        }
        res_env = subprocess.run(
            [
                bash_bin,
                "-c",
                'source "$INSTALLER" --live; printf "COUNT=%s\\n" "${#RUNNER_HOME_LIST[@]}"',
            ],
            env=env_style,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_env.returncode == 0, res_env.stdout + res_env.stderr
        assert "COUNT=2" in res_env.stdout, res_env.stdout

        res_cli = subprocess.run(
            [
                bash_bin,
                "-c",
                f'source "$INSTALLER" --live --runner-homes {shlex.quote(f"{r1} {r2}")} '
                f"--home-dir {shlex.quote(str(owner))} --data-mount {shlex.quote(str(data_mount))}; "
                'printf "COUNT=%s\\n" "${#RUNNER_HOME_LIST[@]}"',
            ],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_cli.returncode == 0, res_cli.stdout + res_cli.stderr
        assert "COUNT=2" in res_cli.stdout, res_cli.stdout

        res_docker_only = subprocess.run(
            [
                bash_bin,
                "-c",
                f'source "$INSTALLER" --live --runner-homes "" '
                f'--home-dir {shlex.quote(str(owner))} --data-mount ""; '
                'printf "COUNT=%s\\n" "${#RUNNER_HOME_LIST[@]}"',
            ],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_docker_only.returncode == 0, res_docker_only.stdout + res_docker_only.stderr
        assert "COUNT=0" in res_docker_only.stdout, res_docker_only.stdout

    def test_custom_host_config_without_live_flag_is_refused(self, tmp_path: Path) -> None:
        custom_home = tmp_path / "owner"
        custom_home.mkdir()
        custom_runner = tmp_path / "runner"
        custom_runner.mkdir()

        for overrides, cmd in (
            ({"HOME_DIR": str(custom_home)}, 'source "$INSTALLER"'),
            ({"DATA_MOUNT": str(tmp_path / "data")}, 'source "$INSTALLER"'),
            ({}, f'source "$INSTALLER" --runner-homes {shlex.quote(str(custom_runner))}'),
            ({}, 'source "$INSTALLER" --runner-homes ""'),
        ):
            result = _installer(overrides, cmd)
            assert result.returncode != 0, (
                f"custom host config without --live must fail closed: {overrides} / {cmd}"
            )
            assert "--live" in result.stdout and "SANDBOX=1" in result.stdout, result.stdout

    def test_live_flag_is_refused_with_sandbox_or_isolated_knobs(self, tmp_path: Path) -> None:
        sandbox_res = _installer(
            {"SANDBOX": "1", "SANDBOX_ROOT": str(tmp_path / "sb")},
            'source "$INSTALLER" --live',
        )
        assert sandbox_res.returncode != 0, sandbox_res.stdout
        assert "--live" in sandbox_res.stdout, sandbox_res.stdout

        isolated_install_res = _installer(
            {"INSTALL_PATH": str(tmp_path / "bin" / "runner-disk-cleanup.sh")},
            'source "$INSTALLER" --live',
        )
        assert isolated_install_res.returncode != 0, isolated_install_res.stdout
        assert "--live" in isolated_install_res.stdout, isolated_install_res.stdout

        isolated_unit_res = _installer(
            {"UNIT_DIR": str(tmp_path / "units")},
            'source "$INSTALLER" --live',
        )
        assert isolated_unit_res.returncode != 0, isolated_unit_res.stdout
        assert "--live" in isolated_unit_res.stdout, isolated_unit_res.stdout

    def test_default_install_emits_no_extra_environment_directives(self, tmp_path: Path) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        result = _installer(
            {},
            f'source "$INSTALLER"; SUDO=""; UNIT_DIR={shlex.quote(str(unit_dir))}; '
            'SERVICE_UNIT="$UNIT_DIR/runner-disk-cleanup.service"; '
            'TIMER_UNIT="$UNIT_DIR/runner-disk-cleanup.timer"; '
            "install_units",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        service_text = (unit_dir / "runner-disk-cleanup.service").read_text()
        env_lines = [line for line in service_text.splitlines() if line.startswith("Environment=")]
        assert env_lines == ["Environment=HOME=/root"], env_lines

    @pytest.mark.parametrize("bash_bin", _bash_binaries())
    def test_install_units_persists_resolved_quoted_host_env_and_roundtrips_into_cleanup(
        self, tmp_path: Path, bash_bin: str
    ) -> None:
        r1 = tmp_path / "runners" / "runner-a"
        r2 = tmp_path / "runners" / "runner-b"
        checkout_a = r1 / "_work" / "stale-repo-a"
        checkout_b = r2 / "_work" / "stale-repo-b"
        checkout_a.mkdir(parents=True)
        checkout_b.mkdir(parents=True)
        _age(checkout_a, 30)
        _age(checkout_b, 30)

        owner = tmp_path / "extra-owner"
        cold_cache = owner / ".cache" / "stale-cache"
        cold_cache.mkdir(parents=True)
        (cold_cache / "item").write_text("old")
        _age(cold_cache, 30)

        data_mount = tmp_path / "mnt data"
        data_mount.mkdir()

        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        install_path = tmp_path / "bin" / "runner-disk-cleanup.sh"
        install_path.parent.mkdir()

        env = os.environ.copy()
        for knob in ("SANDBOX", "SANDBOX_ROOT", "SYSTEMD_UNIT_DIRS"):
            env.pop(knob, None)
        env.update(
            {
                "INSTALL_PATH": str(install_path),
                "UNIT_DIR": str(unit_dir),
                "RUNNER_HOMES": "./runners/runner-a ./runners/runner-b",
                "HOME_DIR": "./extra-owner",
                "DATA_MOUNT": "./mnt data",
                "INSTALLER": str(INSTALLER),
            }
        )

        install_res = subprocess.run(
            [bash_bin, "-c", 'source "$INSTALLER"; SUDO=""; install_script; install_units'],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert install_res.returncode == 0, install_res.stdout + install_res.stderr

        service_text = (unit_dir / "runner-disk-cleanup.service").read_text()
        expected_homes = f"{r1.resolve()} {r2.resolve()}"
        assert f'Environment="RUNNER_HOMES={expected_homes}"' in service_text, service_text
        assert f'Environment="HOME_DIR={owner.resolve()}"' in service_text, service_text
        assert f'Environment="DATA_MOUNT={data_mount.resolve()}"' in service_text, service_text

        parsed_unit_env: dict[str, str] = {}
        for line in service_text.splitlines():
            if not line.startswith("Environment="):
                continue
            for token in shlex.split(line[len("Environment=") :]):
                key, sep, val = token.partition("=")
                assert sep == "=", f"malformed systemd Environment= token {token!r}"
                parsed_unit_env[key] = val

        assert parsed_unit_env["RUNNER_HOMES"] == expected_homes
        assert parsed_unit_env["HOME_DIR"] == str(owner.resolve())
        assert parsed_unit_env["DATA_MOUNT"] == str(data_mount.resolve())

        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        for tool in ("docker", "journalctl", "apt-get", "flock"):
            stand_in = fake_bin / tool
            stand_in.write_text("#!/bin/sh\nexit 0\n")
            stand_in.chmod(0o755)

        scratch_tmp = tmp_path / "tmp"
        scratch_tmp.mkdir()
        coredump_dir = tmp_path / "coredump"
        coredump_dir.mkdir()

        run_env = os.environ.copy()
        run_env.update(parsed_unit_env)
        run_env.update(
            {
                "PATH": f"{fake_bin}{os.pathsep}{run_env.get('PATH', '')}",
                "PROC_ROOT": str(_fake_proc(tmp_path)),
                "TMP_DIR": str(scratch_tmp),
                "COREDUMP_DIR": str(coredump_dir),
                "LOCK_FILE": str(tmp_path / "cleanup.lock"),
                "WATCH_PCT": "0",
                "ELEVATED_PCT": "0",
                "CRITICAL_PCT": "0",
                "TARGET_PCT": "0",
                "MAX_PASSES": "1",
            }
        )
        sweep_res = subprocess.run(
            [bash_bin, str(install_path)],
            env=run_env,
            cwd="/",
            capture_output=True,
            text=True,
            check=False,
        )
        sweep_out = sweep_res.stdout + sweep_res.stderr
        assert sweep_res.returncode == 0, sweep_out
        assert "WARN:" not in sweep_out, sweep_out
        assert not checkout_a.exists(), "first configured runner home must be swept"
        assert not checkout_b.exists(), "second space-separated runner home must be swept"
        assert not cold_cache.exists(), "configured HOME_DIR caches must be swept"

    @pytest.mark.parametrize("knob", ["RUNNER_HOMES", "HOME_DIR", "DATA_MOUNT"])
    @pytest.mark.parametrize(
        "bad_fragment",
        [
            "\nNice=0",
            "\rNice=0",
            'foo"bar',
            "foo'bar",
            "foo\\bar",
            "foo%nbar",
            "foo$bar",
            "foo`id`",
        ],
    )
    def test_unit_unsafe_characters_in_host_knobs_fail_closed(
        self, tmp_path: Path, knob: str, bad_fragment: str
    ) -> None:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir()
        overrides = {
            "RUNNER_HOMES": str(tmp_path / "runner"),
            "INSTALL_PATH": str(tmp_path / "bin" / "runner-disk-cleanup.sh"),
            "UNIT_DIR": str(unit_dir),
            knob: f"{tmp_path}/{bad_fragment}",
        }
        result = _installer(overrides, 'source "$INSTALLER"; SUDO=""; install_units')

        assert result.returncode != 0, f"{knob} with {bad_fragment!r} must be refused"
        assert knob in result.stdout, result.stdout
        assert not (unit_dir / "runner-disk-cleanup.service").exists()

    @pytest.mark.parametrize(
        "cli_args",
        [
            "--runner-homes",
            "--home-dir",
            "--data-mount",
            '--home-dir ""',
            '--home-dir="   "',
            "--unknown-flag",
        ],
    )
    def test_cli_argument_validation_fails_closed(self, cli_args: str) -> None:
        result = _installer({}, f'source "$INSTALLER" {cli_args}')
        assert result.returncode != 0, f"{cli_args} must fail closed: {result.stdout}"
        assert "ERROR:" in result.stdout, result.stdout
