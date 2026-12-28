"""Sandbox tests for host-side Colima fleet provisioning (scripts/provision-colima-ci.sh).

Replaces `id`, `uname`, `colima`, `docker`, `systemctl`, and `loginctl` with
deterministic stubs on `PATH` so the tests verify XDG/legacy `COLIMA_DIR`
resolution, `COLIMA_MOUNT_TYPE` defaults and drift reporting, `--recreate`
container/volume migration and fail-fast preflight, `colima.service` atomic
updates, guardrails, and token confinement at the Docker CLI boundary without
touching a live VM or Docker daemon. `config.sh` receives `--token` in its
short-lived argv inside the one-shot container; stdin does not hide that argv.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "provision-colima-ci.sh"
PROFILES_ROOT = SCRIPT.parent / "ci-images" / "profiles"
PROFILES = ("base", "node-deno", "python", "rust-go")

IMAGE_DIGEST = "sha256:" + "0123456789abcdef" * 4

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="provisioning needs bash")

TOKEN = "gha-reg-token-do-not-leak"

RECORD_CALL_PREAMBLE = """\
seq_file="$STUB_STATE/seq"
seq=0
if [[ -f "$seq_file" ]]; then
  IFS= read -r seq <"$seq_file" || seq=0
fi
seq=$((seq + 1))
printf '%s\\n' "$seq" >"$seq_file"
call_id="$(printf '%04d' "$seq")"
call_prefix="$STUB_STATE/calls/$call_id"
printf '%s' "$TOOL_NAME" >"$call_prefix.tool"
printf '%s' "${RUNNER_TOKEN-unset}" >"$call_prefix.token_env"
if [[ "$#" -gt 0 ]]; then
  printf '%s\\n' "$@" >"$call_prefix.args"
else
  : >"$call_prefix.args"
fi
"""

ID_STUB = """\
#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  -u) printf '%s\\n' "${STUB_UID:-1000}" ;;
  -un) printf '%s\\n' "${STUB_USER:-runnerop}" ;;
  *) exit 1 ;;
esac
"""

UNAME_STUB = """\
#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "-m" ]]; then
  printf '%s\\n' "${STUB_ARCH:-x86_64}"
  exit 0
fi
exit 1
"""

COLIMA_STUB = (
    "#!/usr/bin/env bash\nset -euo pipefail\nTOOL_NAME=colima\n"
    + RECORD_CALL_PREAMBLE
    + """\
if [[ "${STUB_COLIMA_FAIL:-0}" == "1" ]]; then
  echo "colima fatal: qemu failed to allocate disk" >&2
  exit 1
fi
printf 'starting colima\\nvm ready\\ndocker ready\\ndone\\n'
"""
)

SYSTEMCTL_STUB = (
    "#!/usr/bin/env bash\nset -euo pipefail\nTOOL_NAME=systemctl\n"
    + RECORD_CALL_PREAMBLE
    + """\
exit 0
"""
)

LOGINCTL_STUB = (
    "#!/usr/bin/env bash\nset -euo pipefail\nTOOL_NAME=loginctl\n"
    + RECORD_CALL_PREAMBLE
    + """\
printf '%s\\n' "${STUB_LINGER:-yes}"
"""
)

DOCKER_STUB = (
    "#!/usr/bin/env bash\nset -euo pipefail\nTOOL_NAME=docker\n"
    + RECORD_CALL_PREAMBLE
    + r"""
