"""Sandbox tests for the runner .path update in provision-host.sh.

The runner's `.path` file is what puts uv and bun on the PATH of every job
the runner service starts (archgate lives host-wide at
`/usr/local/bin/archgate` on the default job PATH). The function that
maintains it used to enumerate the runner homes with a
`"$HOME"/actions-runner*` glob, which matches NOTHING when the provision
runs as root: HOME is /root, while the fleet's Linux runners live in the
guest user's home (/home/<user>/actions-runner*). The `.path` file was
therefore never updated on the fleet.

provision-host.sh installs packages when it runs, so it cannot be sourced
the way the disk cleanup tests source their script. The function under
test is extracted from the file and driven on its own against a
throw-away runner home.
"""

from __future__ import annotations

import os
import platform
import subprocess
from pathlib import Path

PROVISION = (
    Path(__file__).resolve().parents[1]
    / "github_runners_for_repo"
    / "scripts"
    / "provision-host.sh"
)


def _function_source(*names: str) -> str:
    """Extract the named shell functions from provision-host.sh.

    The functions are copied verbatim out of the script, so the test drives
    the shipped code and not a copy of it.

    A function the script does not have is emitted as an empty definition
    instead of raising: a test written against a newer script then still
    RUNS against an older one and fails on the BEHAVIOUR it is about,
    rather than dying in the extractor.
    """
    lines = PROVISION.read_text().splitlines()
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


def _update_path_file(
    home: Path,
    env_extra: dict[str, str] | None = None,
    parents: Path | None = None,
    cwd: Path | None = None,
) -> str:
    """Run ensure_user_path_in_runner with $HOME pointing at `home`.

    $RUNNER_HOME_PARENTS is ALWAYS pinned to a sandbox directory. The
    shipped default scans the platform's own home parent, and the real
    fleet runners live under exactly that path — a test that let the
    default through would rewrite the live runners' .path file (and, on
    the self-hosted runner used by this repo's CI, the running runner's
    own file).
    """
    script = "\n".join(
        [
            "log() { printf '[provision] %s\\n' \"$*\"; }",
            _function_source(
                "path_file_has",
                "dir_owner",
                "as_user",
                "home_parents",
                "runner_home_dirs",
                "ensure_user_path_in_runner",
            ),
            "ensure_user_path_in_runner",
        ]
    )
    env = os.environ.copy()
    env.update({"HOME": str(home)})
    env.update(
        {"RUNNER_HOME_PARENTS": str(parents if parents is not None else home / "no-home-parents")}
    )
    env.update(env_extra or {})
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"failed: {result.stderr}"
    return result.stdout


def _home_parents(env_extra: dict[str, str] | None = None) -> list[str]:
    """The home parents the shipped code scans, with its own default."""
    script = "\n".join(
        [
            _function_source("home_parents"),
            "home_parents",
        ]
    )
    env = os.environ.copy()
    env.pop("RUNNER_HOME_PARENTS", None)
    env.update(env_extra or {})
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"failed: {result.stderr}"
    return result.stdout.split()


def _runner_home_dirs(
    env_extra: dict[str, str] | None = None, cwd: Path | None = None
) -> list[str]:
    """The runner homes the shipped code enumerates, one per line.

    The enumeration is driven with an empty $HOME and an explicitly empty
    parent list, so the ONLY homes it can report are the ones the knob
    names.
    """
    script = "\n".join(
        [
            _function_source("home_parents", "runner_home_dirs"),
            "runner_home_dirs",
        ]
    )
    env = os.environ.copy()
    env.update(
        {
            "HOME": "/nonexistent-home-for-the-test",
            "RUNNER_HOME_PARENTS": "",
        }
    )
    env.update(env_extra or {})
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"failed: {result.stderr}"
    return [line for line in result.stdout.splitlines() if line]


