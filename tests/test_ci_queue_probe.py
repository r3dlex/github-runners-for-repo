"""Tests for the hybrid-lane queue probe.

The probe watches the run's self-hosted primary legs through the run's
own jobs API and answers, per leg, one question: did the fleet serve it?
Overflow work gates on `overflow_<key> != 'false'`,
so the probe's output polarity is the safety pin: only an observed
`success` on the watched step may produce `false`, everything else
converges on `true` — a missing or garbage output can only ever cost a
hosted rerun, never a vacuous green check.

The probe is stdlib-only, like tools/check_runner_tiers.py, and must never
fail: it catches fetch errors and always exits 0.
"""

from __future__ import annotations

import argparse
import io
import itertools
import json
import urllib.error
from email.message import Message

import pytest

import tools.ci_queue_probe as probe

LEG = probe.Leg(key="311", name="Test (self-hosted) (3.11)")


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


def _args(*legs: probe.Leg, **overrides) -> argparse.Namespace:
    argv = ["--step", "Test"]
    for leg in legs or (LEG,):
        argv += ["--leg", f"{leg.key}={leg.name}"]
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


def _run(fetch, legs=None, step: int = 1, **overrides) -> dict[str, str]:
    """run_probe on a clock that advances `step` seconds per read, never sleeping."""
    return probe.run_probe(
        _args(*(legs or (LEG,)), grace=60, watch=600, **overrides),
        list(legs or (LEG,)),
        fetch=fetch,
        clock=itertools.count(0, step).__next__,
        sleep=lambda seconds: None,
        env=_env(),
    )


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


def test_a_repeated_leg_key_is_rejected(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Decisions are keyed by KEY; a repeat would fold two legs into one.
    with pytest.raises(SystemExit):
        probe._parse_args(
            ["--step", "Test", "--leg", "311=A (self-hosted)", "--leg", "311=B (self-hosted)"]
        )
    assert "repeated: 311" in capsys.readouterr().err


def test_default_grace_is_fifteen_minutes_and_configurable(monkeypatch) -> None:
    monkeypatch.delenv("CI_OVERFLOW_GRACE_SECONDS", raising=False)
    args = probe._parse_args(["--step", "Test", "--leg", "311=Test (self-hosted) (3.11)"])
    assert args.grace == 900
    monkeypatch.setenv("CI_OVERFLOW_GRACE_SECONDS", "720")
    args = probe._parse_args(["--step", "Test", "--leg", "311=Test (self-hosted) (3.11)"])
    assert args.grace == 720
    args = probe._parse_args(
        ["--step", "Test", "--leg", "311=Test (self-hosted) (3.11)", "--grace", "60"]
    )
    assert args.grace == 60


@pytest.mark.parametrize(
    ("flag", "value", "expected"),
    [
        ("--poll", "0", "--poll"),
        ("--poll", "-1", "--poll"),
        ("--poll", "nan", "--poll"),
        ("--poll", "inf", "--poll"),
        ("--grace", "-1", "--grace"),
        ("--watch", "-1", "--watch"),
    ],
)
def test_invalid_numeric_cli_args_are_rejected(
    flag: str, value: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        probe._parse_args(["--step", "Test", "--leg", "311=A (self-hosted)", flag, value])
    assert expected in capsys.readouterr().err


# ---- the watched step ----


def test_a_successful_watched_step_proves_the_leg() -> None:
    job = _job("Lint (self-hosted)", "completed", [_step("Ruff check", "success")])
    assert probe._watched_step_conclusion(job, "Ruff check") == "success"


def test_a_failed_watched_step_is_not_served() -> None:
    job = _job("Lint (self-hosted)", "completed", [_step("Ruff check", "failure")])
    assert probe._watched_step_conclusion(job, "Ruff check") == "failed"


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "skipped"])
def test_an_aborted_watched_step_is_not_served(conclusion: str) -> None:
    job = _job("Lint (self-hosted)", "completed", [_step("Ruff check", conclusion)])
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


@pytest.mark.parametrize("status", ["queued", "waiting", "requested", "pending", "unknown"])
def test_an_unstarted_leg_is_taken_over_once_the_grace_ends(status: str) -> None:
    args = _args(grace=60, watch=600)
    assert probe._decide_leg(_job("X", status), args.step, 60, 660, 59) is None
    assert probe._decide_leg(_job("X", status), args.step, 60, 660, 60) == probe._TAKEOVER


def test_a_leg_with_null_status_is_taken_over_at_the_grace() -> None:
    job = {"name": "X", "status": None}
    assert probe._decide_leg(job, "Test", 60, 660, 59) is None
    assert probe._decide_leg(job, "Test", 60, 660, 60) == probe._TAKEOVER


