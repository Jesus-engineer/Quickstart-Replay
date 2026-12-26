"""Isolate Docker Compose projects per run and clean up their labeled resources."""

import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT_PREFIX = "quickstart-replay-"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
CLEANUP_PENDING = "pending"
CLEANUP_COMPLETE = "complete"
CLEANUP_INCOMPLETE = "incomplete"
CLEANUP_DOWN_TIMEOUT = 30.0
CLEANUP_INSPECT_TIMEOUT = 15.0

RESOURCE_QUERIES = (
    ("containers", ("docker", "ps", "-a", "-q")),
    ("networks", ("docker", "network", "ls", "-q")),
    ("volumes", ("docker", "volume", "ls", "-q")),
    ("images", ("docker", "image", "ls", "-q")),
)


@dataclass
class CleanupResult:
    status: str
    project: str
    remaining: dict[str, list[str]]
    errors: list[str]


def compose_project_name(run_id: str) -> str:
    return f"{PROJECT_PREFIX}{run_id}"


def empty_remaining() -> dict[str, list[str]]:
    return {
        "containers": [],
        "networks": [],
        "volumes": [],
        "images": [],
        "checkout": [],
    }


def pending_cleanup(project: str) -> CleanupResult:
    return CleanupResult(
        status=CLEANUP_PENDING,
        project=project,
        remaining=empty_remaining(),
        errors=[],
    )


def is_compose_up(argv: list[str]) -> bool:
    return len(argv) >= 3 and argv[:3] == ["docker", "compose", "up"]


def recovery_command(project: str) -> str:
    return f"docker compose -p {project} down --volumes --rmi local --timeout 10"


def has_remaining(remaining: dict[str, list[str]]) -> bool:
    return any(bool(items) for items in remaining.values())


def cleanup_compose_project(
    project: str,
    env: dict[str, str],
    *,
    run_down: bool,
    down_timeout: float = CLEANUP_DOWN_TIMEOUT,
    inspect_timeout: float = CLEANUP_INSPECT_TIMEOUT,
    checkout: Path | None = None,
) -> CleanupResult:
    """Tear down and verify Docker Compose resources labeled for this run's project."""
    if not run_down:
        return CleanupResult(
            status=CLEANUP_COMPLETE,
            project=project,
            remaining=empty_remaining(),
            errors=[],
        )

    errors: list[str] = []
    with _cleanup_workdir(checkout, errors) as workdir:
        down_error, benign_no_config = _run_compose_down(project, workdir, env, down_timeout)
        if down_error is not None and not benign_no_config:
            errors.append(down_error)

        remaining, inspect_errors = _inspect_remaining(project, workdir, env, inspect_timeout)

        if has_remaining(remaining):
            retry_error, retry_benign = _run_compose_down(project, workdir, env, down_timeout)
            if retry_error is not None and not retry_benign:
                errors.append(retry_error)
            remaining, inspect_errors = _inspect_remaining(project, workdir, env, inspect_timeout)

        errors.extend(inspect_errors)

    incomplete = has_remaining(remaining) or bool(inspect_errors)
    return CleanupResult(
        status=CLEANUP_INCOMPLETE if incomplete else CLEANUP_COMPLETE,
        project=project,
        remaining=remaining,
        errors=errors,
    )


@contextmanager
def _cleanup_workdir(checkout: Path | None, errors: list[str]) -> Iterator[Path]:
    try:
        temporary = TemporaryDirectory(prefix="quickstart-replay-cleanup-")
    except OSError as error:
        errors.append(f"could not create cleanup directory: {error}")
        yield _fallback_cleanup_dir(checkout)
        return

    with temporary as empty_dir:
        yield Path(empty_dir)


def _fallback_cleanup_dir(checkout: Path | None) -> Path:
    excluded = checkout.resolve() if checkout is not None else None
    candidates = [
        Path(tempfile.gettempdir()),
        Path(os.path.abspath(os.sep)),
        Path.cwd(),
    ]
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        resolved = candidate.resolve()
        if excluded is not None and (resolved == excluded or excluded in resolved.parents):
            continue
        return candidate
    return Path(os.path.abspath(os.sep))


def _run_compose_down(
    project: str,
    workdir: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[str | None, bool]:
    argv = ["docker", "compose", "-p", project, "down", "--volumes", "--rmi", "local", "--timeout", "10"]
    try:
        completed = _run_isolated(argv, workdir, env, timeout)
    except subprocess.TimeoutExpired:
        return f"docker compose down timed out after {timeout} seconds", False
    except OSError as error:
        return f"could not run docker compose down: {error}", False

    if completed.returncode == 0:
        return None, False

    detail = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
    if "no configuration file provided" in detail.lower():
        return detail, True
    return f"docker compose down failed (exit {completed.returncode}): {detail or 'no details'}", False


def _inspect_remaining(
    project: str,
    workdir: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[dict[str, list[str]], list[str]]:
    remaining = empty_remaining()
    errors: list[str] = []
    label_filter = f"label={COMPOSE_PROJECT_LABEL}={project}"

    for kind, base_argv in RESOURCE_QUERIES:
        argv = [*base_argv, "--filter", label_filter]
        try:
            completed = _run_isolated(argv, workdir, env, timeout)
        except subprocess.TimeoutExpired:
            errors.append(f"inspecting {kind} timed out after {timeout} seconds")
            continue
        except OSError as error:
            errors.append(f"could not inspect {kind}: {error}")
            continue

        if completed.returncode != 0:
            detail = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
            errors.append(f"inspecting {kind} failed (exit {completed.returncode}): {detail or 'no details'}")
            continue

        stdout = (completed.stdout or b"").decode("utf-8", errors="replace")
        seen: list[str] = []
        for line in stdout.splitlines():
            item = line.strip()
            if item and item not in seen:
                seen.append(item)
        remaining[kind] = seen

    return remaining, errors


def _run_isolated(
    argv: list[str],
    workdir: Path,
    env: dict[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[bytes]:
    extra: dict[str, object] = {}
    if os.name == "posix":
        extra["start_new_session"] = True
    elif os.name == "nt":
        extra["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.run(
        argv,
        cwd=workdir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=timeout,
        **extra,
    )