subcmd="${1:-}"
shift || true
case "$subcmd" in
  build)
    exit 0
    ;;
  pull)
    if [[ -n "${STUB_PULL_ERROR+x}" ]]; then
      printf '%s\n' "$STUB_PULL_ERROR" >&2
      exit "${STUB_PULL_STATUS:-1}"
    fi
    exit 0
    ;;
  ps)
    if [[ -n "${STUB_PS_ERROR+x}" ]]; then
      printf '%s\n' "$STUB_PS_ERROR" >&2
      exit "${STUB_PS_STATUS:-1}"
    fi
    shopt -s nullglob
    entries=("$STUB_STATE"/containers/*)
    shopt -u nullglob
    if [[ "${#entries[@]}" -gt 0 ]]; then
      for entry in "${entries[@]}"; do
        cname="$(basename "$entry")"
        state="$(cat "$entry")"
        if [[ "${1:-}" == "-a" ]]; then
          printf '%s\n' "$cname"
        elif [[ "$state" == "true" ]]; then
          img="stub-image"
          [[ -f "$STUB_STATE/meta/$cname.image" ]] && img="$(cat "$STUB_STATE/meta/$cname.image")"
          printf '%s\t%s\tUp 1 minute\n' "$cname" "$img"
        fi
      done
    fi
    exit 0
    ;;
  update)
    mem=""
    swap=""
    cname=""
    while [[ "$#" -gt 0 ]]; do
      case "$1" in
        --memory) mem="$2"; shift 2 ;;
        --memory-swap) swap="$2"; shift 2 ;;
        *) cname="$1"; shift ;;
      esac
    done
    [[ -f "$STUB_STATE/containers/$cname" ]] || { echo "no such container: $cname" >&2; exit 1; }
    printf '%s/%s\n' "$mem" "$swap" >"$STUB_STATE/meta/$cname.caps"
    exit 0
    ;;
  image)
    [[ "${1:-}" == "inspect" ]] || { echo "unexpected docker image subcommand" >&2; exit 1; }
    shift
    format=""
    image=""
    while [[ "$#" -gt 0 ]]; do
      case "$1" in
        --format | -f) format="$2"; shift 2 ;;
        *) image="$1"; shift ;;
      esac
    done
    [[ -n "$image" ]] || { echo "missing image" >&2; exit 1; }
    if [[ -n "${STUB_IMAGE_INSPECT_ERROR+x}" ]]; then
      printf '%s\n' "$STUB_IMAGE_INSPECT_ERROR" >&2
      exit "${STUB_IMAGE_INSPECT_STATUS:-1}"
    fi
    repo="${image%:*}"
    tag="${image##*:}"
    digest="${STUB_IMAGE_DIGEST:-sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef}"
    case "$format" in
      '{{.Os}}/{{.Architecture}}')
        printf '%s/%s\n' "${STUB_IMAGE_OS-linux}" "${STUB_IMAGE_ARCH-amd64}"
        ;;
      '{{.Config.User}}')
        printf '%s\n' "${STUB_IMAGE_USER-runner}"
        ;;
      '{{range .Config.Env}}{{println .}}{{end}}')
        if [[ -n "${STUB_IMAGE_ENV+x}" ]]; then
          printf '%s\n' "$STUB_IMAGE_ENV"
        else
          printf 'PATH=/usr/bin\nCI_IMAGE_PROFILE=%s\n' "${PROFILE:-base}"
        fi
        ;;
      '{{index .Config.Labels "org.opencontainers.image.version"}}')
        printf '%s\n' "${STUB_IMAGE_VERSION-$tag}"
        ;;
      '{{range .RepoDigests}}{{println .}}{{end}}')
        if [[ -n "${STUB_IMAGE_REPO_DIGESTS+x}" ]]; then
          printf '%s\n' "$STUB_IMAGE_REPO_DIGESTS"
        else
          printf '%s@%s\n' "$repo" "$digest"
        fi
        ;;
      *)
        echo "unexpected image inspect format: $format" >&2
        exit 1
        ;;
    esac
    exit 0
    ;;
  inspect)
    # Expected: inspect -f '{{.State.Running}}' <name>
    cname="${3:-}"
    [[ -f "$STUB_STATE/containers/$cname" ]] || { echo "no such container: $cname" >&2; exit 1; }
    cat "$STUB_STATE/containers/$cname"
    exit 0
    ;;
  volume)
    vsub="${1:-}"
    vol="${2:-}"
    if [[ "$vsub" == "inspect" ]]; then
      if [[ -n "${STUB_VOLUME_INSPECT_ERROR+x}" ]]; then
        if [[ -z "${STUB_VOLUME_INSPECT_ERROR_VOLUME:-}" || "$vol" == "$STUB_VOLUME_INSPECT_ERROR_VOLUME" ]]; then
          printf '%s\n' "$STUB_VOLUME_INSPECT_ERROR" >&2
          exit "${STUB_VOLUME_INSPECT_STATUS:-1}"
        fi
      fi
      [[ -d "$STUB_STATE/volumes/$vol" ]] && exit 0
      if [[ -n "${STUB_VOLUME_NOT_FOUND_OUTPUT+x}" ]]; then
        printf '%s\n' "$STUB_VOLUME_NOT_FOUND_OUTPUT" >&2
      else
        printf 'Error response from daemon: volume name "%s" not found\n' "$vol" >&2
      fi
      exit 1
    fi
    exit 1
    ;;
  rm)
    cname=""
    while [[ "$#" -gt 0 ]]; do
      case "$1" in
        -f) shift ;;
        *) cname="$1"; shift ;;
      esac
    done
    rm -f "$STUB_STATE/containers/$cname"
    printf '%s\n' "$cname" >>"$STUB_STATE/removed_containers.log"
    exit 0
    ;;
  run)
    interactive=0
    register_only=0
    cname=""
    vol_name=""
    image=""
    while [[ "$#" -gt 0 ]]; do
      case "$1" in
        --rm | -d | --init) shift ;;
        -i) interactive=1; shift ;;
        --name) cname="$2"; shift 2 ;;
        --platform | --restart | --memory | --memory-swap | -e) shift 2 ;;
        -v)
          vol_spec="$2"
          vol_name="${vol_spec%%:*}"
          shift 2
          ;;
        --register-only) register_only=1; shift ;;
        *) image="$1"; shift ;;
      esac
    done
    stdin_line=""
    if [[ "$interactive" -eq 1 ]]; then
      cat >"$call_prefix.stdin"
      IFS= read -r stdin_line <"$call_prefix.stdin" || true
    fi
    if [[ -n "$vol_name" ]]; then
      mkdir -p "$STUB_STATE/volumes/$vol_name"
    fi
    if [[ "$register_only" -eq 1 ]]; then
      [[ -n "$vol_name" ]] || { echo "missing volume mount" >&2; exit 1; }
      if [[ -f "$STUB_STATE/volumes/$vol_name/.runner" ]]; then
        exit 0
      fi
      stdin_line="${stdin_line%$'\r'}"
      if [[ -z "${stdin_line//[[:space:]]/}" ]]; then
        echo "error: registration token is required via stdin, RUNNER_TOKEN_FILE, or RUNNER_TOKEN" >&2
        exit 1
      fi
      printf 'registered\n' >"$STUB_STATE/volumes/$vol_name/.runner"
      exit 0
    fi
    [[ -n "$cname" && -n "$vol_name" ]] || { echo "missing --name or -v" >&2; exit 1; }
    [[ -f "$STUB_STATE/volumes/$vol_name/.runner" ]] || {
      echo "error: unregistered volume $vol_name" >&2
      exit 1
    }
    printf 'true\n' >"$STUB_STATE/containers/$cname"
    printf '%s\n' "$image" >"$STUB_STATE/meta/$cname.image"
    exit 0
    ;;
  *)
    echo "unexpected docker subcommand: $subcmd" >&2
    exit 1
    ;;
esac
"""
)


@dataclass(frozen=True)
class Call:
    tool: str
    args: list[str]
    token_env: str
    stdin: str | None


class ProvisionSandbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.bin_dir = root / "bin"
        self.state_dir = root / "state"
        self.home.mkdir()
        self.bin_dir.mkdir()
        for sub in ("calls", "containers", "volumes", "meta"):
            (self.state_dir / sub).mkdir(parents=True)

        for name, content in (
            ("id", ID_STUB),
            ("uname", UNAME_STUB),
            ("colima", COLIMA_STUB),
            ("docker", DOCKER_STUB),
            ("systemctl", SYSTEMCTL_STUB),
            ("loginctl", LOGINCTL_STUB),
        ):
            path = self.bin_dir / name
            path.write_text(content)
            path.chmod(0o755)

    def seed_container(
        self,
        name: str,
        *,
        running: bool = True,
        image: str = "old-image:root-leaking",
        with_volume: bool = False,
        registered_volume: bool = True,
    ) -> None:
        (self.state_dir / "containers" / name).write_text("true\n" if running else "false\n")
        (self.state_dir / "meta" / f"{name}.image").write_text(f"{image}\n")
        if with_volume:
            vol_dir = self.state_dir / "volumes" / f"{name}-runner"
            vol_dir.mkdir(parents=True, exist_ok=True)
            if registered_volume:
                (vol_dir / ".runner").write_text("existing-registration\n")

    def seed_volume(self, name: str, *, registered: bool = True) -> None:
        vol_dir = self.state_dir / "volumes" / f"{name}-runner"
        vol_dir.mkdir(parents=True, exist_ok=True)
        if registered:
            (vol_dir / ".runner").write_text("existing-registration\n")

    def container_exists(self, name: str) -> bool:
        return (self.state_dir / "containers" / name).is_file()

    def container_image(self, name: str) -> str:
        return (self.state_dir / "meta" / f"{name}.image").read_text().strip()

    def volume_registered(self, name: str) -> bool:
        return (self.state_dir / "volumes" / f"{name}-runner" / ".runner").is_file()

    def removed_containers(self) -> list[str]:
        log = self.state_dir / "removed_containers.log"
        return log.read_text().splitlines() if log.is_file() else []

    def reset_calls(self) -> None:
        shutil.rmtree(self.state_dir / "calls")
        (self.state_dir / "calls").mkdir()
        (self.state_dir / "seq").unlink(missing_ok=True)

    def calls(self, tool: str | None = None) -> list[Call]:
        records: list[Call] = []
        for tool_file in sorted((self.state_dir / "calls").glob("*.tool")):
            prefix = tool_file.with_suffix("")
            call_tool = tool_file.read_text()
            if tool is not None and call_tool != tool:
                continue
            raw_args = prefix.with_suffix(".args").read_text()
            args = raw_args.splitlines() if raw_args else []
            token_env = prefix.with_suffix(".token_env").read_text()
            stdin_file = prefix.with_suffix(".stdin")
            stdin = stdin_file.read_text() if stdin_file.is_file() else None
            records.append(Call(tool=call_tool, args=args, token_env=token_env, stdin=stdin))
        return records

    def run(
        self,
        *cli_args: str,
        **env_overrides: str | None,
    ) -> subprocess.CompletedProcess[str]:
        env: dict[str, str] = {
            "HOME": str(self.home),
            "USER": "runnerop",
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "STUB_STATE": str(self.state_dir),
            "STUB_IMAGE_DIGEST": IMAGE_DIGEST,
            "RUNNER_START_INDEX": "5",
            "RUNNER_COUNT": "2",
        }
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return subprocess.run(
            ["bash", str(SCRIPT), *cli_args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


def _assert_no_docker_writes(sandbox: ProvisionSandbox, *, pull_allowed: bool = False) -> None:
    forbidden = {"build", "rm", "run", "update"}
    forbidden_pairs = {
        ("container", "rm"),
        ("container", "update"),
        ("image", "rm"),
        ("system", "prune"),
        ("volume", "create"),
        ("volume", "rm"),
    }
    if not pull_allowed:
        forbidden.add("pull")
    for call in sandbox.calls("docker"):
        assert call.args[0] not in forbidden
        assert tuple(call.args[:2]) not in forbidden_pairs


@pytest.fixture
def sandbox(tmp_path: Path) -> ProvisionSandbox:
    return ProvisionSandbox(tmp_path)


def test_xdg_default_colima_dir_when_legacy_dot_colima_absent(sandbox: ProvisionSandbox) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN)

    assert result.returncode == 0, result.stderr
    xdg_yaml = sandbox.home / ".config" / "colima" / "default" / "colima.yaml"
    assert xdg_yaml.is_file()
    assert not (sandbox.home / ".colima").exists()
    assert xdg_yaml.read_text() == "cpu: 6\nmemory: 24\ndisk: 100\nmountType: sshfs\n"


def test_xdg_config_home_custom_path_used_for_colima_and_systemd_unit(
    sandbox: ProvisionSandbox,
    tmp_path: Path,
) -> None:
    custom_xdg = tmp_path / "custom-xdg"
    result = sandbox.run(RUNNER_TOKEN=TOKEN, XDG_CONFIG_HOME=f"{custom_xdg}//")

    assert result.returncode == 0, result.stderr
    assert (custom_xdg / "colima" / "default" / "colima.yaml").is_file()
    assert (custom_xdg / "systemd" / "user" / "colima.service").is_file()
    assert not (sandbox.home / ".colima").exists()
    assert not (sandbox.home / ".config").exists()


def test_relative_xdg_config_home_rejected(sandbox: ProvisionSandbox) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN, XDG_CONFIG_HOME="relative/xdg")

    assert result.returncode != 0
    assert "XDG_CONFIG_HOME must be an absolute path" in result.stderr
    assert sandbox.calls() == []


@pytest.mark.parametrize("bad_xdg", ["/", "//", "///"])
def test_root_xdg_config_home_rejected(sandbox: ProvisionSandbox, bad_xdg: str) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN, XDG_CONFIG_HOME=bad_xdg)

    assert result.returncode != 0
    assert "XDG_CONFIG_HOME must not be /" in result.stderr
    assert sandbox.calls() == []


def test_relative_colima_dir_rejected(sandbox: ProvisionSandbox) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN, COLIMA_DIR="profile/default")

    assert result.returncode != 0
    assert "COLIMA_DIR must be an absolute path" in result.stderr
    assert sandbox.calls() == []


@pytest.mark.parametrize("bad_dir", ["/", "//", "///"])
def test_root_colima_dir_rejected(sandbox: ProvisionSandbox, bad_dir: str) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN, COLIMA_DIR=bad_dir)

    assert result.returncode != 0
    assert "COLIMA_DIR must not be /" in result.stderr
    assert sandbox.calls() == []


def test_legacy_dot_colima_directory_takes_precedence_over_xdg(
    sandbox: ProvisionSandbox,
    tmp_path: Path,
) -> None:
    (sandbox.home / ".colima").mkdir()
    custom_xdg = tmp_path / "custom-xdg"

    result = sandbox.run(RUNNER_TOKEN=TOKEN, XDG_CONFIG_HOME=str(custom_xdg))

    assert result.returncode == 0, result.stderr
    assert (sandbox.home / ".colima" / "default" / "colima.yaml").is_file()
    assert not (custom_xdg / "colima").exists()


def test_legacy_dot_colima_symlink_takes_precedence_over_xdg(
    sandbox: ProvisionSandbox,
    tmp_path: Path,
) -> None:
    target = tmp_path / "legacy-colima-store"
    target.mkdir()
    (sandbox.home / ".colima").symlink_to(target)
    custom_xdg = tmp_path / "custom-xdg"

    result = sandbox.run(RUNNER_TOKEN=TOKEN, XDG_CONFIG_HOME=str(custom_xdg))

    assert result.returncode == 0, result.stderr
    assert (target / "default" / "colima.yaml").is_file()
    assert not (custom_xdg / "colima").exists()


def test_explicit_colima_dir_override_wins_over_legacy_and_xdg(
    sandbox: ProvisionSandbox,
    tmp_path: Path,
) -> None:
    (sandbox.home / ".colima").mkdir()
    custom_xdg = tmp_path / "custom-xdg"
    explicit_dir = tmp_path / "explicit-profile"

    result = sandbox.run(
        RUNNER_TOKEN=TOKEN,
        XDG_CONFIG_HOME=str(custom_xdg),
        COLIMA_DIR=f"{explicit_dir}///",
    )

    assert result.returncode == 0, result.stderr
    assert (explicit_dir / "colima.yaml").is_file()
    assert not (sandbox.home / ".colima" / "default").exists()
    assert not (custom_xdg / "colima").exists()


@pytest.mark.parametrize("mount_type", ["9p", "virtiofs"])
def test_colima_mount_type_override(sandbox: ProvisionSandbox, mount_type: str) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN, COLIMA_MOUNT_TYPE=mount_type)

    assert result.returncode == 0, result.stderr
    xdg_yaml = sandbox.home / ".config" / "colima" / "default" / "colima.yaml"
    assert f"mountType: {mount_type}\n" in xdg_yaml.read_text()


def test_invalid_colima_mount_type_rejected_before_colima_starts(
    sandbox: ProvisionSandbox,
) -> None:
    result = sandbox.run(RUNNER_TOKEN=TOKEN, COLIMA_MOUNT_TYPE="nfs")

    assert result.returncode != 0
    assert "COLIMA_MOUNT_TYPE must be one of sshfs, 9p, virtiofs" in result.stderr
    assert sandbox.calls("colima") == []


def test_existing_colima_yaml_drift_notes_and_clean_match(sandbox: ProvisionSandbox) -> None:
    xdg_yaml = sandbox.home / ".config" / "colima" / "default" / "colima.yaml"
    xdg_yaml.parent.mkdir(parents=True)
    original = "cpu: 4\nmemory: 16\ndisk: 60\nmountType: virtiofs\n"
    xdg_yaml.write_text(original)

    drifted = sandbox.run(RUNNER_COUNT="0")

    assert drifted.returncode == 0, drifted.stderr
    assert xdg_yaml.read_text() == original
    assert "different mountType value (want sshfs)" in drifted.stdout
    assert "different cpu value (want 6)" in drifted.stdout
    assert "different memory value (want 24)" in drifted.stdout
    assert "different disk value (want 100)" in drifted.stdout

    xdg_yaml.write_text('cpu: 6\nmemory: 24\ndisk: 100\nmountType: "sshfs" # live inspiron\n')
    matched = sandbox.run(RUNNER_COUNT="0")

    assert matched.returncode == 0, matched.stderr
    assert "different mountType value" not in matched.stdout
    assert "different cpu value" not in matched.stdout
    assert "different memory value" not in matched.stdout
    assert "different disk value" not in matched.stdout

    xdg_yaml.write_text("cpu: 6   \nmemory: 24\ndisk: 100\nmountType: sshfs # ok\n")
    with_ws_comment = sandbox.run(RUNNER_COUNT="0")

    assert with_ws_comment.returncode == 0, with_ws_comment.stderr
    assert "different mountType value" not in with_ws_comment.stdout
    assert "different cpu value" not in with_ws_comment.stdout

    xdg_yaml.write_text("cpu: 6#extra\nmemory: 24\ndisk: 100\nmountType: sshfs#extra\n")
    unspaced_comment = sandbox.run(RUNNER_COUNT="0")

    assert unspaced_comment.returncode == 0, unspaced_comment.stderr
    assert "different mountType value (want sshfs)" in unspaced_comment.stdout
    assert "different cpu value (want 6)" in unspaced_comment.stdout


def test_default_mode_keeps_existing_containers_and_updates_caps(
    sandbox: ProvisionSandbox,
) -> None:
    sandbox.seed_container("r3dlex-linux-x64-5", running=True)
    sandbox.seed_container("r3dlex-linux-x64-6", running=False)

    result = sandbox.run()

    assert result.returncode == 0, result.stderr
    assert sandbox.removed_containers() == []
    assert "r3dlex-linux-x64-6 exists but is not running" in result.stdout
    assert (sandbox.state_dir / "meta" / "r3dlex-linux-x64-5.caps").read_text() == "6g/8g\n"
    assert (sandbox.state_dir / "meta" / "r3dlex-linux-x64-6.caps").read_text() == "6g/8g\n"


@pytest.mark.parametrize(
    ("cli_args", "extra_env"),
    [
        (("--recreate",), {}),
        (("--recreate",), {"RUNNER_TOKEN": "   \r\n"}),
        ((), {"RECREATE_CONTAINERS": "1"}),
    ],
)
def test_recreate_fails_fast_without_token_when_volume_missing_preserving_running_containers(
    sandbox: ProvisionSandbox,
    cli_args: tuple[str, ...],
    extra_env: dict[str, str],
) -> None:
    sandbox.seed_container("r3dlex-linux-x64-5", running=True, with_volume=False)
    sandbox.seed_container("r3dlex-linux-x64-6", running=True, with_volume=False)

    result = sandbox.run(*cli_args, **extra_env)

    assert result.returncode != 0
    assert "RUNNER_TOKEN is required" in result.stderr
    assert sandbox.removed_containers() == []
    assert sandbox.container_exists("r3dlex-linux-x64-5")
    assert sandbox.container_exists("r3dlex-linux-x64-6")
    assert sandbox.container_image("r3dlex-linux-x64-5") == "old-image:root-leaking"
    assert sandbox.container_image("r3dlex-linux-x64-6") == "old-image:root-leaking"


def test_recreate_fails_fast_without_token_when_volume_is_unregistered(
    sandbox: ProvisionSandbox,
) -> None:
    sandbox.seed_container(
        "r3dlex-linux-x64-5",
        running=True,
        with_volume=True,
        registered_volume=True,
    )
    sandbox.seed_container(
        "r3dlex-linux-x64-6",
        running=True,
        with_volume=True,
        registered_volume=False,
    )

    result = sandbox.run("--recreate")

    assert result.returncode != 0
    assert "registration token is required" in result.stderr
    assert (
        "volume r3dlex-linux-x64-6-runner for r3dlex-linux-x64-6 is not registered" in result.stderr
    )
    assert "mint RUNNER_TOKEN with:" in result.stderr
    assert "r3dlex-linux-x64-5" not in result.stderr
    assert sandbox.removed_containers() == []
    assert sandbox.container_exists("r3dlex-linux-x64-5")
    assert sandbox.container_exists("r3dlex-linux-x64-6")


@pytest.mark.parametrize(
    ("cli_args", "extra_env"),
    [
        (("--recreate",), {}),
        ((), {"RECREATE_CONTAINERS": "1"}),
    ],
)
def test_recreate_migrates_unvolumed_containers_via_stdin_and_init(
    sandbox: ProvisionSandbox,
    cli_args: tuple[str, ...],
    extra_env: dict[str, str],
) -> None:
    sandbox.seed_container("r3dlex-linux-x64-5", running=True, with_volume=False)
    sandbox.seed_container("r3dlex-linux-x64-6", running=True, with_volume=False)

    result = sandbox.run(*cli_args, RUNNER_TOKEN=TOKEN, **extra_env)

    assert result.returncode == 0, result.stderr
    assert sandbox.removed_containers() == ["r3dlex-linux-x64-5", "r3dlex-linux-x64-6"]
    for name in ("r3dlex-linux-x64-5", "r3dlex-linux-x64-6"):
        assert sandbox.container_exists(name)
        assert sandbox.volume_registered(name)
        assert sandbox.container_image(name) == "github-runner-linux-x64:2.338.2-nonroot"

    docker_calls = sandbox.calls("docker")
    reg_calls = [c for c in docker_calls if "--register-only" in c.args]
    assert len(reg_calls) == 2
    assert [c.stdin for c in reg_calls] == [f"{TOKEN}\n", f"{TOKEN}\n"]

    run_d_calls = [c for c in docker_calls if "run" in c.args and "-d" in c.args]
    assert len(run_d_calls) == 2
    for call in run_d_calls:
        assert "--init" in call.args
        assert "--restart" in call.args
        assert call.args[call.args.index("--restart") + 1] == "unless-stopped"


def test_recreate_upgrades_already_volumed_containers_without_runner_token(
    sandbox: ProvisionSandbox,
) -> None:
    new_image = "github-runner-linux-x64:2.338.2-nonroot-r2"
    sandbox.seed_container("r3dlex-linux-x64-5", running=True, with_volume=True)
    sandbox.seed_container("r3dlex-linux-x64-6", running=True, with_volume=True)

    result = sandbox.run("--recreate", IMAGE_TAG=new_image)

    assert result.returncode == 0, result.stderr
    assert sandbox.removed_containers() == ["r3dlex-linux-x64-5", "r3dlex-linux-x64-6"]
    for name in ("r3dlex-linux-x64-5", "r3dlex-linux-x64-6"):
        assert sandbox.container_exists(name)
        assert sandbox.volume_registered(name)
        assert sandbox.container_image(name) == new_image


def test_custom_colima_service_updated_atomically_with_daemon_reload(
    sandbox: ProvisionSandbox,
) -> None:
    unit_dir = sandbox.home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    unit_file = unit_dir / "colima.service"
    unit_file.write_text("[Unit]\nDescription=Legacy hand-written unit\n")

    first = sandbox.run(RUNNER_COUNT="0")

    assert first.returncode == 0, first.stderr
    assert f"updated existing {unit_file}" in first.stdout
    assert f"ExecStart={sandbox.bin_dir / 'colima'} start\n" in unit_file.read_text()
    assert (unit_file.stat().st_mode & 0o777) == 0o644
    assert list(unit_dir.glob(".colima.service.*")) == []
    assert [c.args for c in sandbox.calls("systemctl")] == [
        ["--user", "daemon-reload"],
        ["--user", "enable", "--now", "colima.service"],
    ]

    sandbox.reset_calls()
    second = sandbox.run(RUNNER_COUNT="0")

    assert second.returncode == 0, second.stderr
    assert "updated existing" not in second.stdout
    assert "wrote fresh" not in second.stdout
    assert [c.args for c in sandbox.calls("systemctl")] == [
        ["--user", "enable", "--now", "colima.service"],
    ]


@pytest.mark.parametrize("bad_arg", ["--unexpected", "-x", "extra"])
def test_unknown_cli_arg_rejected(sandbox: ProvisionSandbox, bad_arg: str) -> None:
    result = sandbox.run(bad_arg, RUNNER_START_INDEX=None)

    assert result.returncode != 0
    assert "usage: provision-colima-ci.sh [--recreate]" in result.stderr
    assert f"unknown argument: {bad_arg}" in result.stderr
    assert sandbox.calls() == []


def test_invalid_recreate_containers_env_rejected(sandbox: ProvisionSandbox) -> None:
    result = sandbox.run(RECREATE_CONTAINERS="yes")

    assert result.returncode != 0
    assert "RECREATE_CONTAINERS must be 0 or 1" in result.stderr
    assert sandbox.calls() == []


@pytest.mark.parametrize("arch", ["aarch64", "arm64"])
def test_non_x86_64_host_rejected(sandbox: ProvisionSandbox, arch: str) -> None:
    result = sandbox.run(STUB_ARCH=arch)

    assert result.returncode != 0
    assert f"unsupported host architecture '{arch}'" in result.stderr
    assert sandbox.calls() == []


def test_root_execution_rejected(sandbox: ProvisionSandbox) -> None:
    result = sandbox.run(STUB_UID="0")

    assert result.returncode != 0
    assert "run as a normal user, not root" in result.stderr
    assert sandbox.calls() == []


def test_zero_runner_token_leakage_in_argv_env_and_output(sandbox: ProvisionSandbox) -> None:
    sandbox.seed_container("r3dlex-linux-x64-5", running=True, with_volume=False)

    result = sandbox.run("--recreate", RUNNER_TOKEN=TOKEN)

    assert result.returncode == 0, result.stderr
    assert TOKEN not in result.stdout
    assert TOKEN not in result.stderr
    all_calls = sandbox.calls()
    assert len(all_calls) > 0
    for call in all_calls:
        assert call.token_env == "unset", call
        for arg in call.args:
            assert TOKEN not in arg, call
        if "--register-only" not in call.args:
            assert call.stdin is None or TOKEN not in call.stdin, call


def _run_profile(
    sandbox: ProvisionSandbox,
    *cli_args: str,
    profile: str = "base",
    **env: str | None,
) -> subprocess.CompletedProcess[str]:
    options: dict[str, str | None] = {
        "PROFILE": profile,
        "RUNNER_TOKEN": TOKEN,
        "GITHUB_ORG": "example-org",
        "RUNNER_NAME_PREFIX": "ci-",
        "RUNNER_COUNT": "1",
    }
    options.update(env)
    return sandbox.run(*cli_args, **options)


def _profile_image(
    profile: str, *, registry: str = "ghcr.io", namespace: str = "example-org"
) -> str:
    version = (PROFILES_ROOT / profile / "VERSION").read_text().strip()
    return f"{registry}/{namespace}/ci-{profile}:v{version}"


def _run_calls(sandbox: ProvisionSandbox) -> list[Call]:
    return [call for call in sandbox.calls("docker") if call.args[:1] == ["run"]]


@pytest.mark.parametrize("profile", PROFILES)
def test_profile_derives_versioned_image_label_and_immutable_digest(
    sandbox: ProvisionSandbox, profile: str
) -> None:
    result = _run_profile(sandbox, profile=profile)

    assert result.returncode == 0, result.stderr
    image = _profile_image(profile)
    repo = image.rsplit(":", 1)[0]
    immutable_ref = f"{repo}@{IMAGE_DIGEST}"
    assert sandbox.container_image("ci-5") == immutable_ref

    calls = sandbox.calls("docker")
    call_args = [call.args for call in calls]
    assert ["pull", "--platform", "linux/amd64", image] in call_args
    assert not any(args[:1] == ["build"] for args in call_args)
    assert not any(args[0] in {"rm", "update"} for args in call_args)
    assert len([args for args in call_args if args[:2] == ["image", "inspect"]]) == 5

    run_calls = _run_calls(sandbox)
    assert len(run_calls) == 2
    for call in run_calls:
        assert immutable_ref in call.args
        assert image not in call.args
        assert call.args[call.args.index("--platform") + 1] == "linux/amd64"
    registrations = [call for call in run_calls if "--register-only" in call.args]
    assert len(registrations) == 1
    assert f"RUNNER_LABELS=ci-image-{profile}" in registrations[0].args
    assert registrations[0].stdin == f"{TOKEN}\n"
    assert TOKEN not in result.stdout + result.stderr


def test_profile_honors_registry_and_namespace_overrides(sandbox: ProvisionSandbox) -> None:
    result = _run_profile(
        sandbox,
        REGISTRY="registry.example",
        NAMESPACE="custom-ns",
        GITHUB_ORG="registration-org",
    )

    assert result.returncode == 0, result.stderr
    image = _profile_image("base", registry="registry.example", namespace="custom-ns")
    repo = image.rsplit(":", 1)[0]
    assert sandbox.container_image("ci-5") == f"{repo}@{IMAGE_DIGEST}"
    registration = next(call for call in _run_calls(sandbox) if "--register-only" in call.args)
    assert "RUNNER_URL=https://github.com/registration-org" in registration.args


def test_profile_accepts_numeric_non_root_image_user(sandbox: ProvisionSandbox) -> None:
    result = _run_profile(sandbox, STUB_IMAGE_USER="1001")

    assert result.returncode == 0, result.stderr
    assert sandbox.container_exists("ci-5")


@pytest.mark.parametrize("profile", ["", "unknown", "latest", "base,python"])
def test_unknown_profile_fails_before_colima_or_docker(
    sandbox: ProvisionSandbox, profile: str
) -> None:
    result = sandbox.run(PROFILE=profile, RUNNER_TOKEN=TOKEN)

    assert result.returncode != 0
    assert "PROFILE must be one of base, node-deno, python, rust-go" in result.stderr
    assert sandbox.calls("colima") == []
    assert sandbox.calls("docker") == []


@pytest.mark.parametrize("override", ["IMAGE_TAG", "RUNNER_LABELS"])
@pytest.mark.parametrize("value", ["custom", ""])
def test_profile_rejects_independent_image_and_label_overrides(
    sandbox: ProvisionSandbox, override: str, value: str
) -> None:
    result = sandbox.run(PROFILE="base", RUNNER_TOKEN=TOKEN, **{override: value})

    assert result.returncode != 0
    assert f"{override} cannot be set when PROFILE is set" in result.stderr
    assert sandbox.calls("colima") == []
    assert sandbox.calls("docker") == []


def test_unset_profile_preserves_legacy_build_image_and_labels(
    sandbox: ProvisionSandbox,
) -> None:
    result = sandbox.run(
        RUNNER_TOKEN=TOKEN,
        RUNNER_NAME_PREFIX="ci-",
        RUNNER_COUNT="1",
    )

    assert result.returncode == 0, result.stderr
    legacy_image = "github-runner-linux-x64:2.338.2-nonroot"
    assert sandbox.container_image("ci-5") == legacy_image

    call_args = [call.args for call in sandbox.calls("docker")]
    assert ["build", "-t", legacy_image, str(SCRIPT.parent / "colima-ci")] in call_args
    assert not any(args[:1] == ["pull"] for args in call_args)
    registrations = [call for call in sandbox.calls("docker") if "--register-only" in call.args]
    assert len(registrations) == 1
    assert "RUNNER_LABELS=ubuntu-latest" in registrations[0].args


@pytest.mark.parametrize("cli_args", [(), ("--recreate",)])
@pytest.mark.parametrize("with_volume", [False, True])
def test_profile_existing_container_is_refused_without_any_mutation(
    sandbox: ProvisionSandbox, cli_args: tuple[str, ...], with_volume: bool
) -> None:
    sandbox.seed_container("ci-5", running=True, with_volume=with_volume)

    result = _run_profile(sandbox, *cli_args)

    assert result.returncode != 0
    assert "existing container: ci-5" in result.stderr
    assert "idle node" in result.stderr
    assert "separately reviewed migration" in result.stderr
    assert "docker rm -f ci-5" in result.stderr
    _assert_no_docker_writes(sandbox)
    assert sandbox.removed_containers() == []
    assert sandbox.container_image("ci-5") == "old-image:root-leaking"


@pytest.mark.parametrize("cli_args", [(), ("--recreate",)])
@pytest.mark.parametrize("registered", [False, True])
def test_profile_existing_volume_is_refused_even_when_unregistered(
    sandbox: ProvisionSandbox, cli_args: tuple[str, ...], registered: bool
) -> None:
    sandbox.seed_volume("ci-5", registered=registered)

    result = _run_profile(sandbox, *cli_args)

    assert result.returncode != 0
    assert "existing state volume: ci-5-runner" in result.stderr
    assert "docker volume rm ci-5-runner" in result.stderr
    assert "separately reviewed migration" in result.stderr
    _assert_no_docker_writes(sandbox)
    assert not sandbox.container_exists("ci-5")
    volume = sandbox.state_dir / "volumes" / "ci-5-runner"
    assert volume.is_dir()
    assert (volume / ".runner").exists() is registered


def test_profile_checks_all_targets_before_creating_the_first(
    sandbox: ProvisionSandbox,
) -> None:
    sandbox.seed_volume("ci-6", registered=False)

    result = _run_profile(sandbox, RUNNER_COUNT="2")

    assert result.returncode != 0
    assert "existing state volume: ci-6-runner" in result.stderr
    _assert_no_docker_writes(sandbox)
    assert not sandbox.container_exists("ci-5")
    assert not (sandbox.state_dir / "volumes" / "ci-5-runner").exists()


@pytest.mark.parametrize(
    "error",
    [
        "Error response from daemon: permission denied",
        "Error response from daemon: temporary transport failure",
        "Error response from daemon: permission denied: no such volume",
        "not found",
        "",
    ],
)
def test_profile_volume_inspection_errors_fail_closed(
    sandbox: ProvisionSandbox, error: str
) -> None:
    result = _run_profile(sandbox, STUB_VOLUME_INSPECT_ERROR=error)

    assert result.returncode != 0
    assert "could not confirm state volume ci-5-runner is absent" in result.stderr
    _assert_no_docker_writes(sandbox)
    assert not sandbox.container_exists("ci-5")


def test_profile_unexpected_volume_status_fails_even_with_not_found_text(
    sandbox: ProvisionSandbox,
) -> None:
    result = _run_profile(
        sandbox,
        STUB_VOLUME_INSPECT_ERROR="Error response from daemon: no such volume: ci-5-runner",
        STUB_VOLUME_INSPECT_STATUS="2",
    )

    assert result.returncode != 0
    assert "docker volume inspect exited 2" in result.stderr
    _assert_no_docker_writes(sandbox)
    assert not sandbox.container_exists("ci-5")


@pytest.mark.parametrize(
    "not_found_output",
    [
        'Error response from daemon: volume name "ci-5-runner" not found',
        "Error response from daemon: no such volume: ci-5-runner",
        "Error response from daemon: get ci-5-runner: no such volume",
    ],
)
def test_profile_accepts_recognized_volume_not_found_responses(
    sandbox: ProvisionSandbox, not_found_output: str
) -> None:
    result = _run_profile(sandbox, STUB_VOLUME_NOT_FOUND_OUTPUT=not_found_output)

    assert result.returncode == 0, result.stderr
    assert sandbox.container_exists("ci-5")


def test_profile_requires_token_before_pull_or_creation(sandbox: ProvisionSandbox) -> None:
    result = _run_profile(sandbox, RUNNER_TOKEN=None)

    assert result.returncode != 0
    assert "RUNNER_TOKEN is required for PROFILE=base" in result.stderr
    _assert_no_docker_writes(sandbox)
    assert not sandbox.container_exists("ci-5")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"STUB_IMAGE_USER": "root"}, "Config.User"),
        ({"STUB_IMAGE_ENV": "CI_IMAGE_PROFILE=python"}, "unexpected environment entry"),
        ({"STUB_IMAGE_ENV": "PATH=/usr/bin"}, "exactly one CI_IMAGE_PROFILE=base"),
        (
            {"STUB_IMAGE_ENV": "CI_IMAGE_PROFILE=base\nCI_IMAGE_PROFILE=base"},
            "exactly one CI_IMAGE_PROFILE=base",
        ),
        ({"STUB_IMAGE_VERSION": "v9.9.9"}, "org.opencontainers.image.version"),
        ({"STUB_IMAGE_ARCH": "arm64"}, "platform"),
        ({"STUB_IMAGE_OS": "darwin"}, "platform"),
        ({"STUB_IMAGE_REPO_DIGESTS": ""}, "matching RepoDigests"),
        (
            {"STUB_IMAGE_REPO_DIGESTS": f"ghcr.io/other/ci-base@{IMAGE_DIGEST}"},
            "matching RepoDigests",
        ),
        (
            {"STUB_IMAGE_REPO_DIGESTS": "ghcr.io/example-org/ci-base@sha256:bad"},
            "invalid RepoDigests digest",
        ),
        ({"STUB_IMAGE_INSPECT_ERROR": "permission denied"}, "could not inspect pulled image"),
    ],
)
def test_profile_rejects_invalid_pulled_artifact_before_creation(
    sandbox: ProvisionSandbox, overrides: dict[str, str], message: str
) -> None:
    result = _run_profile(sandbox, **overrides)

    assert result.returncode != 0
    assert message in result.stderr
    _assert_no_docker_writes(sandbox, pull_allowed=True)
    assert not sandbox.container_exists("ci-5")


def test_profile_pull_failure_is_fail_closed(sandbox: ProvisionSandbox) -> None:
    result = _run_profile(sandbox, STUB_PULL_ERROR="daemon unavailable")

    assert result.returncode != 0
    assert "docker pull failed" in result.stderr
    _assert_no_docker_writes(sandbox, pull_allowed=True)
    assert not sandbox.container_exists("ci-5")


def test_profile_zero_targets_needs_no_token_and_creates_nothing(sandbox: ProvisionSandbox) -> None:
    result = _run_profile(sandbox, RUNNER_COUNT="0", RUNNER_TOKEN=None)

    assert result.returncode == 0, result.stderr
    _assert_no_docker_writes(sandbox, pull_allowed=True)
    assert not sandbox.container_exists("ci-5")
    assert not (sandbox.state_dir / "volumes" / "ci-5-runner").exists()
