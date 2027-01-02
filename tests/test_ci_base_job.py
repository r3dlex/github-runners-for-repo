"""Contract tests for the combined base CI standard (ARCH-008)."""

from __future__ import annotations

from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
IMAGE_ROOT = ROOT / "scripts" / "ci-images"
JOB_DOCKERFILE = IMAGE_ROOT / "job-profiles" / "base" / "Dockerfile"
RUNNER_DOCKERFILE = IMAGE_ROOT / "profiles" / "base" / "Dockerfile"
JOB_VERSION = IMAGE_ROOT / "job-profiles" / "base" / "VERSION"
VERSION_SCRIPT = IMAGE_ROOT / "version.sh"
SELECTOR = IMAGE_ROOT / "PUBLISH_PROFILE"
WORKFLOW = ROOT / ".github" / "workflows" / "ci-images.yml"
PILOT = ROOT / ".github" / "workflows" / "ci-base-job-smoke.yml"
GUIDE = ROOT / "docs" / "ci-standard.md"
ADR = ROOT / ".archgate" / "adrs" / "ARCH-008-combined-base-ci-standard.md"


def run_command(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=ROOT, text=True, capture_output=True, check=False)


def dockerfile_logical_lines(text: str) -> list[str]:
    logical: list[str] = []
    current = ""
    for raw in text.splitlines():
        if raw.lstrip(" \t").startswith("#"):
            continue
        if not raw.strip(" \t"):
            if current:
                logical.append(current.strip(" \t"))
                current = ""
            continue
        rstripped = raw.rstrip(" \t")
        trailing_backslashes = len(rstripped) - len(rstripped.rstrip("\\"))
        continues = (trailing_backslashes % 2) == 1
        segment = rstripped[:-1] if continues else rstripped
        if not current:
            segment = segment.lstrip(" \t")
        current += segment
        if not continues:
            logical.append(current.strip(" \t"))
            current = ""
    if current:
        logical.append(current.strip(" \t"))
    return logical


def dockerfile_env_assignments(text: str) -> list[tuple[str, str]]:
    assignments: list[tuple[str, str]] = []
    for line in dockerfile_logical_lines(text):
        match = re.match(r"^ENV[ \t]+(.+)$", line, re.IGNORECASE)
        if not match:
            continue
        rest = match.group(1).strip(" \t")
        first_word = rest.split(None, 1)[0]
        if "=" in first_word:
            for token in shlex.split(rest):
                key, sep, value = token.partition("=")
                assert sep == "=" and key, f"expected ENV KEY=VALUE form, got {line!r}"
                assignments.append((key, value))
        else:
            parts = re.split(r"[ \t]+", rest, maxsplit=1)
            assert len(parts) == 2 and parts[0], (
                f"expected ENV KEY=VALUE or ENV KEY VALUE form, got {line!r}"
            )
            key, raw_value = parts
            tokens = shlex.split(raw_value)
            value = tokens[0] if len(tokens) == 1 else raw_value
            assignments.append((key, value))
    return assignments


def final_run_clauses(text: str) -> list[str]:
    final_run = next(
        line
        for line in reversed(dockerfile_logical_lines(text))
        if re.match(r"^RUN[ \t]+", line, re.IGNORECASE)
    )
    assert ";" not in final_run
    assert "||" not in final_run
    body = re.sub(r"^RUN[ \t]+", "", final_run, count=1, flags=re.IGNORECASE)
    return [clause.strip() for clause in body.split("&&")]


def toolchain_block(text: str, end_marker: str) -> list[str]:
    block = text.split("ARG TARGETARCH\n", 1)[1].split(end_marker, 1)[0]
    return [
        line
        for line in block.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and not line.startswith("ARG RUNNER_")
    ]


def test_job_image_contract_and_exact_toolchain_parity() -> None:
    job = JOB_DOCKERFILE.read_text()
    runner = RUNNER_DOCKERFILE.read_text()
    assert "ARG TARGETARCH" in job
    assert toolchain_block(job, "USER root\n") == toolchain_block(runner, "# Dedicated non-root")
    assert re.search(r"^FROM ubuntu:24.04@sha256:[0-9a-f]{64}$", job, re.MULTILINE)
    assert re.search(r"^USER root$", job, re.MULTILINE)
    assert not re.search(r"^(ENTRYPOINT|CMD)", job, re.MULTILINE)
    assert 'test "$(id -u)" -eq 0' in job
    assert 'test -x "$ARCHGATE_BIN"' in job
    assert "command -v tail" in job
    for forbidden in (
        "ARG RUNNER_",
        "CI_IMAGE_PROFILE",
        "RUNNER_ALLOW_RUNASROOT",
        "SUPERMAN_APP_KEY_PATH",
        "config.sh",
        "entrypoint.sh",
        "actions/runner",
    ):
        assert forbidden not in job


