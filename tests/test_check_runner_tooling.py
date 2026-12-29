"""Tests for the linux-x64 heartbeat tooling and env-presence check."""

from __future__ import annotations

import subprocess

from tools.check_runner_tooling import (
    check_env_present,
    check_pnpm_version,
    evaluate_tier,
    main,
)


def test_other_tiers_skip_the_x64_contract() -> None:
    assert evaluate_tier("linux-arm64-standard") == []
    assert evaluate_tier("mac-arm64-primary") == []


def test_env_presence_never_requires_reading_a_value_beyond_emptiness() -> None:
    assert check_env_present("SUPERMAN_DENO_BIN", {"SUPERMAN_DENO_BIN": "/secret/path"}) is None
    missing = check_env_present("SUPERMAN_DENO_BIN", {}, runner_keys=set())
    assert missing is not None and "SUPERMAN_DENO_BIN" in missing
    assert "/secret/path" not in missing
    empty = check_env_present(
        "SUPERMAN_APP_KEY_PATH", {"SUPERMAN_APP_KEY_PATH": ""}, runner_keys=set()
    )
    assert empty is not None and "SUPERMAN_APP_KEY_PATH" in empty
    assert (
        check_env_present("SUPERMAN_APP_KEY_PATH", {}, runner_keys={"SUPERMAN_APP_KEY_PATH"})
        is None
    )


def test_pnpm_version_must_match_the_pin() -> None:
    def run(*_a, **_k):
        return subprocess.CompletedProcess(["pnpm", "--version"], 0, "12.29.0\n", "")

    assert check_pnpm_version(run=run, which=lambda name: "/usr/bin/pnpm") is None

    def run_wrong(*_a, **_k):
        return subprocess.CompletedProcess(["pnpm", "--version"], 0, "9.0.0\n", "")

    error = check_pnpm_version(run=run_wrong, which=lambda name: "/usr/bin/pnpm")
    assert error is not None and "12.29.0" in error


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
        "biome",
        "tsrs",
        "trivy",
        "deno",
        "jsonschema",
    ):
        assert needle in joined
    assert "SUPERMAN_DENO_BIN" in joined
    assert "SUPERMAN_APP_KEY_PATH" in joined


def test_main_ok_on_non_x64_tier(capsys) -> None:
    assert main(["--tier", "mac-arm64-primary"]) == 0
    assert "not required" in capsys.readouterr().out