def test_a_leg_the_fleet_served_defers_to_the_fleet() -> None:
    job = _job("X", "completed", [_step("Test", "success")])
    assert probe._decide_leg(job, "Test", 60, 660, 10) == probe._SERVED


def test_a_leg_the_fleet_failed_is_taken_over_immediately() -> None:
    job = _job("X", "completed", [_step("Test", "failure")])
    assert probe._decide_leg(job, "Test", 60, 660, 10) == probe._TAKEOVER


def test_a_leg_that_never_appeared_is_taken_over_at_the_grace_not_the_budget() -> None:
    # Nothing showed the fleet serving it in time — the same answer as a
    # leg still queued. Waiting out the whole watcher budget would hold the
    # required check for half an hour on a run the API never listed.
    assert probe._decide_leg(None, "Test", 60, 660, 59) is None
    assert probe._decide_leg(None, "Test", 60, 660, 60) == probe._TAKEOVER


def test_a_leg_the_fleet_started_after_the_grace_is_watched_not_overtaken() -> None:
    queued = _job("X", "queued")
    running = _job("X", "in_progress", [_step("Test", None, "in_progress")])
    assert probe._decide_leg(queued, "Test", 60, 660, 59) is None
    assert probe._decide_leg(running, "Test", 60, 660, 120) is None


def test_a_started_leg_that_outlives_the_watch_budget_is_taken_over() -> None:
    running = _job("X", "in_progress", [_step("Test", None, "in_progress")])
    assert probe._decide_leg(running, "Test", 60, 660, 659) is None
    assert probe._decide_leg(running, "Test", 60, 660, 660) == probe._TAKEOVER


# ---- run_probe ----


def test_run_probe_defers_to_a_served_leg() -> None:
    jobs = [_job(LEG.name, "completed", [_step("Test", "success")])]
    assert _run(lambda repo, run_id, token: jobs) == {"311": "false"}


def test_run_probe_takes_over_a_leg_still_queued_after_the_grace() -> None:
    jobs = [_job(LEG.name, "queued")]
    assert _run(lambda repo, run_id, token: jobs, step=100) == {"311": "true"}


def test_run_probe_takes_over_a_failed_fleet_leg() -> None:
    jobs = [_job(LEG.name, "completed", [_step("Test", "failure")])]
    assert _run(lambda repo, run_id, token: jobs) == {"311": "true"}


def test_run_probe_takes_over_a_leg_the_api_never_lists_at_the_grace() -> None:
    assert _run(lambda repo, run_id, token: []) == {"311": "true"}


def test_run_probe_fails_closed_when_the_identity_is_missing() -> None:
    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [LEG],
        clock=itertools.count(0, 1).__next__,
        sleep=lambda seconds: None,
        env={},
    )
    assert decisions == {"311": "true"}


def test_run_probe_survives_a_fetch_that_raises() -> None:
    def broken(repo: str, run_id: str, token: str) -> list[dict]:
        raise probe.JobsApiUnreachable("api down")

    assert _run(broken, step=100) == {"311": "true"}


def test_run_probe_takes_over_a_queued_leg_when_the_api_dies_after_the_grace() -> None:
    # Queued at t=0; the API is dead from t=100 on. The last snapshot says
    # queued and the grace is over, so the leg is taken over on that basis.
    answers = iter([[_job(LEG.name, "queued")], probe.JobsApiUnreachable("down")])

    def fetch(repo: str, run_id: str, token: str) -> list[dict]:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert _run(fetch, step=100) == {"311": "true"}


def test_run_probe_keeps_watching_a_started_leg_through_an_api_outage() -> None:
    # Started at t=0, the API dies from t=100 on. A blip must not take a
    # healthy fleet run over at the grace deadline: the leg keeps its whole
    # watch budget (grace + watch = 660) exactly as if the API were up.
    running = _job(LEG.name, "in_progress", [_step("Test", None, "in_progress")])
    now = [0]
    polled_at: list[int] = []

    def fetch(repo: str, run_id: str, token: str) -> list[dict]:
        polled_at.append(now[0])
        now[0] += 100
        if len(polled_at) == 1:
            return [running]
        raise probe.JobsApiUnreachable("down")

    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [LEG],
        fetch=fetch,
        clock=lambda: now[0],
        sleep=lambda seconds: None,
        env=_env(),
    )

    assert decisions == {"311": "true"}
    # The API is dead from the second poll on, and that poll already falls
    # after the 60s grace — the probe keeps polling to the end of the watch
    # budget (grace + watch = 660) before it takes the leg over.
    assert polled_at[1:] == [100, 200, 300, 400, 500, 600]


