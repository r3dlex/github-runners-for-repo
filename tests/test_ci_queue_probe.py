"""Tests for the hybrid-lane queue probe.

The probe watches the run's self-hosted primary legs through the run's
own jobs API and answers, per leg, one question: did the fleet serve it?
The canonical hosted leg gates its work on `overflow_<key> != 'false'`,
so the probe's output polarity is the safety pin: only an observed
`success` on the watched step may produce `false`, everything else
converges on `true` — a missing or garbage output can only ever cost a
hosted rerun, never a vacuous green check.

The probe is stdlib-only, like tools/check_runner_tiers.py, and must never
fail: it catches fetch errors and always exits 0.
"""

from __future__ import annotations

import argparse
import itertools

import pytest

import tools.ci_queue_probe as probe


def _job(name: str, status: str, steps: list[dict] | None = None) -> dict:
    job: dict = {"name": name, "status": status}
    if steps is not None:
        job["steps"] = steps
    return job


def _step(name: str, conclusion: str | None, status: str = "completed") -> dict:
    step: dict = {"name": name, "status": status}
    if conclusion is not None:
        step["conclusion"] = conclusion
    return step


def _args(**overrides) -> argparse.Namespace:
    argv = ["--step", "Test", "--leg", "311=Test (self-hosted) (3.11)"]
    for key, value in overrides.items():
        argv.append(f"--{key.replace('_', '-')}")
        argv.append(str(value))
    return probe._parse_args(argv)


def _env() -> dict[str, str]:
    return {
        "GITHUB_REPOSITORY": "r3dlex/x",
        "GITHUB_RUN_ID": "1",
        "GITHUB_TOKEN": "t",
    }


# ---- argument parsing ----


def test_parse_leg_accepts_a_key_and_a_display_name() -> None:
    leg = probe._parse_leg("311=Test (self-hosted) (3.11)")
    assert leg == probe.Leg(key="311", name="Test (self-hosted) (3.11)")


@pytest.mark.parametrize("raw", ["311", "=name", "key=", "bad key=x"])
def test_parse_leg_rejects_malformed_or_insecure_keys(raw: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        probe._parse_leg(raw)


def test_parse_leg_keeps_an_equals_sign_in_the_display_name() -> None:
    # Only the KEY is constrained — it becomes an output name — the
    # display name is matched verbatim against the jobs API.
    leg = probe._parse_leg("311=weird=name")
    assert leg == probe.Leg(key="311", name="weird=name")


# ---- the watched step ----


def test_a_successful_watched_step_proves_the_leg() -> None:
    job = _job("Lint (self-hosted)", "completed", [_step("Ruff check", "success")])
    assert probe._watched_step_conclusion(job, "Ruff check") == "success"


def test_a_failed_watched_step_is_not_served() -> None:
    job = _job("Lint (self-hosted)", "completed", [_step("Ruff check", "failure")])
    assert probe._watched_step_conclusion(job, "Ruff check") == "failed"


def test_a_skipped_watched_step_on_a_completed_leg_is_not_served() -> None:
    job = _job("Lint (self-hosted)", "completed", [_step("Ruff check", None, "skipped")])
    assert probe._watched_step_conclusion(job, "Ruff check") == "failed"


def test_a_completed_leg_without_the_watched_step_is_not_served() -> None:
    # An earlier step died on the fleet, so the work never started there.
    job = _job("Lint (self-hosted)", "completed", [_step("Install uv", "failure")])
    assert probe._watched_step_conclusion(job, "Ruff check") == "failed"


def test_a_running_leg_is_undecided_until_the_step_concludes() -> None:
    job = _job("Lint (self-hosted)", "in_progress", [_step("Ruff check", None, "in_progress")])
    assert probe._watched_step_conclusion(job, "Ruff check") is None


# ---- per-leg decisions ----


def test_a_queued_leg_is_taken_over_once_the_grace_ends() -> None:
    args = _args(grace=60, watch=600)
    assert probe._decide_leg(_job("X", "queued"), args.step, 60, 660, 0) is None
    assert probe._decide_leg(_job("X", "queued"), args.step, 60, 660, 60) == probe._TAKEOVER


def test_a_leg_the_fleet_served_defers_to_the_fleet() -> None:
    job = _job("X", "completed", [_step("Test", "success")])
    assert probe._decide_leg(job, "Test", 60, 660, 10) == probe._SERVED


def test_a_leg_the_fleet_failed_is_taken_over_immediately() -> None:
    job = _job("X", "completed", [_step("Test", "failure")])
    assert probe._decide_leg(job, "Test", 60, 660, 10) == probe._TAKEOVER


def test_a_leg_that_never_appears_gets_the_watcher_budget() -> None:
    assert probe._decide_leg(None, "Test", 60, 660, 10) is None
    assert probe._decide_leg(None, "Test", 60, 660, 660) == probe._TAKEOVER


# ---- run_probe ----


def test_run_probe_defers_to_a_served_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = [_job("Test (self-hosted) (3.11)", "completed", [_step("Test", "success")])]
    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [probe.Leg(key="311", name="Test (self-hosted) (3.11)")],
        fetch=lambda repo, run_id, token: jobs,
        clock=itertools.count(0, 1).__next__,
        sleep=lambda seconds: None,
        env=_env(),
    )
    assert decisions == {"311": "false"}