def test_job_image_exports_archgate_bin_runtime_env_contract() -> None:
    job = JOB_DOCKERFILE.read_text()
    runner = RUNNER_DOCKERFILE.read_text()
    lines = job.splitlines()

    assert "ENV ARCHGATE_BIN=/usr/local/bin/archgate" in lines

    job_envs = dockerfile_env_assignments(job)
    runner_envs = dockerfile_env_assignments(runner)
    assert [value for key, value in job_envs if key == "ARCHGATE_BIN"] == [
        "/usr/local/bin/archgate"
    ]
    assert dict(job_envs)["ARCHGATE_BIN"] == dict(runner_envs)["ARCHGATE_BIN"]
    assert "SUPERMAN_APP_KEY_PATH" not in dict(job_envs)

    install_line = next(
        index
        for index, line in enumerate(lines)
        if "install -o root -g root -m 0755 /tmp/archgate /usr/local/bin/archgate" in line
    )
    user_line = lines.index("USER root")
    env_line = lines.index("ENV ARCHGATE_BIN=/usr/local/bin/archgate")
    final_run_line = max(index for index, line in enumerate(lines) if line.startswith("RUN "))
    assert install_line < user_line < env_line < final_run_line

    final_run = next(
        line
        for line in reversed(dockerfile_logical_lines(job))
        if re.match(r"^RUN[ \t]+", line, re.IGNORECASE)
    )
    assert ";" not in final_run
    assert "||" not in final_run
    clauses = final_run_clauses(job)
    assert 'test "$(id -u)" -eq 0' in clauses
    assert 'test -x "$ARCHGATE_BIN"' in clauses
    assert "command -v tail" in clauses
    assert "command -v archgate" in clauses


def test_dockerfile_helpers_handle_env_edge_cases_and_reject_or_in_final_run() -> None:
    sample = "\n".join(
        [
            "FROM ubuntu:24.04",
            '  env\tALPHA=one\tBETA="two words" \\   ',
            "    # comment inside continuation",
            "\tGAMMA=/usr/local/\\",
            "bin/archgate",
            r"ENV ESCAPED_EVEN=trailing\\ ",
            "RUN echo not-part-of-env",
            "ENV ESCAPED_ODD=keep\\\\\\\t",
            "  NEXT_KEY=after-escaped-backslash",
            'Env\tLEGACY_QUOTED\t"/opt/archgate bin"',
            "ENV LEGACY_UNQUOTED plain value",
            "ENV BLANK_TERMINATED=ok \\",
            "",
            "RUN test -x /usr/local/bin/archgate && command -v tail",
        ]
    )
    assert dockerfile_env_assignments(sample) == [
        ("ALPHA", "one"),
        ("BETA", "two words"),
        ("GAMMA", "/usr/local/bin/archgate"),
        ("ESCAPED_EVEN", "trailing\\"),
        ("ESCAPED_ODD", "keep\\"),
        ("NEXT_KEY", "after-escaped-backslash"),
        ("LEGACY_QUOTED", "/opt/archgate bin"),
        ("LEGACY_UNQUOTED", "plain value"),
        ("BLANK_TERMINATED", "ok"),
    ]
    assert final_run_clauses(sample) == [
        "test -x /usr/local/bin/archgate",
        "command -v tail",
    ]

    with pytest.raises(AssertionError):
        dockerfile_env_assignments("ENV MISSING_VALUE\n")
    with pytest.raises(AssertionError):
        dockerfile_env_assignments("ENV GOOD=1 BADTOKEN\n")
    with pytest.raises(AssertionError):
        final_run_clauses('RUN test "$(id -u)" -eq 0 || true && test -x "$ARCHGATE_BIN"\n')
    with pytest.raises(AssertionError):
        final_run_clauses('RUN test "$(id -u)" -eq 0; test -x "$ARCHGATE_BIN"\n')