class TestRunnerHomeEnumeration:
    """NEW-6: the runner homes must be found wherever they actually are."""

    def test_root_run_updates_a_runner_home_outside_home(self, tmp_path: Path) -> None:
        """The fleet layout: runner home under a guest user's home.

        The provision runs as root, so $HOME=/root and the old glob found
        nothing. The runner home is one level below a home parent.
        """
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        root_home = tmp_path / "root"
        root_home.mkdir()

        _update_path_file(root_home, parents=tmp_path / "homes")

        content = path_file.read_text()
        assert str(fleet / ".local/bin") in content, (
            f"the runner's .path file was not updated: {content!r}"
        )
        assert str(fleet / ".bun/bin") in content
        assert ".archgate/bin" not in content, (
            f"legacy ~/.archgate/bin must not be prepended ahead of /usr/local/bin/archgate: {content!r}"
        )

    def test_entries_point_at_the_runner_owner_not_the_caller(self, tmp_path: Path) -> None:
        """The bin dirs belong to the user the runner runs as.

        A root-run provision has HOME=/root, so writing /root/.local/bin
        into the guest runner's .path would update the file and still leave
        the job without uv.
        """
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        root_home = tmp_path / "root"
        root_home.mkdir()

        _update_path_file(root_home, parents=tmp_path / "homes")

        content = path_file.read_text()
        assert str(root_home / ".local/bin") not in content, (
            f"the caller's home must not leak into the runner's .path: {content!r}"
        )

    def test_runner_home_under_home_is_still_updated(self, tmp_path: Path) -> None:
        """The macOS layout: the runner and its owner share a home."""
        user = tmp_path / "Users" / "me"
        runner = user / "actions-runner"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        _update_path_file(user)

        content = path_file.read_text()
        assert str(user / ".local/bin") in content
        assert str(user / ".bun/bin") in content

    def test_runners_homes_knob_is_honoured(self, tmp_path: Path) -> None:
        """An explicit runner home is used even when nothing matches."""
        runner = tmp_path / "elsewhere" / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        _update_path_file(tmp_path, {"RUNNER_HOMES": str(runner)})

        content = path_file.read_text()
        assert str(runner.parent / ".local/bin") in content

    def test_no_runner_home_is_a_no_op(self, tmp_path: Path) -> None:
        """Nothing to update must not fail the provision."""
        output = _update_path_file(tmp_path)
        assert "updated" not in output

    def test_running_twice_does_not_duplicate_the_entries(self, tmp_path: Path) -> None:
        """The .path file must not grow on every run."""
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        _update_path_file(tmp_path, parents=tmp_path / "homes")
        _update_path_file(tmp_path, parents=tmp_path / "homes")

        content = path_file.read_text()
        assert content.count(str(fleet / ".local/bin")) == 1, (
            f"the entry must be added exactly once: {content!r}"
        )
        assert content.count("\n") == 1, (
            f"runsvc.sh reads .path with $(cat); a second line glues entries: {content!r}"
        )

    def test_a_fragment_that_ends_a_line_is_not_re_added(self, tmp_path: Path) -> None:
        """A fragment at the end of a line is already in the file.

        The .path file holds one PATH fragment per line, so the fragment
        that ends a line has no colon after it. A whole-file membership
        test cannot see it and re-adds it on every run, so the file grows
        by a line per provision.
        """
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text(
            f"/usr/local/bin:/usr/bin\n{fleet / '.local/bin'}\n{fleet / '.bun/bin'}\n"
        )

        _update_path_file(tmp_path, parents=tmp_path / "homes")

        content = path_file.read_text()
        assert content.count(str(fleet / ".local/bin")) == 1, content
        assert content.count(str(fleet / ".bun/bin")) == 1, content
        assert len(content.splitlines()) == 3, (
            f"the .path file must not grow when every dir is already there: {content!r}"
        )

    def test_a_symlinked_home_does_not_duplicate_the_entries(self, tmp_path: Path) -> None:
        """The same runner found twice must not double the fragments.

        On the Linux fleet /home/<user>.linux is a symlink to
        /home/<user>.guest, so the scan finds the SAME runner twice —
        once through each name. With the symlinked name the bin dirs are
        spelled differently, the membership test does not find what the
        first pass wrote, and every fragment is prepended a second time.
        """
        homes = tmp_path / "homes"
        guest = homes / "guest"
        runner = guest / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")
        (homes / "guest.linux").symlink_to(guest)

        _update_path_file(tmp_path, parents=homes)

        content = path_file.read_text()
        for fragment in (".local/bin", ".bun/bin"):
            assert content.count(fragment) == 1, (
                f"{fragment} must be written exactly once: {content!r}"
            )
        assert ".archgate/bin" not in content

    def test_runner_dir_equal_to_passwd_home_uses_passwd_home_not_parent(
        self, tmp_path: Path
    ) -> None:
        """On arm64-mini-*, RUNNER_HOMES=/home/runner IS the owner's passwd home.

        Deriving owner_home solely from dirname(runner_dir) would prepend
        /home/.local/bin instead of /home/runner/.local/bin.
        """
        mini_home = tmp_path / "home" / "runner"
        mini_home.mkdir(parents=True)
        path_file = mini_home / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        script = "\n".join(
            [
                "log() { printf '[provision] %s\\n' \"$*\"; }",
                f'user_home() {{ printf "%s" "{mini_home}"; }}',
                _function_source(
                    "path_file_has",
                    "dir_owner",
                    "as_user",
                    "home_parents",
                    "runner_home_dirs",
                    "ensure_user_path_in_runner",
                ),
                "ensure_user_path_in_runner",
            ]
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(tmp_path / "root"),
                "RUNNER_HOMES": str(mini_home),
                "RUNNER_HOME_PARENTS": "",
            }
        )
        res = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        content = path_file.read_text()
        expected_base = os.path.realpath(mini_home)
        parent_base = os.path.realpath(mini_home.parent)
        assert f"{expected_base}/.local/bin" in content, content
        assert f"{expected_base}/.bun/bin" in content, content
        assert f"{parent_base}/.local/bin" not in content, content


