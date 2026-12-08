"""Unit tests for tools/select_runner.py - self-hosted first, GitHub-hosted on surge.

The runner payloads mirror what `GET /orgs/r3dlex/actions/runners`
returned for this fleet on 2026-12-08.
"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from tools.select_runner import (
    Decision,
    Runner,
    _next_link,
    decide,
    fetch_runners,
    main,
    runs_on_value,
    split_labels,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION = REPO_ROOT / ".github" / "actions" / "select-runner" / "action.yml"
REUSABLE = REPO_ROOT / ".github" / "workflows" / "select-runner.yml"
GATED_WORKFLOWS = [
    "archgate",
    "build",
    "coverage",
    "deptry-pip-audit",
    "lint",
    "pr-issue-link",
    "secrets-scan",
    "test",
    "ty",
]

LINUX_ARM = ["self-hosted", "Linux", "ARM64", "r3dlex-org", "ubuntu-latest", "arm64-standard"]
MAC = ["self-hosted", "ARM64", "r3dlex-org", "macOS", "mac-arm64", "arm64-primary"]


def _api_runner(name: str, labels: list[str], *, status="online", busy=False) -> dict:
    return {
        "name": name,
        "status": status,
        "busy": busy,
        "labels": [{"name": label} for label in labels],
    }


def _runners(*payloads: dict) -> list[Runner]:
    return [Runner.from_api(payload) for payload in payloads]


def _decide(runners, *, labels=("self-hosted", "ubuntu-latest"), min_idle=1, **kw) -> Decision:
    defaults = dict(fallback=["ubuntu-latest"], mode="auto", on_error="self-hosted")
    defaults.update(kw)
    return decide(labels=list(labels), min_idle=min_idle, runners=runners, **defaults)


class TestRunner:
    def test_labels_match_case_insensitively(self):
        runner = Runner.from_api(_api_runner("r3dlex-linux-arm64-1", LINUX_ARM))
        assert runner.carries(["self-hosted", "linux", "arm64"])

    def test_every_label_is_required(self):
        runner = Runner.from_api(_api_runner("r3dlex-runner-1", MAC))
        assert not runner.carries(["self-hosted", "ubuntu-latest"])

    def test_offline_and_busy_are_read(self):
        runner = Runner.from_api(_api_runner("x", LINUX_ARM, status="offline", busy=True))
        assert runner.online is False and runner.busy is True

    def test_missing_labels_are_tolerated(self):
        assert Runner.from_api({"name": "x"}).labels == frozenset()


class TestLabels:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("self-hosted, ubuntu-latest", ["self-hosted", "ubuntu-latest"]),
            ('["self-hosted","macOS"]', ["self-hosted", "macOS"]),
            ('"ubuntu-latest"', ["ubuntu-latest"]),
            ("", []),
            (None, []),
        ],
    )
    def test_split(self, raw, expected):
        assert split_labels(raw) == expected

    def test_single_label_is_a_plain_string(self):
        assert runs_on_value(["ubuntu-latest"]) == "ubuntu-latest"
        assert runs_on_value(["self-hosted", "macOS"]) == ["self-hosted", "macOS"]


class TestDecide:
    def test_idle_runner_keeps_the_job_on_the_fleet(self):
        runners = _runners(
            _api_runner("a", LINUX_ARM, busy=True), _api_runner("b", LINUX_ARM, busy=False)
        )
        decision = _decide(runners)
        assert decision.pool == "self-hosted"
        assert decision.runs_on == ["self-hosted", "ubuntu-latest"]
        assert (decision.idle, decision.online) == (1, 2)

    def test_surge_overflows_to_hosted(self):
        runners = _runners(
            _api_runner("a", LINUX_ARM, busy=True), _api_runner("b", LINUX_ARM, busy=True)
        )
        decision = _decide(runners)
        assert decision.pool == "hosted"
        assert decision.runs_on == "ubuntu-latest"
        assert "surge" in decision.reason

    def test_min_idle_reserves_room_for_a_fan_out(self):
        runners = _runners(_api_runner("a", LINUX_ARM), _api_runner("b", LINUX_ARM, busy=True))
        assert _decide(runners, min_idle=2).pool == "hosted"
        assert _decide(runners, min_idle=1).pool == "self-hosted"

    def test_outage_overflows_to_hosted(self):
        runners = _runners(_api_runner("a", LINUX_ARM, status="offline"))
        decision = _decide(runners)
        assert decision.pool == "hosted"
        assert "no online" in decision.reason

    def test_busy_runners_of_another_pool_do_not_count(self):
        runners = _runners(_api_runner("mac", MAC), _api_runner("arm", LINUX_ARM, busy=True))
        assert _decide(runners).pool == "hosted"
        assert _decide(runners, labels=["self-hosted", "macOS"]).pool == "self-hosted"

    def test_offline_idle_runner_is_not_capacity(self):
        runners = _runners(
            _api_runner("a", LINUX_ARM, status="offline"), _api_runner("b", LINUX_ARM, busy=True)
        )
        assert _decide(runners).pool == "hosted"

    @pytest.mark.parametrize("pool", ["self-hosted", "hosted"])
    def test_unreadable_inventory_uses_on_error(self, pool):
        decision = _decide(None, on_error=pool, error="HTTP 403")
        assert decision.pool == pool
        assert "HTTP 403" in decision.reason
        assert decision.idle == -1

    def test_mode_forces_a_pool(self):
        busy = _runners(_api_runner("a", LINUX_ARM, busy=True))
        assert _decide(busy, mode="self-hosted").pool == "self-hosted"
        idle = _runners(_api_runner("a", LINUX_ARM))
        assert _decide(idle, mode="hosted").pool == "hosted"

    def test_outputs_are_json(self):
        decision = _decide(_runners(_api_runner("a", LINUX_ARM)))
        outputs = decision.outputs()
        assert json.loads(outputs["runs-on"]) == ["self-hosted", "ubuntu-latest"]
        assert outputs["pool"] == "self-hosted"


class TestFetch:
    def test_follows_pagination(self):
        pages = {
            "https://api.github.com/orgs/r3dlex/actions/runners?per_page=100": (
                {"runners": [_api_runner("a", LINUX_ARM)]},
                "https://api.github.com/page2",
            ),
            "https://api.github.com/page2": ({"runners": [_api_runner("b", MAC)]}, None),
        }
        seen_tokens = []

        def get(url, token):
            seen_tokens.append(token)
            return pages[url]

        runners = fetch_runners("r3dlex", "tok", get)
        assert [runner.name for runner in runners] == ["a", "b"]
        assert seen_tokens == ["tok", "tok"]

    def test_next_link_parsing(self):
        header = '<https://x/a?page=2>; rel="next", <https://x/a?page=5>; rel="last"'
        assert _next_link(header) == "https://x/a?page=2"
        assert _next_link('<https://x/a?page=5>; rel="last"') is None
        assert _next_link(None) is None


class TestMain:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        for key in list(__import__("os").environ):
            if key.startswith("SELECTOR_"):
                monkeypatch.delenv(key)
        monkeypatch.setenv("GITHUB_REPOSITORY", "r3dlex/some-repo")
        self.output = tmp_path / "out"
        self.summary = tmp_path / "summary"
        monkeypatch.setenv("GITHUB_OUTPUT", str(self.output))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(self.summary))

    def _outputs(self) -> dict[str, str]:
        lines = self.output.read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)

    def test_surge_end_to_end(self, monkeypatch):
        monkeypatch.setenv("SELECTOR_TOKEN", "tok")
        seen = []

        def get(url, token):
            seen.append(url)
            return {"runners": [_api_runner("a", LINUX_ARM, busy=True)]}, None

        assert main([], get=get) == 0
        assert "/orgs/r3dlex/" in seen[0]
        outputs = self._outputs()
        assert outputs["pool"] == "hosted"
        assert json.loads(outputs["runs-on"]) == "ubuntu-latest"
        assert "Runner selection: `hosted`" in self.summary.read_text()

    def test_no_token_keeps_the_previous_behaviour(self, capsys):
        def get(url, token):  # pragma: no cover - must not be called
            raise AssertionError("no token, no API call")

        assert main([], get=get) == 0
        assert self._outputs()["pool"] == "self-hosted"
        assert "::warning" in capsys.readouterr().out

    def test_http_error_uses_on_error(self, monkeypatch):
        monkeypatch.setenv("SELECTOR_TOKEN", "tok")

        def get(url, token):
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b""))  # ty: ignore

        assert main(["--on-error", "hosted"], get=get) == 0
        outputs = self._outputs()
        assert outputs["pool"] == "hosted"
        assert "HTTP 403" in outputs["reason"]

    def test_network_error_uses_on_error(self, monkeypatch):
        monkeypatch.setenv("SELECTOR_TOKEN", "tok")

        def get(url, token):
            raise urllib.error.URLError("down")

        assert main([], get=get) == 0
        assert "URLError" in self._outputs()["reason"]

    def test_no_org_uses_on_error(self, monkeypatch):
        monkeypatch.setenv("SELECTOR_TOKEN", "tok")
        monkeypatch.setenv("GITHUB_REPOSITORY", "")
        assert main([], get=lambda url, token: ({}, None)) == 0
        assert "no org" in self._outputs()["reason"]

    def test_forced_mode_skips_the_api(self, monkeypatch):
        monkeypatch.setenv("SELECTOR_TOKEN", "tok")
        monkeypatch.setenv("SELECTOR_MODE", "HOSTED")
        monkeypatch.setenv("SELECTOR_FALLBACK", "ubuntu-24.04-arm")

        def get(url, token):  # pragma: no cover - must not be called
            raise AssertionError

        assert main([], get=get) == 0
        assert json.loads(self._outputs()["runs-on"]) == "ubuntu-24.04-arm"

    def test_prints_without_github_output(self, monkeypatch, capsys):
        monkeypatch.delenv("GITHUB_OUTPUT")
        monkeypatch.delenv("GITHUB_STEP_SUMMARY")
        assert main(["--mode", "self-hosted", "--labels", "self-hosted,macOS"]) == 0
        assert 'runs-on=["self-hosted", "macOS"]' in capsys.readouterr().out

    def test_empty_labels_are_an_error(self):
        assert main(["--labels", " , "]) == 2

    @pytest.mark.parametrize(
        "argv", [["--mode", "sometimes"], ["--on-error", "maybe"], ["--min-idle", "0"]]
    )
    def test_bad_arguments_are_rejected(self, argv):
        with pytest.raises(SystemExit):
            main(argv)


class TestWiring:
    def test_action_runs_the_tool(self):
        text = ACTION.read_text()
        assert 'python3 "$GITHUB_ACTION_PATH/../../../tools/select_runner.py"' in text
        assert (ACTION.parent / "../../../tools/select_runner.py").resolve().is_file()
        assert "using: composite" in text

    def test_reusable_selector_runs_on_github_hosted(self):
        """The selector must never wait in the queue it is trying to avoid."""
        text = REUSABLE.read_text()
        assert "workflow_call:" in text
        select_job = text.split("\n  select:\n", 1)[1]
        assert "\n    runs-on: ubuntu-latest\n" in select_job

    @pytest.mark.parametrize("workflow", GATED_WORKFLOWS)
    def test_preferred_leg_is_routed_by_the_selector(self, workflow):
        """A surge must not leave the preferred leg queued behind a busy fleet."""
        text = (REPO_ROOT / ".github" / "workflows" / f"{workflow}.yml").read_text()
        runner_job = text.split("\n  runner:\n", 1)[1].split("\n  _", 1)[0]
        assert "\n    runs-on: ubuntu-latest\n" in runner_job
        assert "uses: ./.github/actions/select-runner" in runner_job
        assert "secrets.RUNNER_SELECTOR_TOKEN" in runner_job
        assert (
            "    needs: runner\n    runs-on: ${{ fromJSON(needs.runner.outputs.runs-on) }}\n"
            in text
        )
        assert "runs-on: [self-hosted, ubuntu-latest]" not in text