def test_job_version_script_uses_the_independent_job_tree() -> None:
    assert JOB_VERSION.read_text() == "0.1.1\n"
    result = run_command("bash", str(VERSION_SCRIPT), "base-job")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v0.1.1"

    with tempfile.TemporaryDirectory() as temporary:
        copied = Path(temporary) / "ci-images"
        shutil.copytree(IMAGE_ROOT, copied)
        script = copied / "version.sh"
        result = run_command("bash", str(script), "base-job", "patch", "--write")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "v0.1.2"
        assert (copied / "job-profiles" / "base" / "VERSION").read_text() == "0.1.2\n"
        assert (copied / "profiles" / "base" / "VERSION").read_text() == "0.1.0\n"


def test_release_selector_and_workflow_keep_runner_profiles_unselected() -> None:
    assert SELECTOR.read_text() == "base-job\n"
    text = WORKFLOW.read_text()
    assert "default: 'combined-all'" in text
    assert "|| 'combined-all'" in text
    assert "- base-job" in text
    assert 'if ! selector="$(cat scripts/ci-images/PUBLISH_PROFILE)"' in text
    assert 'if [[ -z "${selector}" ]]' in text
    assert 'bash scripts/ci-images/build.sh "${selector}"' in text
    assert "SOURCE_URL: ${{ github.server_url }}/${{ github.repository }}" in text
    assert 'run: bash scripts/ci-images/build.sh "$(cat' not in text
    publish = text.split("  publish:", 1)[1]
    assert "build.sh all" not in publish
    assert "build.sh combined-all" not in publish


def test_manual_hosted_pilot_contract() -> None:
    text = PILOT.read_text()
    assert "workflow_dispatch:" in text
    assert not re.search(r"^\s*(push|pull_request):", text, re.MULTILINE)
    assert ":latest" not in text
    assert "self-hosted" not in text
    assert "matrix:" not in text
    assert "python3 -c" not in text
    assert "gh api" not in text
    assert "docker buildx imagetools" not in text

    tag = f"ci-base-job:v{JOB_VERSION.read_text().strip()}"
    owner_expression = "${{ github.repository_owner }}"
    for required in (
        "default: 'ubuntu-24.04'",
        "runs-on: ${{ inputs.platform }}",
        "ubuntu-24.04",
        "ubuntu-24.04-arm",
        "packages: read",
        "persist-credentials: false",
        "actions/checkout@v4",
        "actions/setup-node@v4",
        "actions/setup-python@v5",
        "GITHUB_ENV",
        "GITHUB_PATH",
        "GITHUB_WORKSPACE",
        "command -v tail",
        'test "${ARCHGATE_BIN:-}" = /usr/local/bin/archgate && test -x "$ARCHGATE_BIN"',
        "timeout-minutes: 15",
        "needs: preflight",
        "Verify the registry contract",
        "python3 tools/check_ci_base_job_registry.py --image",
        'test "$(node --version)" = "v26.15.1"',
        "shell: sh",
        'py_version="$(python3 --version 2>&1)"',
        '"Python 3.12."*) ;;',
    ):
        assert required in text

    assert "<<<" not in text

    assert f"image: ghcr.io/{owner_expression}/{tag}" in text
    assert f"--image ghcr.io/{owner_expression}/{tag}" in text
    assert text.index("Verify the image contract") < text.index(
        'test "${ARCHGATE_BIN:-}" = /usr/local/bin/archgate && test -x "$ARCHGATE_BIN"'
    )
    assert text.index(
        'test "${ARCHGATE_BIN:-}" = /usr/local/bin/archgate && test -x "$ARCHGATE_BIN"'
    ) < text.index("actions/setup-node@v4")
    assert text.index("Verify the image contract") < text.index("actions/setup-node@v4")
    assert text.index("Verify the image contract") < text.index("actions/setup-python@v5")
    assert text.index("\n  preflight:") < text.index("\n  smoke:")
    assert text.index("Verify the registry contract") < text.index("\n  smoke:")


def test_combined_standard_documents_consumers_and_limits() -> None:
    guide = GUIDE.read_text()
    tag = f"ci-base-job:v{JOB_VERSION.read_text().strip()}"
    for required in (
        "without requiring Superman initialization",
        "ci-base-job",
        tag,
        "ubuntu-24.04-arm",
        "matching sets, not ordered fallback lists",
        "macOS remains native",
        "Cloud Run",
        "private by default",
    ):
        assert required in guide
    adr = ADR.read_text()
    for required in (
        "Status\nProposed",
        "Do not re-base runner images in v1",
        "PUBLISH_PROFILE",
        "No live runner",
        "tail -f /dev/null",
    ):
        assert required in adr