def test_run_probe_decides_every_leg_independently() -> None:
    legs = [
        probe.Leg(key="311", name="Test (self-hosted) (3.11)"),
        probe.Leg(key="312", name="Test (self-hosted) (3.12)"),
    ]
    jobs = [
        _job("Test (self-hosted) (3.11)", "completed", [_step("Test", "success")]),
        _job("Test (self-hosted) (3.12)", "queued"),
    ]
    assert _run(lambda repo, run_id, token: jobs, legs=legs, step=100) == {
        "311": "false",
        "312": "true",
    }


def test_run_probe_takes_over_immediately_when_fetch_straddles_grace() -> None:
    now = [0]
    sleeps: list[float] = []

    def slow_outage(repo: str, run_id: str, token: str) -> list[dict]:
        now[0] = 75
        raise probe.JobsApiUnreachable("outage straddling grace")

    decisions = probe.run_probe(
        _args(grace=60, watch=600),
        [LEG],
        fetch=slow_outage,
        clock=lambda: now[0],
        sleep=sleeps.append,
        env=_env(),
    )

    assert decisions == {"311": "true"}
    assert sleeps == []


def test_run_probe_exhausts_the_watch_budget_for_a_leg_that_never_concludes() -> None:
    running = _job(LEG.name, "in_progress", [_step("Test", None, "in_progress")])
    assert _run(lambda repo, run_id, token: [running]) == {"311": "true"}


# ---- the jobs API client ----


class _Response(io.BytesIO):
    """A file-like body that also serves as the urlopen context manager."""

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _page(jobs: list[dict], total: int | None = None) -> bytes:
    return json.dumps(
        {"total_count": total if total is not None else len(jobs), "jobs": jobs}
    ).encode()


