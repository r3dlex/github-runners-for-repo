"""Tests for tools/check_ci_base_job_registry.py."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "check_ci_base_job_registry.py"
OWNER = "example-org"
REPOSITORY = "example-org/example-repo"
IMAGE = "ghcr.io/example-org/ci-base-job:v0.1.0"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_ci_base_job_registry", TOOL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load_tool()


def _package() -> dict[str, Any]:
    return {
        "visibility": "private",
        "package_type": "container",
        "owner": {"login": OWNER},
        "repository": {"full_name": REPOSITORY},
    }


def _manifest() -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "manifests": [
            {"platform": {"os": "linux", "architecture": "amd64"}},
            {"platform": {"os": "linux", "architecture": "arm64"}},
        ],
    }


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def _fake_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package_text: str,
    manifest_text: str,
    owner_type: str = "Organization",
) -> Path:
    repository_json = tmp_path / "repository.json"
    package_json = tmp_path / "package.json"
    manifest_json = tmp_path / "manifest.json"
    call_log = tmp_path / "calls.log"
    repository_json.write_text(json.dumps({"owner": {"type": owner_type}}))
    package_json.write_text(package_text)
    manifest_json.write_text(manifest_text)

    _write_executable(
        tmp_path / "gh",
        """#!/usr/bin/env python3
import os
from pathlib import Path
import sys

with open(os.environ["CALL_LOG"], "a") as log:
    print("gh " + " ".join(sys.argv[1:]), file=log)
if len(sys.argv) > 2 and sys.argv[1] == "api" and sys.argv[2].startswith("repos/"):
    print(Path(os.environ["REPOSITORY_JSON"]).read_text())
    raise SystemExit(0)
if len(sys.argv) > 2 and sys.argv[1] == "api" and sys.argv[2].startswith(("orgs/", "users/")):
    print(Path(os.environ["PACKAGE_JSON"]).read_text())
    raise SystemExit(0)
raise SystemExit(1)
""",
    )
    _write_executable(
        tmp_path / "docker",
        """#!/usr/bin/env python3
import os
from pathlib import Path
import sys

with open(os.environ["CALL_LOG"], "a") as log:
    print("docker " + " ".join(sys.argv[1:]), file=log)
if sys.argv[1:4] == ["buildx", "imagetools", "inspect"]:
    print(Path(os.environ["MANIFEST_JSON"]).read_text())
    raise SystemExit(0)
raise SystemExit(1)
""",
    )

    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("CALL_LOG", str(call_log))
    monkeypatch.setenv("REPOSITORY_JSON", str(repository_json))
    monkeypatch.setenv("PACKAGE_JSON", str(package_json))
    monkeypatch.setenv("MANIFEST_JSON", str(manifest_json))
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", OWNER)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    return call_log


class TestPackageErrors:
    def test_private_linked_package_passes(self) -> None:
        assert tool.package_errors(_package(), OWNER, REPOSITORY) == []

    def test_owner_and_repository_comparison_ignores_case(self) -> None:
        package = _package()
        package["owner"]["login"] = OWNER.upper()
        package["repository"]["full_name"] = REPOSITORY.upper()
        assert tool.package_errors(package, OWNER, REPOSITORY) == []

    @pytest.mark.parametrize(
        ("override", "message"),
        [
            ({"visibility": "public"}, "visibility"),
            ({"package_type": "npm"}, "package type"),
            ({"owner": {"login": "other-org"}}, "owner"),
            ({"repository": {"full_name": "other-org/other-repo"}}, "repository link"),
            ({"repository": None}, "repository link"),
        ],
    )
    def test_invalid_package_metadata_fails(self, override: dict[str, Any], message: str) -> None:
        package = {**_package(), **override}
        errors = tool.package_errors(package, OWNER, REPOSITORY)
        assert any(message in error for error in errors)

    def test_non_object_package_fails(self) -> None:
        assert tool.package_errors([], OWNER, REPOSITORY) == [
            "package response is not a JSON object"
        ]


class TestManifestErrors:
    def test_required_platforms_and_attestation_pass(self) -> None:
        document = _manifest()
        document["manifests"].append({"platform": {"os": "unknown", "architecture": "unknown"}})
        assert tool.manifest_errors(document) == []

    def test_missing_arm64_fails(self) -> None:
        document = _manifest()
        document["manifests"] = document["manifests"][:1]
        errors = tool.manifest_errors(document)
        assert any("linux/arm64" in error for error in errors)

    @pytest.mark.parametrize(
        "document",
        [
            None,
            {},
            {"manifests": None},
            {"manifests": [None]},
            {"manifests": [{"platform": None}]},
            {"manifests": [{"platform": {"os": "linux"}}]},
        ],
    )
    def test_malformed_manifest_fails(self, document: Any) -> None:
        assert tool.manifest_errors(document)


class TestCommandLine:
    @pytest.mark.parametrize(
        ("owner_type", "collection"),
        [("Organization", "orgs"), ("User", "users")],
    )
    def test_cli_verifies_package_and_manifest(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        owner_type: str,
        collection: str,
    ) -> None:
        call_log = _fake_registry(
            tmp_path,
            monkeypatch,
            json.dumps(_package()),
            json.dumps(_manifest()),
            owner_type=owner_type,
        )

        assert tool.main(["--image", IMAGE]) == 0

        calls = call_log.read_text().splitlines()
        assert f"gh api repos/{REPOSITORY}" in calls
        assert f"gh api {collection}/{OWNER}/packages/container/ci-base-job" in calls
        assert f"docker buildx imagetools inspect --raw {IMAGE}" in calls
        assert "verified private package" in capsys.readouterr().out

    def test_unsupported_owner_type_fails_before_package(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        call_log = _fake_registry(
            tmp_path,
            monkeypatch,
            json.dumps(_package()),
            json.dumps(_manifest()),
            owner_type="Bot",
        )

        assert tool.main(["--image", IMAGE]) == 1

        calls = call_log.read_text()
        assert "packages/container" not in calls
        assert "docker " not in calls
        assert "unsupported repository owner type" in capsys.readouterr().out

    def test_public_package_fails_before_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        package = _package()
        package["visibility"] = "public"
        call_log = _fake_registry(
            tmp_path, monkeypatch, json.dumps(package), json.dumps(_manifest())
        )

        assert tool.main(["--image", IMAGE]) == 1

        assert "docker " not in call_log.read_text()
        assert "visibility" in capsys.readouterr().out

    def test_malformed_package_json_fails_before_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        call_log = _fake_registry(tmp_path, monkeypatch, "not json", json.dumps(_manifest()))

        assert tool.main(["--image", IMAGE]) == 1

        assert "docker " not in call_log.read_text()
        assert "malformed JSON" in capsys.readouterr().out

    def test_registry_command_failure_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_executable(
            tmp_path / "gh",
            """#!/usr/bin/env python3
import sys
print("denied", file=sys.stderr)
raise SystemExit(1)
""",
        )
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
        monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", OWNER)
        monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)

        assert tool.main(["--image", IMAGE]) == 1
        assert "denied" in capsys.readouterr().out

    def test_cli_requires_repository_environment(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv("GITHUB_REPOSITORY_OWNER", raising=False)
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)

        assert tool.main(["--image", IMAGE]) == 2
        assert "required" in capsys.readouterr().out
