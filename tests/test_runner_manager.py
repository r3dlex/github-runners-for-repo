"""Tests for runner_manager — covers the native actions/runner binary flow."""

from __future__ import annotations

import tarfile
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from github_runners_for_repo.config import RunnerConfig
from github_runners_for_repo.runner_manager import (
    DEFAULT_RUNNER_VERSION,
    GITHUB_RUNNER_RELEASES,
    PLATFORM_PACKAGES,
    PROVISION_SCRIPT,
    RunnerError,
    configure,
    detect_platform,
    download_url,
    install,
    labels,
    package_name,
    provision,
    remove,
    start,
    status,
    stop,
)


@pytest.fixture
def config():
    return RunnerConfig(
        github_access_token="ghp_test",
        github_repository="owner/repo",
        runner_count=2,
    )


@pytest.fixture
def org_config():
    return RunnerConfig(github_access_token="ghp_test", github_org="r3dlex")


@pytest.fixture
def installed_runner(tmp_path):
    """A tmp_path with a fake config.sh and run.sh and svc.sh present."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.sh").write_text("#!/bin/sh\n")
    (tmp_path / "config.sh").chmod(0o755)
    (tmp_path / "run.sh").write_text("#!/bin/sh\n")
    (tmp_path / "run.sh").chmod(0o755)
    (tmp_path / "svc.sh").write_text("#!/bin/sh\n")
    (tmp_path / "svc.sh").chmod(0o755)
    return tmp_path


class TestPlatformHelpers:
    def test_package_name_known_platform(self):
        assert (
            package_name("Linux", "x86_64", "2.334.0") == "actions-runner-linux-x64-2.334.0.tar.gz"
        )
        assert (
            package_name("Darwin", "arm64", "2.334.0") == "actions-runner-osx-arm64-2.334.0.tar.gz"
        )
        assert (
            package_name("Linux", "arm64", "2.334.0") == "actions-runner-linux-arm64-2.334.0.tar.gz"
        )
        assert (
            package_name("Linux", "aarch64", "2.334.0")
            == "actions-runner-linux-arm64-2.334.0.tar.gz"
        )
        assert package_name("Windows", "AMD64", "2.334.0") == "actions-runner-win-x64-2.334.0.zip"

    def test_package_name_unknown_platform_raises(self):
        with pytest.raises(RunnerError, match="Unsupported platform"):
            package_name("Plan9", "mips", "2.334.0")

    def test_download_url_format(self):
        url = download_url("2.334.0")
        assert url.startswith(GITHUB_RUNNER_RELEASES)
        assert "v2.334.0" in url
        # Filename should match what the current host expects
        os_name, arch = detect_platform()
        if (os_name, arch) in PLATFORM_PACKAGES:
            assert package_name(os_name, arch, "2.334.0") in url


class TestProvision:
    def test_provision_script_is_bundled(self):
        assert PROVISION_SCRIPT.exists()
        assert PROVISION_SCRIPT.name == "provision-host.sh"

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_provision_runs_bundled_script(self, mock_run, config, capsys):
        mock_run.return_value = MagicMock(returncode=0)
        provision(config)
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "bash"
        assert cmd[1] == str(PROVISION_SCRIPT)
        assert mock_run.call_args[1]["check"] is True
        captured = capsys.readouterr()
        assert "Provisioning host" in captured.out
        assert "complete" in captured.out

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_provision_non_interactive_passes_the_flag(self, mock_run, config):
        mock_run.return_value = MagicMock(returncode=0)
        provision(config, non_interactive=True)
        cmd = mock_run.call_args[0][0]
        assert "--non-interactive" in cmd

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_provision_missing_script_raises(self, mock_run, config):
        with patch("github_runners_for_repo.runner_manager.PROVISION_SCRIPT") as fake:
            fake.exists.return_value = False
            with pytest.raises(RunnerError, match="Provisioning script not found"):
                provision(config)
        mock_run.assert_not_called()


class TestInstall:
    @patch("github_runners_for_repo.runner_manager.urllib.request.urlretrieve")
    @patch("github_runners_for_repo.runner_manager.tarfile.open")
    def test_install_downloads_and_extracts(self, mock_tar, mock_urlretrieve, config, tmp_path):
        mock_tar_ctx = MagicMock()
        mock_tar.return_value.__enter__.return_value = mock_tar_ctx
        target = tmp_path / "runner"

        result = install(config, target, version="2.334.0")

        assert result == target.resolve()
        mock_urlretrieve.assert_called_once()
        called_url = mock_urlretrieve.call_args[0][0]
        assert called_url.startswith(GITHUB_RUNNER_RELEASES)
        assert "v2.334.0" in called_url
        mock_tar_ctx.extractall.assert_called_once_with(target.resolve())

    @patch("github_runners_for_repo.runner_manager.urllib.request.urlretrieve")
    def test_install_uses_default_version(self, mock_urlretrieve, config, tmp_path):
        mock_urlretrieve.return_value = None
        mock_tar = MagicMock()
        with patch("github_runners_for_repo.runner_manager.tarfile.open", mock_tar):
            install(config, tmp_path / "r")
        called_url = mock_urlretrieve.call_args[0][0]
        assert f"v{DEFAULT_RUNNER_VERSION}" in called_url

    @patch("github_runners_for_repo.runner_manager.urllib.request.urlretrieve")
    def test_install_propagates_url_error(self, mock_urlretrieve, config, tmp_path):
        mock_urlretrieve.side_effect = urllib.error.URLError("net down")
        with pytest.raises(RunnerError, match="Failed to download"):
            install(config, tmp_path / "r", version="2.334.0")

    @patch("github_runners_for_repo.runner_manager.urllib.request.urlretrieve")
    def test_install_propagates_tar_error(self, mock_urlretrieve, config, tmp_path):
        mock_urlretrieve.return_value = None
        mock_tar = MagicMock()
        mock_tar.return_value.__enter__.side_effect = tarfile.TarError("bad")
        with patch("github_runners_for_repo.runner_manager.tarfile.open", mock_tar):
            with pytest.raises(RunnerError, match="Failed to extract"):
                install(config, tmp_path / "r", version="2.334.0")

    def test_install_creates_target_dir(self, config, tmp_path):
        target = tmp_path / "deep" / "nested" / "runner"
        with (
            patch("github_runners_for_repo.runner_manager.urllib.request.urlretrieve"),
            patch("github_runners_for_repo.runner_manager.tarfile.open", MagicMock()),
        ):
            install(config, target, version="2.334.0")
        assert target.exists()


class TestConfigure:
    @pytest.fixture(autouse=True)
    def _non_root_env(self, monkeypatch):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1000, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch("github_runners_for_repo.runner_manager.get_registration_token")
    def test_configure_runs_config_sh(self, mock_token, mock_run, config, installed_runner, capsys):
        mock_token.return_value = "TKN123"
        mock_run.return_value = MagicMock(returncode=0)

        configure(
            config,
            installed_runner,
            name="my-runner",
            labels="self-hosted,linux,x64,r3dlex-org",
            runner_group="Default",
        )

        mock_token.assert_called_once_with(config)
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        cwd = mock_run.call_args[1].get("cwd")
        assert cmd[0] == str(installed_runner / "config.sh")
        assert "--url" in cmd
        assert config.runner_url in cmd
        assert "--token" in cmd
        assert "TKN123" in cmd
        assert "--name" in cmd
        assert "my-runner" in cmd
        assert "--labels" in cmd
        assert "self-hosted,linux,x64,r3dlex-org" in cmd
        assert "--runnergroup" in cmd
        assert "Default" in cmd
        assert "--unattended" in cmd
        assert "--replace" in cmd
        assert cwd == installed_runner

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch("github_runners_for_repo.runner_manager.get_registration_token")
    def test_configure_no_replace_omits_flag(self, mock_token, mock_run, config, installed_runner):
        mock_token.return_value = "TKN"
        mock_run.return_value = MagicMock(returncode=0)

        configure(
            config,
            installed_runner,
            name="r",
            labels="a,b",
            runner_group="Default",
            replace=False,
        )

        cmd = mock_run.call_args[0][0]
        assert "--replace" not in cmd

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch("github_runners_for_repo.runner_manager.get_registration_token")
    def test_configure_with_work_dir(self, mock_token, mock_run, config, installed_runner):
        mock_token.return_value = "TKN"
        mock_run.return_value = MagicMock(returncode=0)

        configure(
            config,
            installed_runner,
            name="r",
            labels="a,b",
            runner_group="Default",
            work_dir="/tmp/runner-work",
        )

        cmd = mock_run.call_args[0][0]
        assert "--work" in cmd
        assert "/tmp/runner-work" in cmd

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch("github_runners_for_repo.runner_manager.get_registration_token")
    def test_configure_org_uses_org_url(self, mock_token, mock_run, org_config, installed_runner):
        mock_token.return_value = "TKN"
        mock_run.return_value = MagicMock(returncode=0)

        configure(
            org_config,
            installed_runner,
            name="r",
            labels="a,b",
            runner_group="Default",
        )

        cmd = mock_run.call_args[0][0]
        assert "https://github.com/r3dlex" in cmd

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch("github_runners_for_repo.runner_manager.get_registration_token")
    def test_configure_uses_config_defaults(self, mock_token, mock_run, config, installed_runner):
        mock_token.return_value = "TKN"
        mock_run.return_value = MagicMock(returncode=0)

        configure(config, installed_runner, name="r")

        cmd = mock_run.call_args[0][0]
        assert config.runner_labels in cmd
        assert config.runner_group in cmd

    def test_configure_requires_installed_runner(self, config, tmp_path):
        with pytest.raises(RunnerError, match="config.sh missing"):
            configure(config, tmp_path, name="r")


class TestStart:
    @pytest.fixture(autouse=True)
    def _non_root_env(self, monkeypatch):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1000, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)

    @patch("github_runners_for_repo.runner_manager.os.execv")
    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_start_foreground_uses_run_sh(
        self, mock_run, mock_execv, config, installed_runner, capsys
    ):
        start(config, installed_runner, as_service=False)
        mock_execv.assert_called_once()
        assert str(installed_runner / "run.sh") in mock_execv.call_args[0][0]
        mock_run.assert_not_called()
        captured = capsys.readouterr()
        assert "Starting runner in foreground" in captured.out

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_start_as_service_uses_svc_sh(self, mock_run, config, installed_runner, capsys):
        start(config, installed_runner, as_service=True)
        assert mock_run.call_count == 2
        first = mock_run.call_args_list[0][0][0]
        second = mock_run.call_args_list[1][0][0]
        assert first[0].endswith("svc.sh") and first[1] == "install"
        assert second[0].endswith("svc.sh") and second[1] == "start"
        assert mock_run.call_args_list[0][1]["cwd"] == installed_runner
        captured = capsys.readouterr()
        assert "Runner service installed and started" in captured.out

    def test_start_as_service_without_svc_raises(self, config, tmp_path):
        (tmp_path / "config.sh").write_text("#!/bin/sh\n")
        (tmp_path / "run.sh").write_text("#!/bin/sh\n")
        with pytest.raises(RunnerError, match="svc.sh not found"):
            start(config, tmp_path, as_service=True)

    def test_start_foreground_without_run_sh_raises(self, config, tmp_path):
        (tmp_path / "config.sh").write_text("#!/bin/sh\n")
        with pytest.raises(RunnerError, match="run.sh not found"):
            start(config, tmp_path, as_service=False)


class TestStop:
    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_stop_with_svc_runs_stop_and_uninstall(
        self, mock_run, config, installed_runner, capsys
    ):
        stop(config, installed_runner)
        assert mock_run.call_count == 2
        assert mock_run.call_args_list[0][0][0][-1] == "stop"
        assert mock_run.call_args_list[1][0][0][-1] == "uninstall"
        captured = capsys.readouterr()
        assert "stopped and uninstalled" in captured.out

    def test_stop_without_svc_prints_hint(self, config, tmp_path, capsys):
        stop(config, tmp_path)
        captured = capsys.readouterr()
        assert "No svc.sh found" in captured.out


class TestStatus:
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_status_with_runners(self, mock_list, config, capsys):
        mock_list.return_value = [
            {
                "id": 7,
                "name": "runner-1",
                "status": "online",
                "busy": False,
                "os": "linux",
                "labels": [{"name": "self-hosted"}, {"name": "linux"}],
            }
        ]
        status(config)
        captured = capsys.readouterr()
        assert "https://github.com/owner/repo" in captured.out
        assert "scope=repo" in captured.out
        assert "runner-1" in captured.out
        assert "id=7" in captured.out
        assert "self-hosted" in captured.out

    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_status_org_scope(self, mock_list, org_config, capsys):
        mock_list.return_value = []
        status(org_config)
        captured = capsys.readouterr()
        assert "https://github.com/r3dlex" in captured.out
        assert "scope=org" in captured.out
        assert "No runners registered" in captured.out

    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_status_handles_api_failure(self, mock_list, config, capsys):
        mock_list.side_effect = RuntimeError("boom")
        status(config)
        captured = capsys.readouterr()
        assert "Could not fetch runners" in captured.err
        assert "boom" in captured.err


class TestRemove:
    @patch("github_runners_for_repo.runner_manager.remove_runner")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_remove_finds_and_deletes(self, mock_list, mock_delete, config, capsys):
        mock_list.return_value = [{"id": 42, "name": "r1"}, {"id": 43, "name": "r2"}]
        remove(config, "r2")
        mock_delete.assert_called_once_with(config, 43)
        captured = capsys.readouterr()
        assert "r2" in captured.out
        assert "id=43" in captured.out
        assert "removed" in captured.out

    @patch("github_runners_for_repo.runner_manager.remove_runner")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_remove_missing_name_is_noop(self, mock_list, mock_delete, config, capsys):
        mock_list.return_value = [{"id": 1, "name": "r1"}]
        remove(config, "ghost")
        mock_delete.assert_not_called()
        captured = capsys.readouterr()
        assert "not found" in captured.out


class TestNonRootGuard:
    def test_configure_refuses_root_euid(self, monkeypatch, config, installed_runner):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        with pytest.raises(RunnerError, match="Refusing to configure runner as root"):
            configure(config, installed_runner, name="r1")

    @pytest.mark.parametrize("raw", ["1", "0", "false", " "])
    def test_configure_refuses_any_non_empty_runasroot_env(
        self, monkeypatch, config, installed_runner, raw
    ):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1001, raising=False
        )
        monkeypatch.setenv("RUNNER_ALLOW_RUNASROOT", raw)
        with pytest.raises(RunnerError, match="RUNNER_ALLOW_RUNASROOT"):
            configure(config, installed_runner, name="r1")

    def test_start_refuses_root_euid_foreground(self, monkeypatch, config, installed_runner):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        with pytest.raises(RunnerError, match="Refusing to start runner as root"):
            start(config, installed_runner, as_service=False)

    def test_start_service_refuses_runasroot_env(self, monkeypatch, config, installed_runner):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1001, raising=False
        )
        monkeypatch.setenv("RUNNER_ALLOW_RUNASROOT", "0")
        with pytest.raises(RunnerError, match="RUNNER_ALLOW_RUNASROOT"):
            start(config, installed_runner, as_service=True)

    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Darwin", "arm64")
    )
    def test_start_service_macos_refuses_root_euid(
        self, _mock_plat, monkeypatch, config, installed_runner
    ):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        with pytest.raises(RunnerError, match="Refusing to start runner as root"):
            start(config, installed_runner, as_service=True)

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_uses_explicit_non_root_service_user(
        self, _mock_plat, mock_run, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwnam.return_value = MagicMock(pw_uid=1001, pw_name="runner")
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        monkeypatch.delenv("SUDO_USER", raising=False)

        start(config, installed_runner, as_service=True, service_user="runner")
        assert mock_run.call_args_list[0][0][0] == [
            str(installed_runner / "svc.sh"),
            "install",
            "runner",
        ]
        assert mock_run.call_args_list[1][0][0] == [str(installed_runner / "svc.sh"), "start"]

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_resolves_sudo_user(
        self, _mock_plat, mock_run, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwnam.return_value = MagicMock(pw_uid=1000, pw_name="andre")
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        monkeypatch.setenv("SUDO_USER", "andre")

        start(config, installed_runner, as_service=True)
        assert mock_run.call_args_list[0][0][0][-1] == "andre"

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_falls_back_to_target_dir_owner(
        self, _mock_plat, mock_run, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwuid.return_value = MagicMock(pw_uid=1001, pw_name="runner")
        fake_pwd.getpwnam.return_value = MagicMock(pw_uid=1001, pw_name="runner")
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        monkeypatch.delenv("SUDO_USER", raising=False)

        with patch("pathlib.Path.stat", return_value=MagicMock(st_uid=1001)):
            start(config, installed_runner, as_service=True)
        assert mock_run.call_args_list[0][0][0][-1] == "runner"

    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_refuses_when_no_non_root_user_resolved(
        self, _mock_plat, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwuid.side_effect = KeyError(1001)
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        monkeypatch.delenv("SUDO_USER", raising=False)

        with patch("pathlib.Path.stat", return_value=MagicMock(st_uid=1001)):
            with pytest.raises(RunnerError, match="without a non-root service user"):
                start(config, installed_runner, as_service=True)

    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_refuses_root_owned_dir_without_sudo_user(
        self, _mock_plat, monkeypatch, config, installed_runner
    ):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        monkeypatch.delenv("SUDO_USER", raising=False)

        with patch("pathlib.Path.stat", return_value=MagicMock(st_uid=0)):
            with pytest.raises(RunnerError, match="without a non-root service user"):
                start(config, installed_runner, as_service=True)

    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_refuses_root_service_user_and_unknown_user(
        self, _mock_plat, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwnam.return_value = MagicMock(pw_uid=0, pw_name="root")
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)

        with pytest.raises(RunnerError, match="uid=0"):
            start(config, installed_runner, as_service=True, service_user="root")

        fake_pwd.getpwnam.side_effect = KeyError("ghost")
        with pytest.raises(RunnerError, match="does not exist"):
            start(config, installed_runner, as_service=True, service_user="ghost")

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_linux_root_without_pwd_module(
        self, _mock_plat, mock_run, monkeypatch, config, installed_runner
    ):
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", None)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)

        with pytest.raises(RunnerError, match="root user 'root'"):
            start(config, installed_runner, as_service=True, service_user="root")

        start(config, installed_runner, as_service=True, service_user="runner")
        assert mock_run.call_args_list[0][0][0][-1] == "runner"

    @patch("github_runners_for_repo.runner_manager.subprocess.run")
    def test_start_service_non_root_forwards_validated_service_user(
        self, mock_run, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwnam.return_value = MagicMock(pw_uid=1001, pw_name="runner")
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1000, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        start(config, installed_runner, as_service=True, service_user=" runner ")
        assert mock_run.call_args_list[0][0][0] == [
            str(installed_runner / "svc.sh"),
            "install",
            "runner",
        ]

    @patch(
        "github_runners_for_repo.runner_manager.detect_platform", return_value=("Linux", "x86_64")
    )
    def test_start_service_explicit_blank_service_user_does_not_fallback(
        self, _mock_plat, monkeypatch, config, installed_runner
    ):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 0, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        monkeypatch.setenv("SUDO_USER", "andre")
        with pytest.raises(RunnerError, match="must not be empty"):
            start(config, installed_runner, as_service=True, service_user="")
        with pytest.raises(RunnerError, match="must not be empty"):
            start(config, installed_runner, as_service=True, service_user="   ")

    def test_start_foreground_rejects_service_user(self, monkeypatch, config, installed_runner):
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1000, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        with pytest.raises(RunnerError, match="only be used with --service"):
            start(config, installed_runner, as_service=False, service_user="runner")

    def test_start_service_non_root_rejects_root_service_user(
        self, monkeypatch, config, installed_runner
    ):
        fake_pwd = MagicMock()
        fake_pwd.getpwnam.return_value = MagicMock(pw_uid=0, pw_name="root")
        monkeypatch.setattr("github_runners_for_repo.runner_manager._pwd", fake_pwd)
        monkeypatch.setattr(
            "github_runners_for_repo.runner_manager.os.geteuid", lambda: 1000, raising=False
        )
        monkeypatch.delenv("RUNNER_ALLOW_RUNASROOT", raising=False)
        with pytest.raises(RunnerError, match="uid=0"):
            start(config, installed_runner, as_service=True, service_user="root")


class TestLabels:
    @patch("github_runners_for_repo.runner_manager.list_runner_labels")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_list_labels_for_runner(self, mock_runners, mock_list_labels, org_config, capsys):
        mock_runners.return_value = [{"id": 233, "name": "r3dlex-linux-x64-5"}]
        mock_list_labels.return_value = [
            {"name": "self-hosted", "type": "read-only"},
            {"name": "r3dlex-org", "type": "custom"},
        ]
        result = labels(org_config, "r3dlex-linux-x64-5")
        assert [lbl["name"] for lbl in result] == ["self-hosted", "r3dlex-org"]
        mock_list_labels.assert_called_once_with(org_config, 233)
        captured = capsys.readouterr()
        assert "r3dlex-linux-x64-5" in captured.out
        assert "r3dlex-org" in captured.out

    @patch("github_runners_for_repo.runner_manager.add_runner_labels")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_add_labels_deduplicates_and_strips(self, mock_runners, mock_add, org_config):
        mock_runners.return_value = [{"id": 233, "name": "x64-5"}]
        mock_add.return_value = [{"name": "ubuntu-latest"}, {"name": "r3dlex-x64-docker"}]

        result = labels(
            org_config, "x64-5", add=[" ubuntu-latest ", "r3dlex-x64-docker", "ubuntu-latest"]
        )
        assert len(result) == 2
        mock_add.assert_called_once_with(org_config, 233, ["ubuntu-latest", "r3dlex-x64-docker"])

    @patch("github_runners_for_repo.runner_manager.remove_runner_label")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_remove_labels_in_order(self, mock_runners, mock_remove, org_config):
        mock_runners.return_value = [{"id": 233, "name": "x64-5"}]
        mock_remove.side_effect = [
            [{"name": "self-hosted"}, {"name": "extra"}],
            [{"name": "self-hosted"}],
        ]
        result = labels(org_config, "x64-5", remove=["r3dlex-org", "extra"])
        assert result == [{"name": "self-hosted"}]
        assert mock_remove.call_count == 2
        mock_remove.assert_any_call(org_config, 233, "r3dlex-org")
        mock_remove.assert_any_call(org_config, 233, "extra")

    @patch("github_runners_for_repo.runner_manager.remove_runner_label")
    @patch("github_runners_for_repo.runner_manager.add_runner_labels")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_add_and_remove_in_same_call(self, mock_runners, mock_add, mock_remove, org_config):
        mock_runners.return_value = [{"id": 233, "name": "x64-5"}]
        mock_add.return_value = [{"name": "r3dlex-org"}, {"name": "r3dlex-x64-docker"}]
        mock_remove.return_value = [{"name": "r3dlex-x64-docker"}]

        result = labels(org_config, "x64-5", add=["r3dlex-x64-docker"], remove=["r3dlex-org"])
        assert result == [{"name": "r3dlex-x64-docker"}]
        mock_add.assert_called_once_with(org_config, 233, ["r3dlex-x64-docker"])
        mock_remove.assert_called_once_with(org_config, 233, "r3dlex-org")

    @patch("github_runners_for_repo.runner_manager.set_runner_labels")
    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_replace_labels_and_clear_empty(self, mock_runners, mock_set, org_config):
        mock_runners.return_value = [{"id": 233, "name": "x64-5"}]
        mock_set.return_value = [{"name": "self-hosted"}]

        result = labels(org_config, "x64-5", replace=[])
        assert result == [{"name": "self-hosted"}]
        mock_set.assert_called_once_with(org_config, 233, [])

    def test_replace_cannot_combine_with_add_or_remove(self, org_config):
        with pytest.raises(RunnerError, match="Cannot combine --set"):
            labels(org_config, "x64-5", add=["a"], replace=["b"])
        with pytest.raises(RunnerError, match="Cannot combine --set"):
            labels(org_config, "x64-5", remove=["a"], replace=["b"])

    @pytest.mark.parametrize(("add_lbl", "remove_lbl"), [("foo", "foo"), ("Foo", "foo")])
    def test_overlapping_add_and_remove_raises(self, org_config, add_lbl, remove_lbl):
        with pytest.raises(RunnerError, match="Cannot both add and remove"):
            labels(org_config, "x64-5", add=[add_lbl], remove=[remove_lbl])

    @pytest.mark.parametrize("dot_label", [".", "..", " .. "])
    def test_dot_segment_label_raises(self, org_config, dot_label):
        with pytest.raises(RunnerError, match="dot segments"):
            labels(org_config, "x64-5", remove=[dot_label])

    def test_blank_label_raises(self, org_config):
        with pytest.raises(RunnerError, match="must not be empty"):
            labels(org_config, "x64-5", add=["valid", "  "])

    def test_empty_add_list_raises(self, org_config):
        with pytest.raises(RunnerError, match="At least one non-empty label"):
            labels(org_config, "x64-5", add=[])

    @patch("github_runners_for_repo.runner_manager.list_runners")
    def test_missing_runner_raises(self, mock_runners, org_config):
        mock_runners.return_value = [{"id": 1, "name": "other"}]
        with pytest.raises(RunnerError, match="not found"):
            labels(org_config, "ghost")


# Imported here (not at top) to keep the test header tidy and to avoid
# clashing with the pytest fixtures above.
