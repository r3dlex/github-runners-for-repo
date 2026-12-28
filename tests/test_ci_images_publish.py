"""Fail-closed publishing contract for the CI image profiles (ARCH-007).

Complements tests/test_ci_images.py with the hardened publish rules:

- a pushed derived image is always built FROM a digest-pinned base
  (@sha256:<64 hex>): a missing or malformed base metadata digest aborts
  the publish instead of falling back to a mutable version tag, and a
  derived-only publish without an explicit digest-pinned BASE_IMAGE fails
  before anything is built or pushed (local PUSH=0 builds may still use
  local or version tags);
- semantic version tags are immutable: every selected vX.Y.Z tag is
  preflighted with `docker buildx imagetools inspect` before the first
  push, and an existing tag aborts the run with a request to bump VERSION;
- version.sh trims only terminating newlines, so malformed VERSION
  whitespace fails instead of being silently stripped;
- the ci-images workflow keeps packages:write confined to the push-only
  publishing job, while validation runs read-only on pull_request and
  workflow_dispatch as separate single-platform builds.

All docker interaction goes through a fake binary: no registry, no daemon.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap


ROOT = Path(__file__).resolve().parents[1]
IMAGE_ROOT = ROOT / "scripts" / "ci-images"
PROFILES_ROOT = IMAGE_ROOT / "profiles"
VERSION_SCRIPT = IMAGE_ROOT / "version.sh"
BUILD_SCRIPT = IMAGE_ROOT / "build.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "ci-images.yml"
PROFILES = sorted(path.name for path in PROFILES_ROOT.iterdir() if path.is_dir())
BASE_PROFILE = next(
    profile
    for profile in PROFILES
    if "FROM ubuntu:24.04@" in (PROFILES_ROOT / profile / "Dockerfile").read_text()
)
DERIVED_PROFILES = [profile for profile in PROFILES if profile != BASE_PROFILE]
REGISTRY = "example.test"
NAMESPACE = "test"
DIGEST = "sha256:" + "a" * 64
VALID_METADATA = '{"containerimage.digest":"' + DIGEST + '"}'


def run_command(
    *args: str, cwd: Path = ROOT, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=False)


def version_of(profile: str) -> str:
    return (PROFILES_ROOT / profile / "VERSION").read_text().strip()


def image_for(profile: str) -> str:
    return f"{REGISTRY}/{NAMESPACE}/ci-{profile}"


def tag_for(profile: str) -> str:
    return f"{image_for(profile)}:v{version_of(profile)}"


def selected_order() -> list[str]:
    """The profile order build.sh publishes in (the base image first)."""
    match = re.search(r"^PROFILES=\(([^)]*)\)", BUILD_SCRIPT.read_text(), re.MULTILINE)
    assert match, "build.sh must declare its profile order"
    order = []
    for token in match.group(1).split():
        token = token.strip('"')
        order.append(BASE_PROFILE if token == "${BASE_PROFILE}" else token)
    assert set(order) == set(PROFILES)
    return order


def fake_docker(directory: Path) -> tuple[Path, Path]:
    """A docker stand-in that logs every call and decides nothing itself.

    - FAKE_DOCKER_EXISTING: space-separated refs whose `imagetools inspect`
      succeeds with a nonempty response (the tag exists in the registry).
    - FAKE_DOCKER_INSPECT_OUTPUT and FAKE_DOCKER_INSPECT_STATUS: override
      every inspect response, including empty output or an unusual status.
    - Otherwise inspect exits 1 with containerd's "<ref>: not found" form.
    - FAKE_DOCKER_METADATA: JSON written to a build's --metadata-file;
      unset means no metadata file is written at all.
    """
    executable = directory / "docker"
    log = directory / "docker.log"
    executable.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            printf '%s\\n' "$*" >> "${DOCKER_LOG:?}"
            if [[ "${1:-}" == "info" ]]; then
              printf '%s\\n' "${FAKE_DOCKER_ARCH:-x86_64}"
              exit 0
            fi
            if [[ "${1:-}" == "buildx" && "${2:-}" == "imagetools" && "${3:-}" == "inspect" ]]; then
              if [[ -n "${FAKE_DOCKER_INSPECT_OUTPUT+x}" || -n "${FAKE_DOCKER_INSPECT_STATUS+x}" ]]; then
                printf '%s' "${FAKE_DOCKER_INSPECT_OUTPUT-}" >&2
                exit "${FAKE_DOCKER_INSPECT_STATUS:-1}"
              fi
              for ref in ${FAKE_DOCKER_EXISTING:-}; do
                if [[ "${4:-}" == "${ref}" ]]; then
                  echo "Name: ${4:-}"
                  echo "Digest: sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                  exit 0
                fi
              done
              printf 'error: %s: not found' "${4:-}" >&2
              exit 1
            fi
            if [[ "${1:-}" == "buildx" && "${2:-}" == "build" ]]; then
              previous=""
              for arg in "$@"; do
                if [[ "${previous}" == "--metadata-file" ]]; then
                  if [[ -n "${FAKE_DOCKER_METADATA:-}" ]]; then
                    printf '%s\\n' "${FAKE_DOCKER_METADATA}" > "${arg}"
                  fi
                  break
                fi
                previous="${arg}"
              done
            fi
            """
        )
    )
    executable.chmod(0o755)
    return executable, log


