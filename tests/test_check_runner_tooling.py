"""Tests for the linux-x64 heartbeat tooling and env-presence check."""

from __future__ import annotations

import subprocess

from tools.check_runner_tooling import (
    NODE_MAJOR,
    PRESENCE_ENV_VARS,
    X64_TOOLS,
    _runner_env_keys,
    check_env_present,
    check_node_major,
    check_pnpm_version,
    evaluate_tier,
    main,
)


def test_other_tiers_skip_the_x64_contract() -> None:
    assert evaluate_tier("linux-arm64-standard") == []
    assert evaluate_tier("mac-arm64-primary") == []


def test_x64_contract_includes_superman_archgate_and_never_requires_app_key() -> None:
    assert "superman" in X64_TOOLS
    assert "archgate" in X64_TOOLS
    assert PRESENCE_ENV_VARS == ("SUPERMAN_DENO_BIN", "ARCHGATE_BIN")
    assert NODE_MAJOR == "26"
    assert "SUPERMAN_APP_KEY_PATH" not in PRESENCE_ENV_VARS


def test_env_presence_never_requires_reading_a_value_beyond_emptiness() -> None:
    assert check_env_present("SUPERMAN_DENO_BIN", {"SUPERMAN_DENO_BIN": "/secret/path"}) is None
    missing = check_env_present("SUPERMAN_DENO_BIN", {}, runner_keys=set())
    assert missing is not None and "SUPERMAN_DENO_BIN" in missing
    assert "/secret/path" not in missing
    empty = check_env_present("SUPERMAN_DENO_BIN", {"SUPERMAN_DENO_BIN": ""}, runner_keys=set())
    assert empty is not None and "SUPERMAN_DENO_BIN" in empty
    assert check_env_present("SUPERMAN_DENO_BIN", {}, runner_keys={"SUPERMAN_DENO_BIN"}) is None


def test_pnpm_version_must_match_the_pin() -> None:
    def run(*_a, **_k):
        return subprocess.CompletedProcess(["pnpm", "--version"], 0, "12.29.0\n", "")

    assert check_pnpm_version(run=run, which=lambda name: "/usr/bin/pnpm") is None

    def run_wrong(*_a, **_k):
        return subprocess.CompletedProcess(["pnpm", "--version"], 0, "9.0.0\n", "")

    error = check_pnpm_version(run=run_wrong, which=lambda name: "/usr/bin/pnpm")
    assert error is not None and "12.29.0" in error


def test_node_major_must_match_the_pin() -> None:
    def run_v26(*_a, **_k):
        return subprocess.CompletedProcess(["node", "--version"], 0, "v26.15.1\n", "")

    def run_v22(*_a, **_k):
        return subprocess.CompletedProcess(["node", "--version"], 0, "v22.24.0\n", "")

    assert check_node_major(run=run_v26, which=lambda _name: "/usr/local/bin/node") is None

    error = check_node_major(run=run_v22, which=lambda _name: "/usr/local/bin/node")
    assert error is not None and "node major 22 does not match 26" in error
    assert "v22.24.0" in error

    absent = check_node_major(run=run_v26, which=lambda _name: None)
    assert absent is not None and "node is not on PATH" in absent


def test_linux_x64_reports_every_missing_requirement() -> None:
    errors = evaluate_tier(
        "linux-x64",
        env={},
        which=lambda _name: None,
        run=lambda *_a, **_k: subprocess.CompletedProcess(["python"], 1, "", "missing"),
    )
    joined = " ".join(errors)
    for needle in (
        "pnpm",
        "node",
        "biome",
        "tsrs",
        "trivy",
        "deno",
        "superman",
        "archgate",
        "jsonschema",
    ):
        assert needle in joined
    assert "SUPERMAN_DENO_BIN" in joined
    assert "ARCHGATE_BIN" in joined
    assert "SUPERMAN_APP_KEY_PATH" not in joined


def test_linux_x64_passes_without_app_key_and_warns_value_free_if_legacy_key_present(
    capsys,
) -> None:
    def ok_run(cmd, **_k):
        if cmd[:2] == ["pnpm", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "12.29.0\n", "")
        if cmd[:2] == ["node", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "v26.15.1\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    errors = evaluate_tier(
        "linux-x64",
        env={"SUPERMAN_DENO_BIN": "/usr/local/bin/deno", "ARCHGATE_BIN": "/usr/local/bin/archgate"},
        which=lambda name: f"/usr/local/bin/{name}",
        run=ok_run,
    )
    assert errors == []
    out_clean = capsys.readouterr().out
    assert "SUPERMAN_DENO_BIN: present" in out_clean
    assert "ARCHGATE_BIN: present" in out_clean
    assert "SUPERMAN_APP_KEY_PATH" not in out_clean

    secret_val = "/do/not/print/private-key.pem"
    errors_with_legacy = evaluate_tier(
        "linux-x64",
        env={
            "SUPERMAN_DENO_BIN": "/usr/local/bin/deno",
            "ARCHGATE_BIN": "/usr/local/bin/archgate",
            "SUPERMAN_APP_KEY_PATH": secret_val,
        },
        which=lambda name: f"/usr/local/bin/{name}",
        run=ok_run,
    )
    assert errors_with_legacy == []
    out_legacy = capsys.readouterr().out
    assert "::warning::SUPERMAN_APP_KEY_PATH is present" in out_legacy
    assert secret_val not in out_legacy


def test_runner_env_keys_normalizes_export_and_whitespace_without_values(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "  export\t SUPERMAN_DENO_BIN  = /usr/local/bin/deno\n"
        "  SUPERMAN_APP_KEY_PATH = /secret/key.pem\n"
        "export_NOT_AN_EXPORT=1\n"
    )
    keys = _runner_env_keys(str(env_file))
    assert keys == {
        "SUPERMAN_DENO_BIN",
        "SUPERMAN_APP_KEY_PATH",
        "export_NOT_AN_EXPORT",
    }


def test_evaluate_tier_with_default_os_environ_prints_present(monkeypatch, capsys) -> None:
    monkeypatch.setenv("SUPERMAN_DENO_BIN", "/usr/local/bin/deno")
    monkeypatch.setenv("ARCHGATE_BIN", "/usr/local/bin/archgate")
    monkeypatch.delenv("SUPERMAN_APP_KEY_PATH", raising=False)

    def ok_run(cmd, **_k):
        if cmd[:2] == ["pnpm", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "12.29.0\n", "")
        if cmd[:2] == ["node", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "v26.15.1\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    errors = evaluate_tier(
        "linux-x64",
        env=None,
        which=lambda name: f"/usr/local/bin/{name}",
        run=ok_run,
        runner_keys=set(),
    )
    assert errors == []
    out = capsys.readouterr().out
    assert "SUPERMAN_DENO_BIN: present" in out
    assert "ARCHGATE_BIN: present" in out

    monkeypatch.delenv("ARCHGATE_BIN", raising=False)
    errors_missing = evaluate_tier(
        "linux-x64",
        env=None,
        which=lambda name: f"/usr/local/bin/{name}",
        run=ok_run,
        runner_keys=set(),
    )
    assert errors_missing == ["ARCHGATE_BIN is absent from the job environment and the runner .env"]


def test_main_ok_on_non_x64_tier(capsys) -> None:
    assert main(["--tier", "mac-arm64-primary"]) == 0
    assert "not required" in capsys.readouterr().out
