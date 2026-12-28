"""Tests for the versioned CI image profiles and their publish contract."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import tomllib


ROOT = Path(__file__).resolve().parents[1]
IMAGE_ROOT = ROOT / "scripts" / "ci-images"
PROFILES_ROOT = IMAGE_ROOT / "profiles"
VERSION_SCRIPT = IMAGE_ROOT / "version.sh"
BUILD_SCRIPT = IMAGE_ROOT / "build.sh"
PROFILES = sorted(path.name for path in PROFILES_ROOT.iterdir() if path.is_dir())
BASE_PROFILE = next(
    profile
    for profile in PROFILES
    if "FROM ubuntu:24.04@" in (PROFILES_ROOT / profile / "Dockerfile").read_text()
)
DERIVED_PROFILES = [profile for profile in PROFILES if profile != BASE_PROFILE]
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def run_command(
    *args: str, cwd: Path = ROOT, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=False)


def version_of(profile: str) -> str:
    return (PROFILES_ROOT / profile / "VERSION").read_text().strip()


def bumped(version: str, bump: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def test_profiles_have_versions_and_pinned_non_root_dockerfiles() -> None:
    assert len(PROFILES) == 4
    assert set(DERIVED_PROFILES) == {"node-deno", "python", "rust-go"}
    for profile in PROFILES:
        dockerfile = (PROFILES_ROOT / profile / "Dockerfile").read_text()
        assert SEMVER.fullmatch(version_of(profile))
        assert "RUNNER_ALLOW_RUNASROOT=" not in dockerfile
        assert ":latest" not in dockerfile
        assert [
            line for line in dockerfile.splitlines() if line.startswith("ENV CI_IMAGE_PROFILE=")
        ] == [f"ENV CI_IMAGE_PROFILE={profile}"]
        if profile == BASE_PROFILE:
            assert "FROM ubuntu:24.04@" in dockerfile
            assert "uid 1001" in dockerfile
            assert re.search(r"^USER \S+", dockerfile, re.MULTILINE)
        else:
            assert re.search(r"^ARG BASE_IMAGE$", dockerfile, re.MULTILINE)
            assert "ARG BASE_IMAGE=" not in dockerfile
            assert "FROM ${BASE_IMAGE}" in dockerfile


def test_every_recorded_binary_digest_is_complete() -> None:
    dockerfile = (PROFILES_ROOT / BASE_PROFILE / "Dockerfile").read_text()
    pins = re.findall(
        r"^ARG ([A-Z0-9_]*SHA256[A-Z0-9_]*)=([^\s]+)$",
        dockerfile,
        re.MULTILINE,
    )
    assert pins
    for name, digest in pins:
        assert re.fullmatch(r"[0-9a-f]{64}", digest), name
    for required in (
        "RUNNER_SHA256_AMD64",
        "RUNNER_SHA256_ARM64",
        "GH_SHA256_AMD64",
        "GH_SHA256_ARM64",
        "ARCHGATE_SHA256_AMD64",
        "ARCHGATE_SHA256_ARM64",
        "TRIVY_SHA256_AMD64",
        "TRIVY_SHA256_ARM64",
    ):
        assert required in dict(pins)


def test_version_script_reads_versions_and_bumps_without_network() -> None:
    for profile in PROFILES:
        result = run_command("bash", str(VERSION_SCRIPT), profile)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"v{version_of(profile)}"

    with tempfile.TemporaryDirectory() as temporary:
        copied_root = Path(temporary) / "ci-images"
        shutil.copytree(IMAGE_ROOT, copied_root)
        script = copied_root / "version.sh"
        profile = DERIVED_PROFILES[0]
        current = version_of(profile)
        for bump in ("patch", "minor", "major"):
            result = run_command("bash", str(script), profile, bump)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == f"v{bumped(current, bump)}"

        result = run_command("bash", str(script), profile, "patch", "--write")
        assert result.returncode == 0, result.stderr
        assert (copied_root / "profiles" / profile / "VERSION").read_text().strip() == bumped(
            current, "patch"
        )
        assert version_of(profile) == current


def fake_docker(directory: Path) -> tuple[Path, Path]:
    executable = directory / "docker"
    log = directory / "docker.log"
    executable.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            printf '%s\\n' "$*" >> "${DOCKER_LOG:?}"
            if [[ "${1:-}" == "info" ]]; then
              printf '%s\n' "${FAKE_DOCKER_ARCH:-aarch64}"
              exit 0
            fi
            if [[ "${1:-}" == "buildx" && "${2:-}" == "imagetools" && "${3:-}" == "inspect" ]]; then
              printf '%s: not found\\n' "${4:-}" >&2
              exit 1
            fi
            if [[ -n "${FAIL_PROFILE:-}" && "$*" == *"profiles/${FAIL_PROFILE}/Dockerfile"* ]]; then
              exit 42
            fi
            if [[ "${1:-}" == "buildx" && "${2:-}" == "build" ]]; then
              previous=""
              for arg in "$@"; do
                if [[ "${previous}" == "--metadata-file" ]]; then
                  printf '%s\\n' '{"containerimage.digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' > "${arg}"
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
    fail_profile: str = "",
    platforms: str | None = "linux/amd64",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "DOCKER_BIN": str(executable),
            "DOCKER_LOG": str(log),
            "GITHUB_SHA": "1234567890abcdef",
            "REGISTRY": "example.test",
            "NAMESPACE": "test",
            "PUSH": push,
            "PLATFORMS": "linux/amd64",
            "FAIL_PROFILE": fail_profile,
        }
    )
    env.pop("BASE_IMAGE", None)
    if platforms is None:
        env.pop("PLATFORMS", None)
    else:
        env["PLATFORMS"] = platforms
    env["FAKE_DOCKER_ARCH"] = "aarch64"
    return run_command("bash", str(BUILD_SCRIPT), "all", env=env)


def test_publish_builds_versions_before_creating_latest() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1")
        assert result.returncode == 0, result.stderr
        lines = log.read_text().splitlines()
        builds = [line for line in lines if line.startswith("buildx build ")]
        latest = [line for line in lines if line.startswith("buildx imagetools create ")]
        assert len(builds) == 4
        assert len(latest) == 4
        assert lines.index(builds[-1]) < lines.index(latest[0])
        assert f"profiles/{BASE_PROFILE}/Dockerfile" in builds[0]
        for line in builds:
            assert ":latest" not in line
            assert ":sha-1234567" in line
        for line in builds[1:]:
            assert f"BASE_IMAGE=example.test/test/ci-{BASE_PROFILE}@sha256:" in line
        for profile in PROFILES:
            assert any(
                f"--tag example.test/test/ci-{profile}:latest example.test/test/ci-{profile}:v{version_of(profile)}"
                in line
                for line in latest
            )


def test_failed_derived_build_never_creates_latest() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "1", fail_profile="python")
        assert result.returncode != 0
        lines = log.read_text().splitlines()
        assert any("profiles/python/Dockerfile" in line for line in lines)
        assert not any(line.startswith("buildx imagetools create ") for line in lines)
        assert not any(":latest" in line for line in lines)


def test_local_build_uses_local_base_and_never_publishes() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "0")
        assert result.returncode == 0, result.stderr
        lines = log.read_text().splitlines()
        builds = [line for line in lines if line.startswith("buildx build ")]
        assert len(builds) == 4
        assert all("--load" in line for line in builds)
        assert not any(line.startswith("buildx imagetools create ") for line in lines)
        assert f"ci-{BASE_PROFILE}:local" in builds[0]
        for line in builds[1:]:
            assert f"BASE_IMAGE=ci-{BASE_PROFILE}:local" in line


def test_local_build_defaults_to_the_docker_daemon_architecture() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        executable, log = fake_docker(Path(temporary))
        result = run_fake_build(executable, log, "0", platforms=None)
        assert result.returncode == 0, result.stderr
        builds = [line for line in log.read_text().splitlines() if line.startswith("buildx build ")]
        assert len(builds) == 4
        assert all("--platform linux/arm64" in line for line in builds)


def test_base_pnpm_uses_verified_direct_release_archives() -> None:
    dockerfile = (PROFILES_ROOT / BASE_PROFILE / "Dockerfile").read_text()
    expected = {
        "AMD64": "a53b536f534d100d1b1d7e7409495910bd52b2014a73156ae1dd463db8b61eaf",
        "ARM64": "62da1af9a1f23233c9871b5501cfc5ba380d985f9e584018871314d7359780e2",
    }
    assert "ARG PNPM_VERSION=12.29.0" in dockerfile
    for arch, digest in expected.items():
        assert f"ARG PNPM_SHA256_{arch}={digest}" in dockerfile
    assert "npm install -g" not in dockerfile
    assert (
        "https://github.com/pnpm/pnpm/releases/download/v${PNPM_VERSION}/"
        "pnpm-linux-${pnpm_arch}.tar.gz"
    ) in dockerfile
    assert 'echo "${pnpm_sha}  /tmp/pnpm.tar.gz" | sha256sum -c -' in dockerfile
    assert "tar -xzf /tmp/pnpm.tar.gz -C /tmp pnpm" in dockerfile
    assert "install -o root -g root -m 0755 /tmp/pnpm /usr/local/bin/pnpm" in dockerfile
    assert 'test "$(pnpm --version)" = "${PNPM_VERSION}"' in dockerfile


def test_rust_go_uses_verified_combined_rust_archives() -> None:
    dockerfile = (PROFILES_ROOT / "rust-go" / "Dockerfile").read_text()
    expected = {
        "AMD64": "b6467a0e8a6c5dca35269785c994e4d80d89754d6c600162cc9146f90c87ee08",
        "ARM64": "5f02e00bca65f6eebafe2ac6b1bbdecb5f160f260a9c2231a51ed8d382f0ada0",
    }
    assert "ARG RUST_VERSION=1.83.0" in dockerfile
    for arch, digest in expected.items():
        assert f"ARG RUST_SHA256_{arch}={digest}" in dockerfile
    assert "rustup" not in dockerfile.lower()
    assert ".cargo/env" not in dockerfile
    assert "https://static.rust-lang.org/dist/${rust_root}.tar.xz" in dockerfile
    assert 'echo "${rust_sha}  /tmp/rust.tar.xz" | sha256sum -c -' in dockerfile
    assert "./install.sh --prefix=/usr/local --disable-ldconfig" in dockerfile
    assert '--components="rustc,rust-std-${rust_target},cargo"' in dockerfile
    assert "rustc --version" in dockerfile
    assert "cargo --version" in dockerfile
    assert "ARG GO_SHA256_AMD64=" in dockerfile
    assert "ARG GO_SHA256_ARM64=" in dockerfile
    assert "https://go.dev/dl/go${GO_VERSION}.linux-${go_arch}.tar.gz" in dockerfile


def test_node_deno_uses_generated_npm_lockfile() -> None:
    profile = PROFILES_ROOT / "node-deno"
    manifest = json.loads((profile / "package.json").read_text())
    lock = json.loads((profile / "package-lock.json").read_text())
    expected = {"typescript": "5.7.2", "tsx": "4.19.2", "esbuild": "0.24.0"}
    assert manifest["dependencies"] == expected
    assert lock["lockfileVersion"] == 3
    packages = lock["packages"]
    for name, version in expected.items():
        package = packages[f"node_modules/{name}"]
        assert package["version"] == version
        assert package["integrity"].startswith("sha512-")
    for name in ("@esbuild/linux-x64", "@esbuild/linux-arm64"):
        package = packages[f"node_modules/{name}"]
        assert package["version"] == "0.24.0"
        assert package["optional"] is True
        assert package["integrity"].startswith("sha512-")
    for package_path, package in packages.items():
        if package_path and package.get("resolved"):
            assert package.get("integrity"), package_path

    dockerfile = (profile / "Dockerfile").read_text()
    assert (
        "COPY profiles/node-deno/package.json profiles/node-deno/package-lock.json /opt/node-deno/"
    ) in dockerfile
    assert "RUN npm ci --prefix /opt/node-deno --ignore-scripts --no-audit --no-fund" in dockerfile
    assert "npm install -g" not in dockerfile
    assert "/opt/node-deno/node_modules/.bin" in dockerfile
    for command in ("tsc --version", "tsx --version", "esbuild --version"):
        assert command in dockerfile


def test_python_uses_generated_uv_lockfile() -> None:
    profile = PROFILES_ROOT / "python"
    manifest = tomllib.loads((profile / "pyproject.toml").read_text())
    lock = tomllib.loads((profile / "uv.lock").read_text())
    expected = {"pytest": "8.3.4", "ruff": "0.8.4", "mypy": "1.13.0"}
    assert manifest["project"]["requires-python"] == "==3.12.8"
    assert set(manifest["project"]["dependencies"]) == {
        f"{name}=={version}" for name, version in expected.items()
    }
    assert manifest["tool"]["uv"]["package"] is False
    assert lock["requires-python"] == "==3.12.8"
    packages = {package["name"]: package for package in lock["package"]}
    for name, version in expected.items():
        assert packages[name]["version"] == version
    for name, package in packages.items():
        if "virtual" in package.get("source", {}):
            continue
        artifacts = list(package.get("wheels", []))
        if package.get("sdist"):
            artifacts.append(package["sdist"])
        assert artifacts, name
        assert all(artifact["hash"].startswith("sha256:") for artifact in artifacts), name

    ruff_urls = [wheel["url"] for wheel in packages["ruff"]["wheels"]]
    assert any("manylinux" in url and "aarch64" in url for url in ruff_urls)
    assert any("manylinux" in url and "x86_64" in url for url in ruff_urls)
    mypy_urls = [wheel["url"] for wheel in packages["mypy"]["wheels"]]
    assert any(url.endswith("py3-none-any.whl") for url in mypy_urls)

    dockerfile = (profile / "Dockerfile").read_text()
    assert 'uv python install "${PYTHON_VERSION}" --default' in dockerfile
    assert "uv sync --locked" in dockerfile
    assert "uv tool install" not in dockerfile
    assert "UV_PROJECT_ENVIRONMENT=" in dockerfile
    assert "/.venv/bin" in dockerfile
    assert "test -O" in dockerfile
    assert 'test "$(python --version 2>&1)" = "Python ${PYTHON_VERSION}"' in dockerfile
    assert 'test "$(python3 --version 2>&1)" = "Python ${PYTHON_VERSION}"' in dockerfile
    for command in ("pytest --version", "ruff --version", "mypy --version"):
        assert command in dockerfile


def test_derived_profiles_final_run_asserts_non_root_identity() -> None:
    for profile in DERIVED_PROFILES:
        dockerfile = (PROFILES_ROOT / profile / "Dockerfile").read_text()
        users = [
            line.removeprefix("USER ")
            for line in dockerfile.splitlines()
            if line.startswith("USER ")
        ]
        assert users
        assert users[-1] != "root"
        final_run = dockerfile[dockerfile.rfind("RUN ") :]
        assert 'test "$(id -u)" -eq 1001' in final_run
        assert dockerfile.rfind(f"USER {users[-1]}") < dockerfile.rfind("RUN ")


def test_derived_profiles_install_current_entrypoint_before_final_checks() -> None:
    for profile in DERIVED_PROFILES:
        dockerfile = (PROFILES_ROOT / profile / "Dockerfile").read_text()
        users = [
            line.removeprefix("USER ")
            for line in dockerfile.splitlines()
            if line.startswith("USER ")
        ]
        assert users
        runner = users[-1]
        assert runner != "root"
        entrypoint = f"/home/{runner}/.local/bin/entrypoint.sh"
        copy = f"COPY --chown={runner}:{runner} shared/entrypoint.sh {entrypoint}"
        chmod = f"RUN chmod 0755 {entrypoint}"
        entrypoint_instruction = f'ENTRYPOINT ["{entrypoint}"]'
        assert copy in dockerfile
        assert chmod in dockerfile
        assert entrypoint_instruction in dockerfile
        final_user = dockerfile.rfind(f"USER {runner}")
        final_run = dockerfile.rfind("RUN ")
        assert final_user < dockerfile.index(copy)
        assert dockerfile.index(copy) < dockerfile.index(chmod)
        assert dockerfile.index(chmod) < dockerfile.index(entrypoint_instruction)
        assert dockerfile.index(entrypoint_instruction) < final_run
        assert 'test "$(id -u)" -eq 1001' in dockerfile[final_run:]