def test_fetch_run_jobs_paginates_until_total_count(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []
    pages = iter(
        [
            _page([_job("a", "queued"), _job("b", "queued")], total=3),
            _page([_job("c", "queued")], total=3),
        ]
    )

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        assert timeout, "every request must carry a socket timeout"
        urls.append(getattr(request, "full_url"))
        return _Response(next(pages))

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    jobs = probe._fetch_run_jobs("o/r", "7", "t")

    assert [job["name"] for job in jobs] == ["a", "b", "c"]
    assert [url.rsplit("&page=", 1)[1] for url in urls] == ["1", "2"]
    assert all("/repos/o/r/actions/runs/7/jobs?" in url for url in urls)


def test_fetch_run_jobs_stops_at_the_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        calls.append(1)
        return _Response(
            _page([_job(f"j{i}", "queued") for i in range(probe.PER_PAGE)], total=10_000)
        )

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    jobs = probe._fetch_run_jobs("o/r", "7", "t")

    assert len(calls) == probe.MAX_PAGES
    assert len(jobs) == probe.PER_PAGE * probe.MAX_PAGES


def test_fetch_run_jobs_stops_on_empty_page(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    pages = iter(
        [
            _page([_job("a", "queued")], total=50),
            _page([], total=50),
        ]
    )

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        calls.append(1)
        return _Response(next(pages))

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    jobs = probe._fetch_run_jobs("o/r", "7", "t")

    assert len(calls) == 2
    assert [job["name"] for job in jobs] == ["a"]


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b'"not-a-dict"',
        b'{"jobs": null, "total_count": 0}',
        b'{"jobs": "oops", "total_count": 1}',
        b'{"jobs": [123], "total_count": 1}',
        b'{"jobs": [{"name": "a", "status": "queued"}], "total_count": null}',
        b'{"jobs": [{"name": "a", "status": "queued"}], "total_count": true}',
        b'{"jobs": [{"name": "a", "status": "queued"}], "total_count": "nope"}',
        b"{not json",
    ],
)
def test_fetch_with_retries_treats_malformed_payloads_as_retryable(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    sleeps: list[float] = []
    answers = iter([body, _page([_job("ok", "queued")])])
    monkeypatch.setattr(
        probe.urllib.request,
        "urlopen",
        lambda request, timeout=None: _Response(next(answers)),
    )

    jobs = probe._fetch_run_jobs_with_retries("o/r", "7", "t", sleep=sleeps.append)

    assert [job["name"] for job in jobs] == ["ok"]
    assert sleeps == [probe.RETRY_BACKOFF_SECONDS]


def _answer(answers: itertools.chain) -> _Response:
    """Serve the next queued answer: a page, or a raised error."""
    item = next(answers)
    if isinstance(item, Exception):
        raise item
    return _Response(item)


def test_fetch_with_retries_rides_out_a_transient_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    answers = iter([urllib.error.URLError("blip"), _page([_job("a", "queued")])])
    monkeypatch.setattr(probe.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        probe.urllib.request, "urlopen", lambda request, timeout=None: _answer(answers)
    )

    jobs = probe._fetch_run_jobs_with_retries("o/r", "7", "t")

    assert [job["name"] for job in jobs] == ["a"]
    assert sleeps == [probe.RETRY_BACKOFF_SECONDS]


def test_fetch_with_retries_raises_after_exhausting_every_attempt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sleeps: list[float] = []
    attempts: list[int] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        attempts.append(1)
        raise urllib.error.HTTPError(request.full_url, 503, "unavailable", None, None)  # type: ignore[attr-defined]

    monkeypatch.setattr(probe.time, "sleep", sleeps.append)
    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(probe.JobsApiUnreachable):
        probe._fetch_run_jobs_with_retries("o/r", "7", "t")

    assert len(attempts) == probe.RETRIES_PER_POLL
    assert len(sleeps) == probe.RETRIES_PER_POLL - 1
    assert "::warning::jobs API unreachable" in capsys.readouterr().out


@pytest.mark.parametrize("code", [401, 403, 404])
def test_fetch_with_retries_does_not_retry_permanent_http_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    sleeps: list[float] = []
    attempts: list[int] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        attempts.append(1)
        raise urllib.error.HTTPError(request.full_url, code, "permanent", None, None)  # type: ignore[attr-defined]

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(probe.JobsApiUnreachable):
        probe._fetch_run_jobs_with_retries("o/r", "7", "t", sleep=sleeps.append)

    assert len(attempts) == 1
    assert sleeps == []
    assert f"permanent HTTP {code}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("retry_after", "expected_sleep"),
    [
        ("7", 7.0),
        ("120", probe.MAX_RETRY_AFTER_SECONDS),
        ("-5", 0.0),
        ("invalid", probe.RETRY_BACKOFF_SECONDS),
        ("nan", probe.RETRY_BACKOFF_SECONDS),
        ("inf", probe.RETRY_BACKOFF_SECONDS),
        (None, probe.RETRY_BACKOFF_SECONDS),
    ],
)
def test_fetch_with_retries_respects_capped_retry_after_on_429(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str | None,
    expected_sleep: float,
) -> None:
    sleeps: list[float] = []
    calls: list[int] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        calls.append(1)
        if len(calls) == 1:
            headers = Message()
            if retry_after is not None:
                headers["Retry-After"] = retry_after
            raise urllib.error.HTTPError(request.full_url, 429, "rate limited", headers, None)  # type: ignore[attr-defined]
        return _Response(_page([_job("ok", "queued")]))

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    jobs = probe._fetch_run_jobs_with_retries("o/r", "7", "t", sleep=sleeps.append)

    assert [job["name"] for job in jobs] == ["ok"]
    assert sleeps == [expected_sleep]


def test_fetch_with_retries_stops_before_sleeping_past_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    attempts: list[int] = []

    def fake_urlopen(request: object, timeout: float | None = None) -> _Response:
        attempts.append(1)
        headers = Message()
        headers["Retry-After"] = "20"
        raise urllib.error.HTTPError(request.full_url, 429, "rate limited", headers, None)  # type: ignore[attr-defined]

    monkeypatch.setattr(probe.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(probe.JobsApiUnreachable):
        probe._fetch_run_jobs_with_retries(
            "o/r",
            "7",
            "t",
            deadline=10.0,
            clock=lambda: 0.0,
            sleep=sleeps.append,
        )

    assert len(attempts) == 1
    assert sleeps == []


# ---- output and entry point ----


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


def test_write_outputs_warns_and_survives_oserror(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path))
    monkeypatch.setattr(probe, "run_probe", lambda args, legs: {"311": "true"})

    status = probe.main(["--step", "Test", "--leg", "311=A (self-hosted)"])

    assert status == 0
    out = capsys.readouterr().out
    assert "::warning::failed to write GITHUB_OUTPUT" in out
    assert "overflow_311=true" in out


def test_main_always_exits_zero_and_publishes_the_decisions(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(probe, "run_probe", lambda args, legs: {"311": "false", "312": "true"})

    status = probe.main(
        ["--step", "Test", "--leg", "311=A (self-hosted)", "--leg", "312=B (self-hosted)"]
    )

    assert status == 0
    assert out.read_text().splitlines() == ["overflow_311=false", "overflow_312=true"]
