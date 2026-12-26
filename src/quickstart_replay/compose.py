"""Isolate Docker Compose projects per run and clean up their labeled resources."""

import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

PROJECT_PREFIX = "quickstart-replay-"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
CLEANUP_PENDING = "pending"
CLEANUP_COMPLETE = "complete"
CLEANUP_INCOMPLETE = "incomplete"
CLEANUP_DOWN_TIMEOUT = 30.0
CLEANUP_INSPECT_TIMEOUT = 15.0
TERMINATE_GRACE_SECONDS = 2.0
POLL_INTERVAL = 0.05
REAP_TIMEOUT = 5.0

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


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate_process_tree(process: subprocess.Popen[bytes], grace_seconds: float = TERMINATE_GRACE_SECONDS) -> None:
    """Terminate a process and its entire POSIX process group (or Windows child) with bounded waits."""
    if os.name == "posix":
        pgid = process.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

        grace_deadline = time.monotonic() + grace_seconds
        while True:
            remaining = grace_deadline - time.monotonic()
            if process.poll() is None:
                if remaining <= 0:
                    break
                try:
                    process.wait(timeout=min(POLL_INTERVAL, remaining))
                except subprocess.TimeoutExpired:
                    continue
            if not _process_group_exists(pgid):
                break
            if remaining <= 0:
                break
            time.sleep(min(POLL_INTERVAL, remaining))

        if process.poll() is None or _process_group_exists(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if process.poll() is None:
            try:
                process.wait(timeout=REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
        return

    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass


class ProcessStartError(OSError):
    """Raised when subprocess.Popen itself fails to start the command."""


def run_process_group(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    *,
    output_limit: int | None = None,
    stop_event: threading.Event | None = None,
    grace_seconds: float = TERMINATE_GRACE_SECONDS,
    popen: Callable[..., subprocess.Popen[bytes]] | None = None,
    temp_file: Callable[..., object] | None = None,
    allow_devnull_fallback: bool = False,
    capture_errors: list[str] | None = None,
) -> tuple[int | None, bytes, bytes, bool, bool]:
    """Run a command in a new session/group with file-backed output and bounded termination."""
    actual_popen = subprocess.Popen if popen is None else popen
    actual_temp_file = TemporaryFile if temp_file is None else temp_file
    started = time.monotonic()
    deadline = started + timeout
    popen_kwargs: dict[str, object] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    elif os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    with ExitStack() as stack:
        stdout_file = None
        stderr_file = None
        try:
            stdout_file = stack.enter_context(actual_temp_file())
            stderr_file = stack.enter_context(actual_temp_file())
        except OSError as error:
            if not allow_devnull_fallback:
                raise
            stack.close()
            stdout_file = None
            stderr_file = None
            if capture_errors is not None:
                capture_errors.append(f"could not capture command output (discarded): {error}")

        popen_kwargs["stdout"] = subprocess.DEVNULL if stdout_file is None else stdout_file
        popen_kwargs["stderr"] = subprocess.DEVNULL if stderr_file is None else stderr_file
        try:
            process = actual_popen(argv, **popen_kwargs)
        except OSError as error:
            raise ProcessStartError(error.errno, error.strerror or str(error), error.filename) from error

        interrupted = False
        timed_out = False
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    interrupted = True
                    terminate_process_tree(process, grace_seconds)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if process.poll() is not None:
                        break
                    timed_out = True
                    terminate_process_tree(process, grace_seconds)
                    break
                try:
                    process.wait(timeout=min(POLL_INTERVAL, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except KeyboardInterrupt:
            interrupted = True
            terminate_process_tree(process, grace_seconds)

        read_size = -1 if output_limit is None else output_limit + 1
        if stdout_file is None:
            stdout_bytes = b""
        else:
            stdout_file.seek(0)
            stdout_bytes = stdout_file.read(read_size)
        if stderr_file is None:
            stderr_bytes = b""
        else:
            stderr_file.seek(0)
            stderr_bytes = stderr_file.read(read_size)

    return process.returncode, stdout_bytes, stderr_bytes, timed_out, interrupted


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
    remaining = empty_remaining()
    inspect_errors: list[str] = []
    unexpected_failure = False

    try:
        with _cleanup_workdir(checkout, errors, remaining) as workdir:
            down_error, benign_no_config, down_capture_errors = _run_compose_down(project, workdir, env, down_timeout)
            errors.extend(down_capture_errors)
            if down_error is not None and not benign_no_config:
                errors.append(down_error)

            inspected, inspect_errors = _inspect_remaining(project, workdir, env, inspect_timeout)
            remaining.update(inspected)

            if has_remaining(remaining):
                retry_error, retry_benign, retry_capture_errors = _run_compose_down(
                    project, workdir, env, down_timeout,
                )
                errors.extend(retry_capture_errors)
                if retry_error is not None and not retry_benign:
                    errors.append(retry_error)
                inspected, inspect_errors = _inspect_remaining(project, workdir, env, inspect_timeout)
                remaining.update(inspected)

            errors.extend(inspect_errors)
    except Exception as error:
        unexpected_failure = True
        errors.append(f"unexpected cleanup error: {error}")

    incomplete = has_remaining(remaining) or bool(inspect_errors) or unexpected_failure
    return CleanupResult(
        status=CLEANUP_INCOMPLETE if incomplete else CLEANUP_COMPLETE,
        project=project,
        remaining=remaining,
        errors=errors,
    )


@contextmanager
def _cleanup_workdir(
    checkout: Path | None,
    errors: list[str],
    remaining: dict[str, list[str]],
) -> Iterator[Path]:
    try:
        temporary = TemporaryDirectory(prefix="quickstart-replay-cleanup-")
    except Exception as error:
        errors.append(f"could not create cleanup directory: {error}")
        yield _fallback_cleanup_dir(checkout)
        return

    empty_dir = Path(temporary.name)
    try:
        yield empty_dir
    finally:
        try:
            temporary.cleanup()
        except Exception as error:
            errors.append(f"could not remove cleanup directory {empty_dir}: {error}")
            remaining.setdefault("cleanup_dir", []).append(str(empty_dir))


def _fallback_cleanup_dir(checkout: Path | None) -> Path:
    excluded: Path | None = None
    if checkout is not None:
        try:
            excluded = checkout.resolve()
        except OSError:
            excluded = checkout

    candidate_factories = (
        lambda: Path(tempfile.gettempdir()),
        lambda: Path(os.path.abspath(os.sep)),
        Path.cwd,
    )
    for factory in candidate_factories:
        try:
            candidate = factory()
            if not candidate.is_dir():
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if excluded is not None and (resolved == excluded or excluded in resolved.parents):
            continue
        return candidate
    return Path(os.path.abspath(os.sep))


def _run_compose_down(
    project: str,
    workdir: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[str | None, bool, list[str]]:
    argv = ["docker", "compose", "-p", project, "down", "--volumes", "--rmi", "local", "--timeout", "10"]
    try:
        completed = _run_isolated(argv, workdir, env, timeout)
    except subprocess.TimeoutExpired as error:
        capture_errors = list(getattr(error, "capture_errors", ()))
        return f"docker compose down timed out after {timeout} seconds", False, capture_errors
    except Exception as error:
        capture_errors = list(getattr(error, "capture_errors", ()))
        return f"could not run docker compose down: {error}", False, capture_errors

    capture_errors = list(getattr(completed, "capture_errors", ()))
    if completed.returncode == 0:
        return None, False, capture_errors

    detail = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
    if "no configuration file provided" in detail.lower():
        return detail, True, capture_errors
    return f"docker compose down failed (exit {completed.returncode}): {detail or 'no details'}", False, capture_errors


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
        except Exception as error:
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
    is_down = argv[:2] == ["docker", "compose"] and "down" in argv
    capture_errors: list[str] = []
    returncode, stdout, stderr, timed_out, _ = run_process_group(
        argv,
        workdir,
        env,
        timeout,
        grace_seconds=TERMINATE_GRACE_SECONDS,
        allow_devnull_fallback=is_down,
        capture_errors=capture_errors if is_down else None,
    )
    if timed_out:
        error = subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr)
        error.capture_errors = capture_errors
        raise error
    completed = subprocess.CompletedProcess(argv, returncode if returncode is not None else 1, stdout, stderr)
    completed.capture_errors = capture_errors
    return completed
