"""Verify that a self-hosted runner executes non-root and enforces POSIX modes.

A runner running as effective UID 0 (or inside a container that keeps
``CAP_DAC_OVERRIDE``) silently bypasses ``chmod(0o000)`` / ``0o555``
restrictions, breaking every test suite that verifies ``EACCES`` handling
while ordinary writability and tooling probes still look green.

Usage:
    python3 tools/check_runner_isolation.py [--temp-dir DIR]

Standard library only; compatible with Python 3.9+ (the macOS fleet ships
Python 3.9.6).

Exit codes:
    0  runner is non-root, RUNNER_ALLOW_RUNASROOT is unset/empty, and a
       chmod 0o000 probe file refuses reads with PermissionError
    1  at least one isolation invariant failed
    2  the probe could not be executed (e.g. missing/unwritable temp dir)
"""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path
from typing import Callable, Mapping, Sequence


def check_non_root_uid(
    geteuid: Callable[[], int] | None = None,
) -> tuple[int | None, str | None]:
    """Return ``(uid, error_message)``; fails when effective UID is 0."""
    uid_fn = geteuid if geteuid is not None else getattr(os, "geteuid", None)
    if uid_fn is None:
        return None, None
    uid = uid_fn()
    if uid == 0:
        return (
            uid,
            "runner is executing as root (euid=0); jobs bypass POSIX permission checks",
        )
    return uid, None


def check_run_as_root_env(env: Mapping[str, str] | None = None) -> str | None:
    """Return an error message if ``RUNNER_ALLOW_RUNASROOT`` is non-empty.

    Upstream ``actions/runner`` checks ``[ -z "$RUNNER_ALLOW_RUNASROOT" ]``,
    so any non-empty value (including ``"0"``, ``"false"``, or whitespace)
    disarms its built-in root guard.
    """
    source = os.environ if env is None else env
    raw = source.get("RUNNER_ALLOW_RUNASROOT", "")
    if raw != "":
        return (
            f"RUNNER_ALLOW_RUNASROOT is set ({raw!r}); actions/runner treats any "
            "non-empty value as enabling root — unset it and run as a non-root user"
        )
    return None


def check_chmod_enforced(
    temp_dir: Path,
    *,
    read_file: Callable[[Path], str] | None = None,
) -> str | None:
    """Create a 0o000 probe file and verify reading it fails with PermissionError."""
    if os.name != "posix":
        return None
    if not temp_dir.is_dir():
        raise OSError(f"temp directory does not exist: {temp_dir}")

    reader = read_file if read_file is not None else (lambda p: p.read_text(encoding="utf-8"))
    probe_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=temp_dir,
            prefix="runner-isolation-probe-",
            delete=False,
        ) as handle:
            probe_path = Path(handle.name)
            handle.write("probe\n")

        os.chmod(probe_path, 0o000)
        try:
            reader(probe_path)
        except PermissionError:
            return None
        return (
            "chmod 0o000 probe file remained readable; process bypasses POSIX "
            "permissions (running as root or holding CAP_DAC_OVERRIDE)"
        )
    finally:
        if probe_path is not None:
            try:
                os.chmod(probe_path, 0o600)
            except OSError:
                pass
            try:
                probe_path.unlink()
            except OSError:
                pass


def run_checks(
    temp_dir: Path,
    *,
    env: Mapping[str, str] | None = None,
    geteuid: Callable[[], int] | None = None,
    read_file: Callable[[Path], str] | None = None,
) -> tuple[int, int | None, list[str]]:
    """Run all isolation checks and return ``(exit_code, uid, errors)``."""
    errors: list[str] = []
    uid, uid_err = check_non_root_uid(geteuid=geteuid)
    if uid_err is not None:
        errors.append(uid_err)

    env_err = check_run_as_root_env(env=env)
    if env_err is not None:
        errors.append(env_err)

    try:
        chmod_err = check_chmod_enforced(temp_dir, read_file=read_file)
    except OSError as exc:
        errors.append(f"could not run POSIX permission probe in {temp_dir}: {exc}")
        return 2, uid, errors

    if chmod_err is not None:
        errors.append(chmod_err)

    return (1 if errors else 0), uid, errors


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify that a self-hosted runner executes non-root and enforces POSIX modes."
    )
    parser.add_argument(
        "--temp-dir",
        default=os.environ.get("RUNNER_TEMP") or tempfile.gettempdir(),
        help="Directory for the temporary chmod 0o000 probe (default: RUNNER_TEMP or system temp)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    temp_dir = Path(args.temp_dir)
    code, uid, errors = run_checks(temp_dir)
    if code == 0:
        uid_label = "n/a" if uid is None else str(uid)
        print(
            f"Runner isolation OK (euid={uid_label}, RUNNER_ALLOW_RUNASROOT unset/empty, "
            f"chmod 0o000 refused with EACCES in {temp_dir})."
        )
        return 0
    for error in errors:
        print(f"::error::{error}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