class TestRunnerHomePaths:
    """The knob names ABSOLUTE paths, and the script makes them so.

    The other two scripts in this repository resolve the knob's entries
    to absolute paths before they use them. This one did not, so a
    relative entry was resolved against whatever the working directory
    happened to be at the moment of use — and the provisioning SWITCHES
    USERS, which starts the switched command in the target's home: the
    same relative string names a different file there than it names
    here.
    """

    def test_a_relative_runner_home_is_resolved_to_an_absolute_path(self, tmp_path: Path) -> None:
        runner = tmp_path / "runner" / "actions-runner-linux"
        runner.mkdir(parents=True)

        homes = _runner_home_dirs({"RUNNER_HOMES": "runner/actions-runner-linux"}, cwd=tmp_path)

        assert homes == [str(runner)], f"the runner homes have to be absolute, got {homes}"

    def test_an_absolute_runner_home_is_left_alone(self, tmp_path: Path) -> None:
        runner = tmp_path / "runner" / "actions-runner-linux"
        runner.mkdir(parents=True)

        homes = _runner_home_dirs({"RUNNER_HOMES": str(runner)}, cwd=tmp_path)

        assert homes == [str(runner)], f"got {homes}"

    def test_a_relative_runner_home_still_gets_its_path_file_updated(self, tmp_path: Path) -> None:
        """The knob and the enumeration have to name the same file.

        The .path file is written through the enumeration, and the write
        runs as the runner user — in the runner user's home. A relative
        path would name a different file there than it names here.
        """
        runner = tmp_path / "runner" / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        _update_path_file(
            tmp_path,
            {"RUNNER_HOMES": "runner/actions-runner-linux"},
            parents=tmp_path / "no-home-parents",
            cwd=tmp_path,
        )

        content = path_file.read_text()
        assert str(runner.parent / ".local/bin") in content, (
            f"the runner's .path file was not updated: {content!r}"
        )

    def test_equivalent_spellings_of_the_same_runner_home_are_deduplicated(
        self, tmp_path: Path
    ) -> None:
        runner = tmp_path / "runner" / "actions-runner-linux"
        runner.mkdir(parents=True)

        homes = _runner_home_dirs(
            {
                "RUNNER_HOMES": (
                    f"./runner/actions-runner-linux/ runner/actions-runner-linux/ {runner}/ {runner}"
                )
            },
            cwd=tmp_path,
        )

        assert homes == [str(runner)], f"expected single canonical entry, got {homes}"

    def test_relative_runner_home_from_root_has_no_double_slash_and_dedups(self) -> None:
        homes = _runner_home_dirs(
            {"RUNNER_HOMES": "tmp /tmp ./tmp/ ./tmp/."},
            cwd=Path("/"),
        )

        assert homes == ["/tmp"], f"expected ['/tmp'] without leading '//', got {homes}"

    def test_symlinked_runner_home_keeps_logical_path_and_dedups(self, tmp_path: Path) -> None:
        real_runner = tmp_path / "mnt" / "data" / "actions-runner-linux"
        real_runner.mkdir(parents=True)
        user_home = tmp_path / "home" / "guest"
        user_home.mkdir(parents=True)
        symlink_runner = user_home / "actions-runner-linux"
        symlink_runner.symlink_to(real_runner)

        homes = _runner_home_dirs(
            {
                "RUNNER_HOMES": (
                    f"{symlink_runner} {symlink_runner}/ {symlink_runner}/. {real_runner}"
                )
            },
            cwd=tmp_path,
        )

        assert homes == [str(symlink_runner)], (
            f"expected logical symlink path preserved and physical target deduplicated, got {homes}"
        )

    def test_runner_home_dirs_does_not_leak_helper_function(self) -> None:
        script = "\n".join(
            [
                _function_source("home_parents", "runner_home_dirs"),
                "runner_home_dirs >/dev/null",
                "! declare -F emit_runner_dir >/dev/null",
            ]
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": "/nonexistent-home-for-the-test",
                "RUNNER_HOME_PARENTS": "",
                "RUNNER_HOMES": "",
            }
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"emit_runner_dir leaked into global scope: {result.stderr}"