def run_fake_build(
    executable: Path,
    log: Path,
    push: str,
    profile: str = "all",
    platforms: str | None = "linux/amd64",
    base_image: str | None = None,
    source_url: str | None = "https://github.com/r3dlex/github-runners-for-repo",
    metadata: str | None = None,
    existing: str = "",
    inspect_output: str | None = None,
    inspect_status: int | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "DOCKER_BIN": str(executable),
            "DOCKER_LOG": str(log),
            "GITHUB_SHA": "1234567890abcdef",
            "REGISTRY": REGISTRY,
            "NAMESPACE": NAMESPACE,
            "PUSH": push,
            "FAKE_DOCKER_EXISTING": existing,
        }
    )
    for key in (
        "PLATFORMS",
        "BASE_IMAGE",
        "SOURCE_URL",
        "GITHUB_REPOSITORY",
        "GITHUB_SERVER_URL",
        "FAKE_DOCKER_METADATA",
        "FAKE_DOCKER_ARCH",
        "FAKE_DOCKER_INSPECT_OUTPUT",
        "FAKE_DOCKER_INSPECT_STATUS",
    ):
        env.pop(key, None)
    if platforms is not None:
        env["PLATFORMS"] = platforms
    if base_image is not None:
        env["BASE_IMAGE"] = base_image
    if source_url is not None:
        env["SOURCE_URL"] = source_url
    if metadata is not None:
        env["FAKE_DOCKER_METADATA"] = metadata
    if inspect_output is not None:
        env["FAKE_DOCKER_INSPECT_OUTPUT"] = inspect_output
    if inspect_status is not None:
        env["FAKE_DOCKER_INSPECT_STATUS"] = str(inspect_status)
    return run_command("bash", str(BUILD_SCRIPT), profile, env=env)


