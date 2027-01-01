"""Sandbox tests for the runner-health dispatcher, installer, and x64 labels."""

from __future__ import annotations

import http.client
import json
import os
import stat
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DISPATCH = REPO / "scripts" / "dispatch-runner-health.sh"
INSTALL = REPO / "scripts" / "install-runner-health-dispatch.sh"
LABELS = REPO / "scripts" / "enable-x64-overflow-labels.sh"
CONTROL = REPO / "scripts" / "provision-control-runner-label.sh"


def _drain_request_body(handler: BaseHTTPRequestHandler) -> bytes:
    """Read the request body before responding.

    A mock that answers a POST without consuming the body closes the
    socket with the client's bytes still unread, and macOS/BSD turn that
    close into a RST - the client then fails with ConnectionResetError
    while reading the response (the dispatch/labels timing flake)."""
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


def test_dispatch_requires_a_token() -> None:
    env = os.environ.copy()
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    completed = subprocess.run(
        ["bash", str(DISPATCH)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 2
    assert "GH_TOKEN" in completed.stderr


def test_dispatch_rejects_an_unsafe_ref() -> None:
    env = os.environ.copy()
    env["GH_TOKEN"] = "token"
    env["RUNNER_HEALTH_REF"] = "main; rm -rf /"
    completed = subprocess.run(
        ["bash", str(DISPATCH)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 2
    assert "safe ref" in completed.stderr


class _Handler(BaseHTTPRequestHandler):
    runs: list[dict] = []
    dispatched: list[dict] = []
    bodies: list[bytes] = []

    def log_message(self, *_args) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"workflow_runs": self.runs}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        body = _drain_request_body(self)
        self.bodies.append(body)
        payload = json.loads(body or b"{}")
        self.dispatched.append(payload)
        self.send_response(204)
        self.end_headers()


def _serve() -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_dispatch_skips_when_a_recent_run_exists() -> None:
    _Handler.runs = [{"created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}]
    _Handler.dispatched = []
    server, url = _serve()
    try:
        env = os.environ.copy()
        env["GH_TOKEN"] = "token"
        env["GH_API"] = url
        env["GITHUB_REPOSITORY"] = "r3dlex/github-runners-for-repo"
        completed = subprocess.run(
            ["bash", str(DISPATCH)],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        server.shutdown()
    assert completed.returncode == 0, completed.stderr
    assert "skip dispatch" in completed.stdout
    assert _Handler.dispatched == []


def test_dispatch_posts_a_quoted_ref_when_the_last_run_is_old() -> None:
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _Handler.runs = [{"created_at": old}]
    _Handler.dispatched = []
    server, url = _serve()
    try:
        env = os.environ.copy()
        env["GH_TOKEN"] = "token"
        env["GH_API"] = url
        env["GITHUB_REPOSITORY"] = "r3dlex/github-runners-for-repo"
        env["RUNNER_HEALTH_REF"] = "main"
        completed = subprocess.run(
            ["bash", str(DISPATCH)],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        server.shutdown()
    assert completed.returncode == 0, completed.stderr + completed.stdout
    assert _Handler.dispatched == [{"ref": "main"}]


def test_install_sandbox_writes_units_without_systemctl(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["SANDBOX"] = "1"
    env["SANDBOX_ROOT"] = str(tmp_path)
    completed = subprocess.run(
        ["bash", str(INSTALL)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    script = tmp_path / "dispatch-runner-health.sh"
    timer = tmp_path / "systemd" / "runner-health-dispatch.timer"
    service = tmp_path / "systemd" / "runner-health-dispatch.service"
    env_file = tmp_path / "runner-health-dispatch.env"
    assert script.is_file()
    assert script.stat().st_mode & stat.S_IXUSR
    assert "OnUnitActiveSec=15min" in timer.read_text()
    assert "User=" in service.read_text()
    assert "User=root" not in service.read_text()
    assert env_file.is_file()
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert env_file.stat().st_uid == os.getuid()
    assert (
        f"User={os.environ.get('USER', '')}" in service.read_text()
        or "User=" in service.read_text()
    )
    assert "actions.runner" not in service.read_text()


def test_install_sandbox_refuses_live_paths(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["SANDBOX"] = "1"
    env["SANDBOX_ROOT"] = "/etc/systemd/system"
    completed = subprocess.run(
        ["bash", str(INSTALL)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode != 0
    assert "live path" in completed.stderr


def test_install_sandbox_refuses_a_symlink_and_dotdot_onto_a_live_path(tmp_path: Path) -> None:
    link = tmp_path / "live-link"
    link.symlink_to("/etc/systemd/system")
    env = os.environ.copy()
    env["SANDBOX"] = "1"
    env["SANDBOX_ROOT"] = str(link)
    completed = subprocess.run(
        ["bash", str(INSTALL)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode != 0
    assert "live path" in completed.stderr

    climb = "/".join([".."] * len(tmp_path.resolve().parts))
    env["SANDBOX_ROOT"] = f"{tmp_path}/nested/{climb}/etc/systemd/system"
    completed = subprocess.run(
        ["bash", str(INSTALL)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode != 0
    assert "live path" in completed.stderr


class _RunnerHandler(BaseHTTPRequestHandler):
    posted: list[str] = []
    bodies: list[bytes] = []

    def log_message(self, *_args) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        runners = [
            {
                "id": 5,
                "name": "r3dlex-linux-x64-5",
                "busy": False,
                "labels": [{"name": "self-hosted"}],
            },
            {
                "id": 6,
                "name": "r3dlex-linux-x64-6",
                "busy": True,
                "labels": [{"name": "self-hosted"}],
            },
        ]
        body = json.dumps({"runners": runners}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        self.bodies.append(_drain_request_body(self))
        self.posted.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"[]")


def test_label_script_skips_busy_runners_and_keeps_token_off_argv() -> None:
    _RunnerHandler.posted = []
    server = HTTPServer(("127.0.0.1", 0), _RunnerHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        env = os.environ.copy()
        env["GH_TOKEN"] = "super-secret-token"
        env["GH_API"] = f"http://{host}:{port}"
        completed = subprocess.run(
            ["bash", str(LABELS), "--apply"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        server.shutdown()
    assert completed.returncode == 0, completed.stderr
    assert "super-secret-token" not in completed.stdout
    assert "super-secret-token" not in completed.stderr
    assert "r3dlex-linux-x64-6: busy; skip" in completed.stdout
    assert any(path.endswith("/runners/5/labels") for path in _RunnerHandler.posted)
    assert not any(path.endswith("/runners/6/labels") for path in _RunnerHandler.posted)
    script = LABELS.read_text()
    assert 'python3 - "$org" "$token"' not in script


class _ControlHandler(BaseHTTPRequestHandler):
    posted: list[str] = []
    bodies: list[bytes] = []

    def log_message(self, *_args) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        if "/repos/" in self.path:
            runners = [
                {
                    "id": 33,
                    "name": "r3dlex-control-1",
                    "busy": False,
                    "labels": [{"name": "self-hosted"}, {"name": "r3dlex-control"}],
                }
            ]
        else:
            runners = [
                {
                    "id": 1,
                    "name": "r3dlex-linux-x64-1",
                    "busy": False,
                    "labels": [{"name": "self-hosted"}, {"name": "Linux"}],
                },
                {
                    "id": 9,
                    "name": "org-control-candidate",
                    "busy": False,
                    "labels": [{"name": "self-hosted"}],
                },
            ]
        body = json.dumps({"runners": runners}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        self.bodies.append(_drain_request_body(self))
        self.posted.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"[]")


def test_control_label_script_refuses_linux_runners_and_keeps_token_off_argv() -> None:
    _ControlHandler.posted = []
    server = HTTPServer(("127.0.0.1", 0), _ControlHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        env = os.environ.copy()
        env["GH_TOKEN"] = "super-secret-token"
        env["GH_API"] = f"http://{host}:{port}"
        completed = subprocess.run(
            ["bash", str(CONTROL), "--apply"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        server.shutdown()
    assert completed.returncode == 0, completed.stderr
    assert "super-secret-token" not in completed.stdout
    assert "super-secret-token" not in completed.stderr
    assert "org r3dlex-linux-x64-1 (id 1): has Linux; refuse" in completed.stdout
    assert "repo r3dlex-control-1 (id 33): already has r3dlex-control" in completed.stdout
    assert any(path.endswith("/runners/9/labels") for path in _ControlHandler.posted)
    assert not any(path.endswith("/runners/1/labels") for path in _ControlHandler.posted)
    assert not any(
        "/repos/" in path and path.endswith("/labels") for path in _ControlHandler.posted
    )


class _ListingFailureHandler(BaseHTTPRequestHandler):
    fail_scope = "repo"

    def log_message(self, *_args) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        repo_request = "/repos/" in self.path
        if (self.fail_scope == "repo" and repo_request) or (
            self.fail_scope == "org" and not repo_request
        ):
            self.send_response(403)
            self.end_headers()
            return
        runners = [
            {
                "id": 1,
                "name": "r3dlex-linux-x64-1",
                "busy": False,
                "labels": [{"name": "self-hosted"}, {"name": "Linux"}],
            }
        ]
        body = json.dumps({"runners": runners}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _run_control_script(handler: type[BaseHTTPRequestHandler]) -> subprocess.CompletedProcess[str]:
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        env = os.environ.copy()
        env["GH_TOKEN"] = "super-secret-token"
        env["GH_API"] = f"http://{host}:{port}"
        return subprocess.run(
            ["bash", str(CONTROL)],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        server.shutdown()


def test_control_label_script_fails_when_repo_listing_fails() -> None:
    _ListingFailureHandler.fail_scope = "repo"
    completed = _run_control_script(_ListingFailureHandler)
    assert completed.returncode != 0
    assert "repo: listing failed (403)" in completed.stderr
    assert "super-secret-token" not in completed.stdout
    assert "super-secret-token" not in completed.stderr


def test_control_label_script_fails_when_org_listing_fails() -> None:
    _ListingFailureHandler.fail_scope = "org"
    completed = _run_control_script(_ListingFailureHandler)
    assert completed.returncode != 0
    assert "org: listing failed (403)" in completed.stderr
    assert "super-secret-token" not in completed.stdout
    assert "super-secret-token" not in completed.stderr


def test_mock_handlers_drain_post_bodies_before_responding() -> None:
    """Regression pin for the dispatch/labels timing flake.

    Answering a POST without reading the request body leaves the client's
    bytes unread in the socket, and macOS/BSD answer that close with a
    RST, so the client intermittently dies with ConnectionResetError
    while reading the response. Draining the body first makes the close
    a clean FIN; this test pins that every mock handler consumes it."""
    for handler in (_Handler, _RunnerHandler, _ControlHandler):
        handler.bodies = []
        server = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        try:
            body = b'{"labels": ["overflow"]}'
            connection = http.client.HTTPConnection(host, port, timeout=10)
            connection.request(
                "POST",
                "/orgs/example/actions/runners/5/labels",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            assert response.status in (200, 204)
            response.read()
            connection.close()
        finally:
            server.shutdown()
        assert handler.bodies == [body], handler.__name__