class TestPathFileUpdate:
    """HIGH 1: the .path file must be replaced, not truncated in place.

    The runner reads its .path file when it starts a job. A file that is
    truncated in place and rewritten therefore hands the next job a
    truncated or empty PATH, and the job loses uv, bun and archgate — and
    the file is written on every provision run, so the window is not
    theoretical.
    """

    @staticmethod
    def _update_with_a_reader(home: Path, parents: Path, path_file: Path) -> str:
        """Update the .path file while a reader holds the old one open.

        The reader keeps its own descriptor on the file. If the file was
        replaced (written to a temporary file and renamed), the reader
        still sees the COMPLETE old content. If it was truncated in
        place, the reader sees the new content — or a truncated file.
        """
        script = "\n".join(
            [
                "log() { printf '[provision] %s\\n' \"$*\"; }",
                _function_source(
                    "path_file_has",
                    "dir_owner",
                    "as_user",
                    "home_parents",
                    "runner_home_dirs",
                    "ensure_user_path_in_runner",
                ),
                'exec 9<"$PATH_FILE"',
                "ensure_user_path_in_runner",
                "printf 'READER:'",
                "cat <&9",
            ]
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "RUNNER_HOME_PARENTS": str(parents),
                "PATH_FILE": str(path_file),
            }
        )
        result = subprocess.run(
            ["bash", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"failed: {result.stderr}"
        return result.stdout.split("READER:", 1)[-1]

    def test_a_reader_holding_the_file_open_still_sees_the_old_path(self, tmp_path: Path) -> None:
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        reader_output = self._update_with_a_reader(tmp_path, tmp_path / "homes", path_file)

        assert "/usr/local/bin:/usr/bin" in reader_output, (
            "a reader that holds the .path file open across the update must "
            f"still see the complete old PATH: {reader_output!r}"
        )
        assert ".local/bin" not in reader_output, (
            "the file was truncated in place instead of replaced: the reader "
            f"that holds it open sees the NEW content: {reader_output!r}"
        )
        written = path_file.read_text()
        assert ".local/bin" in written and "/usr/local/bin:/usr/bin" in written, (
            f"the file itself must carry the new entries and the old line: {written!r}"
        )
        assert written.count("\n") == 1, (
            f"runsvc.sh reads .path with cat; a second line glues entries: {written!r}"
        )

    def test_a_fragment_with_glob_characters_is_not_taken_for_present(self, tmp_path: Path) -> None:
        """The membership test must compare FIXED strings.

        The fragment was interpolated into a `case` pattern, so it was a
        glob: the owner home "runner[1]" made the pattern match the
        different directory "runner1", the entry was judged to be there
        already, and the runner never got the tool.
        """
        homes = tmp_path / "homes"
        owner = homes / "runner[1]"
        runner = owner / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        # A DIFFERENT directory whose name the glob would match.
        path_file.write_text(f"{os.path.realpath(homes / 'runner1')}/.local/bin\n")

        _update_path_file(tmp_path, parents=homes)

        content = path_file.read_text()
        expected = f"{os.path.realpath(owner)}/.local/bin"
        assert expected in content, (
            f"the fragment {expected} is not in the file and must be added: {content!r}"
        )

    def test_an_empty_path_file_gets_no_trailing_blank_line(self, tmp_path: Path) -> None:
        """A blank line is a PATH fragment that does not exist."""
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("")

        _update_path_file(tmp_path, parents=tmp_path / "homes")

        content = path_file.read_text()
        assert content.strip(), "the entries have to be written"
        assert not content.endswith("\n\n"), f"the file must not end with a blank line: {content!r}"


class TestHomeParentSelection:
    """Only the home parent of THIS platform may be scanned.

    On macOS /home is an autofs mount. A glob under it blocks until the
    automounter gives up, so a provision that scans both /home and /Users
    hangs on the macOS runners — it never finishes, so it never updates
    the .path file either.
    """

    def test_only_the_platform_parent_is_scanned_by_default(self) -> None:
        parents = _home_parents()
        expected = "/Users" if platform.system() == "Darwin" else "/home"
        assert parents == [expected], f"exactly one home parent may be scanned, got {parents}"

    def test_the_other_platforms_parent_is_never_scanned(self) -> None:
        other = "/home" if platform.system() == "Darwin" else "/Users"
        assert other not in _home_parents()

    def test_an_explicit_parent_overrides_the_default(self) -> None:
        parents = _home_parents({"RUNNER_HOME_PARENTS": "/srv/homes"})
        assert parents == ["/srv/homes"]

    def test_an_explicitly_empty_parent_list_scans_nothing(self) -> None:
        """An explicitly empty list means "the runner homes are not there".

        An UNSET variable means "use the platform default". The two were
        the same thing, so an operator who set the variable to the empty
        string — to say "the runner homes are somewhere else" — silently
        got the platform default instead and the provision wrote the
        .path file of every runner on the host.
        """
        assert _home_parents({"RUNNER_HOME_PARENTS": ""}) == []

    def test_an_explicitly_empty_parent_list_updates_no_runner(self, tmp_path: Path) -> None:
        fleet = tmp_path / "homes" / "guest"
        runner = fleet / "actions-runner-linux"
        runner.mkdir(parents=True)
        path_file = runner / ".path"
        path_file.write_text("/usr/local/bin:/usr/bin\n")

        _update_path_file(tmp_path, {"RUNNER_HOME_PARENTS": ""}, parents=tmp_path / "homes")

        assert path_file.read_text() == "/usr/local/bin:/usr/bin\n", (
            "an explicitly empty parent list must not scan anything"
        )
