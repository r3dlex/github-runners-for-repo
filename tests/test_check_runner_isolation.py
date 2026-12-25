"""Tests for tools/check_runner_isolation.py."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "check_runner_isolation.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_runner_isolation", TOOL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load_tool()


class TestUidCheck:
    def test_non_zero_uid_passes(self) -> None:
        uid, err = tool.check_non_root_uid(geteuid=lambda: 1001)
        assert uid == 1001
        assert err is None

    def test_root_uid_fails(self) -> None:
        uid, err = tool.check_non_root_uid(geteuid=lambda: 0)
        assert uid == 0
        assert err is not None
        assert "euid=0" in err

    def test_missing_geteuid_returns_none(self, monkeypatch) -> None:
        monkeypatch.delattr(tool.os, "geteuid", raising=False)
        uid, err = tool.check_non_root_uid()
        assert uid is None
        assert err is None


class TestRunAsRootEnvCheck:
    @pytest.mark.parametrize("value", ["1", "0", "false", "true", "TRUE", "yes", "on", " "])
    def test_any_non_empty_value_fails(self, value: str) -> None:
        err = tool.check_run_as_root_env(env={"RUNNER_ALLOW_RUNASROOT": value})
        assert err is not None
        assert "RUNNER_ALLOW_RUNASROOT" in err

    @pytest.mark.parametrize("env", [{}, {"RUNNER_ALLOW_RUNASROOT": ""}])
    def test_unset_or_empty_passes(self, env: dict[str, str]) -> None:
        assert tool.check_run_as_root_env(env=env) is None


class TestChmodProbe:
    def test_permission_error_passes_and_cleans_up_probe_file(self, tmp_path: Path) -> None:
        def deny(_path: Path) -> str:
            raise PermissionError("Permission denied")

        err = tool.check_chmod_enforced(tmp_path, read_file=deny)
        assert err is None
        assert list(tmp_path.iterdir()) == []

    def test_readable_000_file_fails_and_cleans_up_probe_file(self, tmp_path: Path) -> None:
        err = tool.check_chmod_enforced(tmp_path, read_file=lambda _path: "probe\n")
        assert err is not None
        assert "CAP_DAC_OVERRIDE" in err
        assert list(tmp_path.iterdir()) == []

    def test_missing_temp_dir_raises_oserror(self, tmp_path: Path) -> None:
        with pytest.raises(OSError, match="does not exist"):
            tool.check_chmod_enforced(tmp_path / "missing")

    def test_non_posix_skips_chmod_probe(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(tool.os, "name", "nt")
        assert tool.check_chmod_enforced(tmp_path / "missing") is None

    @pytest.mark.skipif(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="real POSIX chmod 0o000 enforcement requires non-root POSIX host",
    )
    def test_real_filesystem_probe_enforces_eacces_on_non_root_host(self, tmp_path: Path) -> None:
        assert tool.check_chmod_enforced(tmp_path) is None
        assert list(tmp_path.iterdir()) == []


class TestRunChecksAndMain:
    def test_all_checks_passing_returns_zero(self, tmp_path: Path) -> None:
        def deny(_path: Path) -> str:
            raise PermissionError("Permission denied")

        code, uid, errors = tool.run_checks(
            tmp_path,
            env={},
            geteuid=lambda: 1001,
            read_file=deny,
        )
        assert code == 0
        assert uid == 1001
        assert errors == []

    def test_root_and_env_and_bypass_collect_all_errors(self, tmp_path: Path) -> None:
        code, uid, errors = tool.run_checks(
            tmp_path,
            env={"RUNNER_ALLOW_RUNASROOT": "0"},
            geteuid=lambda: 0,
            read_file=lambda _path: "probe\n",
        )
        assert code == 1
        assert uid == 0
        assert len(errors) == 3

    def test_missing_temp_dir_returns_exit_two_and_preserves_prior_errors(
        self, tmp_path: Path
    ) -> None:
        code, uid, errors = tool.run_checks(
            tmp_path / "missing",
            env={"RUNNER_ALLOW_RUNASROOT": "1"},
            geteuid=lambda: 0,
        )
        assert code == 2
        assert uid == 0
        assert len(errors) == 3
        assert "euid=0" in errors[0]
        assert "RUNNER_ALLOW_RUNASROOT" in errors[1]
        assert "could not run POSIX permission probe" in errors[2]

    def test_main_prints_ok_on_success(self, tmp_path: Path, monkeypatch, capsys) -> None:
        monkeypatch.setattr(tool, "run_checks", lambda _dir, **_kwargs: (0, 1001, []))
        assert tool.main(["--temp-dir", str(tmp_path)]) == 0
        captured = capsys.readouterr()
        assert "Runner isolation OK" in captured.out
        assert "euid=1001" in captured.out

    def test_main_prints_na_when_uid_unavailable(self, tmp_path: Path, monkeypatch, capsys) -> None:
        monkeypatch.setattr(tool, "run_checks", lambda _dir, **_kwargs: (0, None, []))
        assert tool.main(["--temp-dir", str(tmp_path)]) == 0
        captured = capsys.readouterr()
        assert "euid=n/a" in captured.out

    def test_main_prints_github_errors_to_stdout_on_failure(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        monkeypatch.setattr(tool, "run_checks", lambda _dir, **_kwargs: (1, 0, ["runner is root"]))
        assert tool.main(["--temp-dir", str(tmp_path)]) == 1
        captured = capsys.readouterr()
        assert "::error::runner is root" in captured.out
        assert captured.err == ""


class TestSystemdUserUnitDefinitions:
    def _write_unit(self, tmp_path: Path, name: str, text: str, dropin: str | None = None) -> None:
        unit = tmp_path / name
        unit.write_text(text, encoding="utf-8")
        if dropin is not None:
            drop_dir = tmp_path / f"{name}.d"
            drop_dir.mkdir()
            (drop_dir / "override.conf").write_text(dropin, encoding="utf-8")

    def test_missing_systemd_home_yields_no_errors(self, tmp_path: Path) -> None:
        assert tool.check_systemd_user_units(tmp_path / "absent") == []

    def test_landmine_unit_without_counter_directive_fails(self, tmp_path: Path) -> None:
        self._write_unit(
            tmp_path,
            "actions.runner.r3dlex-linux-x64-3.service",
            "[Service]\nEnvironment=RUNNER_ALLOW_RUNASROOT=0\nEnvironment=DOCKER_HOST=unix:///x.sock\n",
        )
        errors = tool.check_systemd_user_units(tmp_path)
        assert len(errors) == 1
        assert "r3dlex-linux-x64-3" in errors[0]
        assert "RUNNER_ALLOW_RUNASROOT" in errors[0]
        assert "UnsetEnvironment" in errors[0]

    def test_quoted_definition_is_detected(self, tmp_path: Path) -> None:
        self._write_unit(
            tmp_path,
            "actions.runner.x.service",
            '[Service]\nEnvironment="RUNNER_ALLOW_RUNASROOT=false"\n',
        )
        errors = tool.check_systemd_user_units(tmp_path)
        assert len(errors) == 1

    def test_unset_environment_counter_directive_makes_unit_safe(self, tmp_path: Path) -> None:
        self._write_unit(
            tmp_path,
            "actions.runner.x.service",
            "[Service]\nEnvironment=RUNNER_ALLOW_RUNASROOT=0\n",
            dropin="[Service]\nUnsetEnvironment=RUNNER_ALLOW_RUNASROOT\n",
        )
        assert tool.check_systemd_user_units(tmp_path) == []

    def test_unset_environment_with_multiple_variables_counts(self, tmp_path: Path) -> None:
        self._write_unit(
            tmp_path,
            "actions.runner.x.service",
            "[Service]\nEnvironment=RUNNER_ALLOW_RUNASROOT=1\n",
            dropin="[Service]\nUnsetEnvironment=DISPLAY RUNNER_ALLOW_RUNASROOT SSH_AUTH_SOCK\n",
        )
        assert tool.check_systemd_user_units(tmp_path) == []

    def test_non_runner_units_are_ignored(self, tmp_path: Path) -> None:
        self._write_unit(
            tmp_path,
            "unrelated.service",
            "[Service]\nEnvironment=RUNNER_ALLOW_RUNASROOT=1\n",
        )
        assert tool.check_systemd_user_units(tmp_path) == []

    def test_unreadable_unit_reports_manual_verification(self, tmp_path: Path) -> None:
        self._write_unit(tmp_path, "actions.runner.x.service", "[Service]\n")

        def deny(_path: Path) -> str:
            raise PermissionError("Permission denied")

        errors = tool.check_systemd_user_units(tmp_path, read_text=deny)
        assert len(errors) == 1
        assert "could not be read" in errors[0]

    def test_wiring_run_checks_appends_unit_errors(self, tmp_path: Path) -> None:
        unit_home = tmp_path / "units"
        unit_home.mkdir()
        (unit_home / "actions.runner.x.service").write_text(
            "[Service]\nEnvironment=RUNNER_ALLOW_RUNASROOT=0\n", encoding="utf-8"
        )

        def deny(_path: Path) -> str:
            raise PermissionError("Permission denied")

        code, uid, errors = tool.run_checks(
            tmp_path,
            env={},
            geteuid=lambda: 1001,
            read_file=deny,
            systemd_home=unit_home,
        )
        assert code == 1
        assert uid == 1001
        assert len(errors) == 1
        assert "RUNNER_ALLOW_RUNASROOT" in errors[0]

    def test_wiring_run_checks_skips_units_when_home_is_none(self, tmp_path: Path) -> None:
        def deny(_path: Path) -> str:
            raise PermissionError("Permission denied")

        code, uid, errors = tool.run_checks(
            tmp_path,
            env={},
            geteuid=lambda: 1001,
            read_file=deny,
            systemd_home=None,
        )
        assert code == 0
        assert errors == []

    def test_main_passes_systemd_home_derived_from_user_home(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        seen: dict[str, object] = {}

        def fake_run_checks(temp_dir, *, systemd_home=None, **_kwargs):
            seen["systemd_home"] = systemd_home
            return 0, 1001, []

        monkeypatch.setattr(tool.Path, "home", classmethod(lambda cls: tmp_path))
        monkeypatch.setattr(tool, "run_checks", fake_run_checks)
        assert tool.main(["--temp-dir", str(tmp_path)]) == 0
        assert seen["systemd_home"] == tmp_path / ".config" / "systemd" / "user"

    def test_main_fails_on_landmine_unit_in_real_home_layout(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        units = tmp_path / ".config" / "systemd" / "user"
        units.mkdir(parents=True)
        (units / "actions.runner.r3dlex-linux-x64-9.service").write_text(
            "[Service]\nEnvironment=RUNNER_ALLOW_RUNASROOT=0\n", encoding="utf-8"
        )
        monkeypatch.setattr(tool.Path, "home", classmethod(lambda cls: tmp_path))
        assert tool.main(["--temp-dir", str(tmp_path)]) == 1
        captured = capsys.readouterr()
        assert (
            "::error::systemd user unit actions.runner.r3dlex-linux-x64-9.service" in captured.out
        )


class TestRunnerHealthWorkflowWiring:
    def test_runner_health_workflow_runs_isolation_check_after_python_setup(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "runner-health.yml").read_text(
            encoding="utf-8"
        )
        setup_idx = workflow.index("actions/setup-python@v5")
        probe_idx = workflow.index("python3 tools/check_runner_isolation.py")
        assert setup_idx < probe_idx