def log_lines(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def builds_of(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("buildx build ")]


def inspects_of(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("buildx imagetools inspect ")]


def creates_of(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("buildx imagetools create ")]


def test_push_aborts_when_base_digest_is_missing_or_malformed() -> None:
    bad_metadata = [
        None,  # no metadata file at all
        '{"containerimage.digest":""}',  # empty digest
        '{"containerimage.digest":"sha256:abc123"}',  # truncated digest
        '{"containerimage.digest":"sha256:' + "A" * 64 + '"}',  # uppercase hex
        "not json",  # unparseable metadata
    ]
    for metadata in bad_metadata:
        with tempfile.TemporaryDirectory() as temporary:
            executable, log = fake_docker(Path(temporary))
            result = run_fake_build(executable, log, "1", metadata=metadata)
            assert result.returncode != 0, metadata
            assert "digest" in result.stderr.lower(), metadata
            lines = log_lines(log)
            # Only the base image was built; no derived build may start from
            # a mutable tag and latest must never move.
            builds = builds_of(lines)
            assert len(builds) == 1, metadata
            assert f"profiles/{BASE_PROFILE}/Dockerfile" in builds[0]
            assert creates_of(lines) == [], metadata
            assert not any(":latest" in line for line in lines), metadata


def test_derived_only_push_without_base_image_fails_before_any_build() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", profile=DERIVED_PROFILES[0])
        assert result.returncode != 0
        assert "BASE_IMAGE" in result.stderr
        # The run fails before the first docker call: nothing was inspected,
        # built, or pushed.
        assert log_lines(log) == []


def test_derived_only_push_with_mutable_base_tag_fails() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(
            executable,
            log,
            "1",
            profile=DERIVED_PROFILES[0],
            base_image=tag_for(BASE_PROFILE),
        )
        assert result.returncode != 0
        assert "sha256" in result.stderr
        assert builds_of(log_lines(log)) == []


def test_derived_only_push_with_digest_pinned_base_succeeds() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        profile = DERIVED_PROFILES[0]
        pinned = f"{image_for(BASE_PROFILE)}@{DIGEST}"
        result = run_fake_build(executable, log, "1", profile=profile, base_image=pinned)
        assert result.returncode == 0, result.stderr
        lines = log_lines(log)
        builds = builds_of(lines)
        assert len(builds) == 1
        assert f"BASE_IMAGE={pinned}" in builds[0]
        assert "--push" in builds[0]
        creates = creates_of(lines)
        assert len(creates) == 1
        assert f"--tag {image_for(profile)}:latest {tag_for(profile)}" in creates[0]


def test_push_derives_every_derived_build_from_the_base_digest() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", metadata=VALID_METADATA)
        assert result.returncode == 0, result.stderr
        lines = log_lines(log)
        builds = builds_of(lines)
        order = selected_order()
        assert len(builds) == len(order)
        assert f"profiles/{BASE_PROFILE}/Dockerfile" in builds[0]
        assert "BASE_IMAGE=" not in builds[0]
        pinned = f"{image_for(BASE_PROFILE)}@{DIGEST}"
        for line in builds[1:]:
            assert f"BASE_IMAGE={pinned}" in line
            assert "--push" in line
        assert len(creates_of(lines)) == len(order)


def test_existing_version_tag_aborts_before_any_build_or_latest() -> None:
    # The collision sits on the LAST profile in publish order: every selected
    # tag is preflighted before the first push, so even a late collision
    # leaves no partially published set behind.
    order = selected_order()
    colliding = order[-1]
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(
            executable, log, "1", metadata=VALID_METADATA, existing=tag_for(colliding)
        )
        assert result.returncode != 0
        assert "bump" in result.stderr.lower()
        assert "VERSION" in result.stderr
        lines = log_lines(log)
        assert len(inspects_of(lines)) == len(order)
        assert builds_of(lines) == []
        assert creates_of(lines) == []
        assert not any(":latest" in line for line in lines)


def test_republish_of_the_same_version_is_refused() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        first = run_fake_build(executable, log, "1", metadata=VALID_METADATA)
        assert first.returncode == 0, first.stderr
        # The registry now holds every version tag the first run pushed.
        log.unlink()
        existing = " ".join(tag_for(profile) for profile in PROFILES)
        second = run_fake_build(executable, log, "1", metadata=VALID_METADATA, existing=existing)
        assert second.returncode != 0
        assert "bump" in second.stderr.lower()
        assert builds_of(log_lines(log)) == []
        assert creates_of(log_lines(log)) == []


def test_inspect_auth_and_transport_errors_abort_before_any_build() -> None:
    cases = {
        "auth": "error: unauthorized: authentication required; manifest unknown",
        "authorization": (
            "error: pull access denied, repository does not exist or may require "
            "authorization: authorization failed"
        ),
        "network": "error: dial tcp: lookup registry.example.test: no such host",
        "timeout": (
            "error: context deadline exceeded (Client.Timeout exceeded while awaiting headers)"
        ),
        "tls": (
            "error: tls: failed to verify certificate: "
            "x509: certificate signed by unknown authority"
        ),
        "rate_limit": "error: too many requests: rate limit exceeded",
    }
    for name, output in cases.items():
        with tempfile.TemporaryDirectory() as temporary:
            executable, log = fake_docker(Path(temporary))
            result = run_fake_build(executable, log, "1", inspect_output=output, inspect_status=1)
            assert result.returncode != 0, name
            assert output in result.stderr, name
            lines = log_lines(log)
            assert len(inspects_of(lines)) == 1, name
            assert builds_of(lines) == [], name
            assert creates_of(lines) == [], name
            assert not any("--push" in line for line in lines), name


def test_inspect_malformed_or_ambiguous_output_aborts_before_any_build() -> None:
    cases = [
        ("empty error", "", 1, "<no inspect output>"),
        ("bare not found", "not found", 1, "not found"),
        (
            "unrecognized",
            "error: registry returned an unfamiliar failure",
            1,
            "unfamiliar failure",
        ),
        (
            "wrong status",
            "error: manifest unknown: manifest unknown",
            2,
            "manifest unknown",
        ),
        ("empty success", "", 0, "<no inspect output>"),
    ]
    for name, output, status, diagnostic in cases:
        with tempfile.TemporaryDirectory() as temporary:
            executable, log = fake_docker(Path(temporary))
            result = run_fake_build(
                executable, log, "1", inspect_output=output, inspect_status=status
            )
            assert result.returncode != 0, name
            assert diagnostic in result.stderr, name
            if output:
                assert output in result.stderr, name
            lines = log_lines(log)
            assert len(inspects_of(lines)) == 1, name
            assert builds_of(lines) == [], name
            assert creates_of(lines) == [], name
            assert not any("--push" in line for line in lines), name


def test_recognized_absence_responses_allow_the_preflight_to_continue() -> None:
    profile = DERIVED_PROFILES[0]
    ref = tag_for(profile)
    pinned = f"{image_for(BASE_PROFILE)}@{DIGEST}"
    responses = [
        "error: manifest unknown: manifest unknown",
        """{"errors":[{"code":"MANIFEST_UNKNOWN","message":"manifest unknown"}]}""",
        f"error: no such manifest: {ref}",
        f"error: {ref}: not found",
    ]
    for output in responses:
        with tempfile.TemporaryDirectory() as temporary:
            executable, log = fake_docker(Path(temporary))
            result = run_fake_build(
                executable,
                log,
                "1",
                profile=profile,
                base_image=pinned,
                inspect_output=output,
                inspect_status=1,
            )
            assert result.returncode == 0, (output, result.stderr)
            lines = log_lines(log)
            assert len(inspects_of(lines)) == 1, output
            assert len(builds_of(lines)) == 1, output
            assert len(creates_of(lines)) == 1, output


def test_existing_inspect_success_is_an_immutable_collision() -> None:
    profile = DERIVED_PROFILES[0]
    pinned = f"{image_for(BASE_PROFILE)}@{DIGEST}"
    output = f"Name: {tag_for(profile)}\nDigest: {DIGEST}"
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(
            executable,
            log,
            "1",
            profile=profile,
            base_image=pinned,
            inspect_output=output,
            inspect_status=0,
        )
        assert result.returncode != 0
        assert "bump" in result.stderr.lower()
        assert output in result.stderr
        lines = log_lines(log)
        assert len(inspects_of(lines)) == 1
        assert builds_of(lines) == []
        assert creates_of(lines) == []


def test_push_defaults_to_the_multi_arch_platform_set() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", platforms=None, metadata=VALID_METADATA)
        assert result.returncode == 0, result.stderr
        builds = builds_of(log_lines(log))
        assert len(builds) == len(PROFILES)
        assert all("--platform linux/amd64,linux/arm64" in line for line in builds)
        assert all("--push" in line for line in builds)


def test_local_derived_build_may_use_a_version_tag_base() -> None:
    # PUSH=0 keeps the pre-existing local behavior: a derived-only validation
    # may consume a published version tag (or ci-base:local) as its base.
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        profile = DERIVED_PROFILES[0]
        result = run_fake_build(executable, log, "0", profile=profile)
        assert result.returncode == 0, result.stderr
        lines = log_lines(log)
        builds = builds_of(lines)
        assert len(builds) == 1
        assert "--load" in builds[0]
        assert f"BASE_IMAGE={tag_for(BASE_PROFILE)}" in builds[0]
        assert inspects_of(lines) == []
        assert creates_of(lines) == []


def test_version_script_reads_the_real_version_files() -> None:
    for profile in PROFILES:
        result = run_command("bash", str(VERSION_SCRIPT), profile)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"v{version_of(profile)}"


def test_version_script_rejects_malformed_whitespace() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        copied_root = Path(temporary) / "ci-images"
        shutil.copytree(IMAGE_ROOT, copied_root)
        script = copied_root / "version.sh"
        profile = DERIVED_PROFILES[0]
        version_file = copied_root / "profiles" / profile / "VERSION"
        malformed = [
            "1.2.3 4\n",  # internal space
            "1 .2.3\n",  # space inside the version
            "1.2.3 \n",  # trailing space
            " 1.2.3\n",  # leading space
            "1.2.3\t\n",  # trailing tab
            "1.2.3\n4.5.6\n",  # two versions
            "1.2.3\n\n4.5.6\n",  # two versions with a blank line
        ]
        for content in malformed:
            version_file.write_text(content)
            result = run_command("bash", str(script), profile)
            assert result.returncode != 0, repr(content)
        for content in ("0.1.0\n", "0.1.0"):
            version_file.write_text(content)
            result = run_command("bash", str(script), profile)
            assert result.returncode == 0, repr(content)
            assert result.stdout.strip() == "v0.1.0"
        version_file.write_text("0.1.0\n")
        result = run_command("bash", str(script), profile, "patch")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "v0.1.1"


def _job_blocks(text: str) -> dict[str, str]:
    """Slice the jobs: section of a workflow into {job id: block text}."""
    jobs_text = text.split("jobs:", 1)[1]
    keys = list(re.finditer(r"^  ([A-Za-z_][A-Za-z0-9_-]*):$", jobs_text, re.MULTILINE))
    blocks = {}
    for index, key in enumerate(keys):
        start = key.end()
        end = keys[index + 1].start() if index + 1 < len(keys) else len(jobs_text)
        blocks[key.group(1)] = jobs_text[start:end]
    return blocks


def test_workflow_separates_validation_from_publishing_permissions() -> None:
    text = WORKFLOW.read_text()
    top_level = text.split("jobs:", 1)[0]
    top_permissions = re.search(r"^permissions:\n((?:  .+\n)+)", top_level, re.MULTILINE)
    assert top_permissions, "the workflow must declare explicit top-level permissions"
    assert "contents: read" in top_permissions.group(1)
    assert "packages: write" not in top_permissions.group(1)

    jobs = _job_blocks(text)
    assert set(jobs) == {"validate", "publish"}

    validate = jobs["validate"]
    assert re.search(r"^    if: .*pull_request.*workflow_dispatch", validate, re.MULTILINE)
    assert "contents: read" in validate
    assert "packages: write" not in validate
    assert "persist-credentials: false" in validate
    assert "docker/login-action" not in validate
    assert re.search(r"^    runs-on: ubuntu-24\.04$", validate, re.MULTILINE)
    assert re.search(r"^    timeout-minutes: \d+$", validate, re.MULTILINE)
    # Both platforms are validated as separate single-platform builds:
    # multi-platform --load is unsupported, so each matrix leg loads exactly
    # one platform (QEMU emulates linux/arm64 on the hosted x64 runner).
    assert re.search(r"^          - linux/amd64$", validate, re.MULTILINE)
    assert re.search(r"^          - linux/arm64$", validate, re.MULTILINE)
    assert "PLATFORMS: ${{ matrix.platform }}" in validate
    assert 'PUSH: "0"' in validate
    assert "setup-qemu-action" in validate
    assert "if: ${{ matrix.platform == 'linux/arm64' }}" in validate

    publish = jobs["publish"]
    assert re.search(r"^    if: .*push", publish, re.MULTILINE)
    job_permissions = re.search(r"^    permissions:\n((?:      .+\n)+)", publish, re.MULTILINE)
    assert job_permissions, "publishing must grant packages:write at job level"
    assert "contents: read" in job_permissions.group(1)
    assert "packages: write" in job_permissions.group(1)
    assert "persist-credentials: false" in publish
    assert "docker/login-action" in publish
    assert re.search(r"^    runs-on: ubuntu-24\.04$", publish, re.MULTILINE)
    assert re.search(r"^    timeout-minutes: \d+$", publish, re.MULTILINE)
    # Publishing keeps the multi-arch manifest.
    assert "linux/amd64,linux/arm64" in publish
    assert 'PUSH: "1"' in publish

    assert "self-hosted" not in text


def test_workflow_uses_buildx_drivers_that_match_their_outputs() -> None:
    jobs = _job_blocks(WORKFLOW.read_text())
    validate = jobs["validate"]
    publish = jobs["publish"]

    # A container-driver builder cannot resolve the daemon-local ci-base:local
    # tag loaded by the base build; validation must use the docker driver.
    assert re.search(
        r"Set up Docker Buildx\n        uses: docker/setup-buildx-action@v3\n"
        r"        with:\n(?:          .+\n)*          driver: docker\n",
        validate,
    )
    # Publishing still needs the container driver for its multi-arch manifest.
    assert re.search(
        r"Set up Docker Buildx\n        uses: docker/setup-buildx-action@v3\n"
        r"        with:\n(?:          .+\n)*          driver: docker-container\n",
        publish,
    )


def test_base_job_publishes_as_an_independent_root_profile() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", profile="base-job")
        assert result.returncode == 0, result.stderr
        lines = log_lines(log)
        builds = builds_of(lines)
        assert len(builds) == 1
        assert "job-profiles/base/Dockerfile" in builds[0]
        assert "--push" in builds[0]
        assert "BASE_IMAGE=" not in builds[0]
        assert "ci-base-job:local" not in builds[0]
        assert "ci-base-job:sha-" not in builds[0]
        assert (
            "org.opencontainers.image.source="
            "https://github.com/r3dlex/github-runners-for-repo" in builds[0]
        )
        inspects = inspects_of(lines)
        assert len(inspects) == 1
        assert "ci-base-job:v0.1.0" in inspects[0]
        assert not any("ci-base:v0.1.0" in line for line in inspects)
        creates = creates_of(lines)
        assert len(creates) == 1
        assert "ci-base-job:latest" in creates[0]
        assert "ci-base-job:v0.1.0" in creates[0]


def test_combined_all_builds_runner_and_job_families() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(
            executable, log, "1", profile="combined-all", metadata=VALID_METADATA
        )
        assert result.returncode == 0, result.stderr
        lines = log_lines(log)
        builds = builds_of(lines)
        assert len(builds) == 5
        job_builds = [line for line in builds if "job-profiles/base/Dockerfile" in line]
        assert len(job_builds) == 1
        assert "BASE_IMAGE=" not in job_builds[0]
        assert "ci-base-job:sha-" not in job_builds[0]
        runner_builds = [line for line in builds if "job-profiles/" not in line]
        assert len(runner_builds) == 4
        assert all(":sha-1234567" in line for line in runner_builds)
        derived = [line for line in builds if "BASE_IMAGE=" in line]
        assert len(derived) == 3
        assert all("ci-base@sha256:" in line for line in derived)
        assert len(creates_of(lines)) == 5


def test_base_job_local_build_uses_its_own_local_tag() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "0", profile="base-job")
        assert result.returncode == 0, result.stderr
        lines = log_lines(log)
        builds = builds_of(lines)
        assert len(builds) == 1
        assert "--load" in builds[0]
        assert "ci-base-job:local" in builds[0]
        assert "BASE_IMAGE=" not in builds[0]
        assert inspects_of(lines) == []
        assert creates_of(lines) == []