def test_run_probe_takes_over_a_leg_still_queued_after_the_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = [_job("Test (self-hosted) (3.11)", "queued")]
    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [probe.Leg(key="311", name="Test (self-hosted) (3.11)")],
        fetch=lambda repo, run_id, token: jobs,
        clock=itertools.count(0, 100).__next__,
        sleep=lambda seconds: None,
        env=_env(),
    )
    assert decisions == {"311": "true"}


def test_run_probe_takes_over_a_failed_fleet_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = [_job("Test (self-hosted) (3.11)", "completed", [_step("Test", "failure")])]
    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [probe.Leg(key="311", name="Test (self-hosted) (3.11)")],
        fetch=lambda repo, run_id, token: jobs,
        clock=itertools.count(0, 1).__next__,
        sleep=lambda seconds: None,
        env=_env(),
    )
    assert decisions == {"311": "true"}


def test_run_probe_fails_open_when_the_identity_is_missing() -> None:
    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [probe.Leg(key="311", name="Test (self-hosted) (3.11)")],
        clock=itertools.count(0, 1).__next__,
        sleep=lambda seconds: None,
        env={},
    )
    assert decisions == {"311": "true"}


def test_run_probe_survives_a_fetch_that_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(repo: str, run_id: str, token: str) -> list[dict]:
        raise RuntimeError("api down")

    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [probe.Leg(key="311", name="Test (self-hosted) (3.11)")],
        fetch=broken,
        clock=itertools.count(0, 100).__next__,
        sleep=lambda seconds: None,
        env=_env(),
    )
    assert decisions == {"311": "true"}


def test_run_probe_decides_every_leg_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = [
        _job("Test (self-hosted) (3.11)", "completed", [_step("Test", "success")]),
        _job("Test (self-hosted) (3.12)", "queued"),
    ]
    legs = [
        probe.Leg(key="311", name="Test (self-hosted) (3.11)"),
        probe.Leg(key="312", name="Test (self-hosted) (3.12)"),
    ]
    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        legs,
        fetch=lambda repo, run_id, token: jobs,
        clock=itertools.count(0, 100).__next__,
        sleep=lambda seconds: None,
        env=_env(),
    )
    assert decisions == {"311": "false", "312": "true"}


# ---- output ----


def test_outputs_are_written_as_overflow_key_equality(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    probe._write_outputs({"311": "false", "312": "true"})
    assert out.read_text().splitlines() == ["overflow_311=false", "overflow_312=true"]


def test_outputs_land_on_stdout_without_github_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    probe._write_outputs({"311": "true"})
    assert capsys.readouterr().out.strip() == "overflow_311=true"
