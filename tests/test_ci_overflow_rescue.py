"""Tests for the hosted rescue that stands in when the fleet probe cannot start."""

from __future__ import annotations

import argparse

import tools.ci_overflow_rescue as rescue

PROBE = "lint (overflow-probe)"
LEG = rescue.Leg(key="lint", name="Lint (self-hosted)")


def _job(name: str, status: str) -> dict:
    return {"name": name, "status": status}


def test_fleet_probe_started_only_for_in_progress_or_completed() -> None:
    assert rescue.fleet_probe_started(None) is False
    assert rescue.fleet_probe_started(_job(PROBE, "queued")) is False
    assert rescue.fleet_probe_started(_job(PROBE, "in_progress")) is True
    assert rescue.fleet_probe_started(_job(PROBE, "completed")) is True


def test_wait_returns_true_as_soon_as_the_fleet_probe_starts() -> None:
    calls = {"n": 0}

    def fetch(repo, run_id, token):
        calls["n"] += 1
        status = "queued" if calls["n"] == 1 else "in_progress"
        return [_job(PROBE, status)]

    started = rescue.wait_for_fleet_probe(
        PROBE,
        grace=60,
        poll=0,
        fetch=fetch,
        clock=lambda: 0,
        sleep=lambda _s: None,
        env={"GITHUB_REPOSITORY": "r/r", "GITHUB_RUN_ID": "1", "GITHUB_TOKEN": "t"},
    )
    assert started is True
    assert calls["n"] == 2


def test_wait_returns_false_when_the_fleet_probe_stays_queued() -> None:
    ticks = iter([0, 0, 61])

    started = rescue.wait_for_fleet_probe(
        PROBE,
        grace=60,
        poll=0,
        fetch=lambda *_a: [_job(PROBE, "queued")],
        clock=lambda: next(ticks),
        sleep=lambda _s: None,
        env={"GITHUB_REPOSITORY": "r/r", "GITHUB_RUN_ID": "1", "GITHUB_TOKEN": "t"},
    )
    assert started is False


def test_wait_fails_closed_when_run_identity_is_missing() -> None:
    started = rescue.wait_for_fleet_probe(
        PROBE,
        grace=60,
        poll=1,
        fetch=lambda *_a: [_job(PROBE, "in_progress")],
        env={},
    )
    assert started is False


def test_rescue_stands_down_when_the_fleet_probe_started() -> None:
    args = argparse.Namespace(
        probe_job=PROBE, step="Ruff format check", grace=60, poll=0, leg=[LEG]
    )
    called = {"probe": False}

    def probe_runner(*_a, **_k):
        called["probe"] = True
        return {"lint": "true"}

    decisions = rescue.run_rescue(
        args,
        [LEG],
        fetch=lambda *_a: [_job(PROBE, "in_progress")],
        clock=lambda: 0,
        sleep=lambda _s: None,
        env={"GITHUB_REPOSITORY": "r/r", "GITHUB_RUN_ID": "1", "GITHUB_TOKEN": "t"},
        probe_runner=probe_runner,
    )
    assert decisions is None
    assert called["probe"] is False


def test_rescue_decides_overflow_when_the_fleet_probe_never_starts() -> None:
    args = argparse.Namespace(probe_job=PROBE, step="Ruff format check", grace=0, poll=0, leg=[LEG])

    def probe_runner(*_a, **_k):
        return {"lint": "true"}

    decisions = rescue.run_rescue(
        args,
        [LEG],
        fetch=lambda *_a: [_job(PROBE, "queued")],
        clock=lambda: 0,
        sleep=lambda _s: None,
        env={"GITHUB_REPOSITORY": "r/r", "GITHUB_RUN_ID": "1", "GITHUB_TOKEN": "t"},
        probe_runner=probe_runner,
    )
    assert decisions == {"lint": "true"}