def test_unknown_job_profile_is_refused_before_docker() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "0", profile="job-python")
        assert result.returncode != 0
        assert "unknown profile" in result.stderr
        assert builds_of(log_lines(log)) == []


def test_empty_profile_selector_is_refused_before_docker() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", profile="")
        assert result.returncode != 0
        assert "must not be empty" in result.stderr
        assert log_lines(log) == []


def test_base_job_publish_requires_a_source_repository() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", profile="base-job", source_url=None)
        assert result.returncode != 0
        assert "SOURCE_URL" in result.stderr
        assert log_lines(log) == []


def test_combined_publish_validates_source_before_any_registry_work() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(
            executable,
            log,
            "1",
            profile="combined-all",
            source_url=None,
            metadata=VALID_METADATA,
        )
        assert result.returncode != 0
        assert "SOURCE_URL" in result.stderr
        assert log_lines(log) == []


def test_base_job_existing_tag_uses_the_independent_version_script() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        existing = f"{REGISTRY}/{NAMESPACE}/ci-base-job:v0.1.0"
        result = run_fake_build(executable, log, "1", profile="base-job", existing=existing)
        assert result.returncode != 0
        assert "bash scripts/ci-images/version.sh base-job patch --write" in result.stderr
        assert "profiles/base-job/VERSION" not in result.stderr
        assert builds_of(log_lines(log)) == []
