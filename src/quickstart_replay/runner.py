"""Validate an execution plan in a temporary checkout, then run its approved steps."""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from .compose import (
    COMPOSE_PROJECT_LABEL,
    CleanupResult,
    POLL_INTERVAL,
    ProcessStartError,
    REAP_TIMEOUT,
    TERMINATE_GRACE_SECONDS,
    compose_project_name,
    is_compose_up,
    pending_cleanup,
    run_process_group,
)
from .compose_policy import ComposePolicyError, ExistingDockerResources, evaluate_compose_policy
from .plan import Plan, PlanBlocked, Step, build_plan, run_git

PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "BLOCKED"
ERROR = "ERROR"
PENDING = "PENDING"
EXIT_CODE = "exit_code"
TIMEOUT = "timeout"
RUN_TIMEOUT = "run_timeout"
START_ERROR = "start_error"
INTERRUPTED = "interrupted"
INTERNAL_ERROR = "internal_error"
COMPOSE_POLICY = "compose_policy"
COMPOSE_CONFIG = "compose_config"
DEFAULT_STEP_TIMEOUT = 300
DEFAULT_RUN_TIMEOUT = 600
OUTPUT_LIMIT = 64 * 1024
COMPOSE_CONFIG_LIMIT = 8 * 1024 * 1024

HANDLED_SIGNALS = tuple(
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGHUP")
    if hasattr(signal, name)
)


@dataclass
class StepResult:
    step: str
    line: int
    argv: list[str]
    cwd: str
    status: str
    exit_code: int | None = None
    cause: str | None = None
    expected_status: int | None = None
    elapsed_seconds: float = 0.0
    stdout: str = ""
    stderr: str = ""
    output_truncated: bool = False


@dataclass
class RunResult:
    schema_version: int
    run_id: str
    compose_project: str
    status: str
    commit: str
    readme: str
    readme_sha256: str
    profile: str
    steps: list[StepResult]
    first_failure: dict[str, object] | None
    cleanup: CleanupResult
    interrupted: bool = False


class RunInterrupted(Exception):
    """Raised when a termination signal arrives during preflight."""


class SignalController:
    """Capture termination signals during preflight/execution and ignore them during cleanup."""

    def __init__(self) -> None:
        self.interrupted = threading.Event()
        self.signal_number: int | None = None
        self._phase = "preflight"
        self._previous: dict[int, object] = {}

    def enter_execution(self) -> None:
        self._phase = "execution"

    def enter_cleanup(self) -> bool:
        """Transition atomically to cleanup and return whether a signal arrived before cleanup."""
        self._phase = "cleanup"
        return self.interrupted.is_set()

    def _handle(self, signum: int, _frame: object) -> None:
        if self._phase == "cleanup":
            return
        if self.signal_number is None:
            self.signal_number = signum
        self.interrupted.set()
        if self._phase == "preflight":
            self._phase = "cleanup"
            raise RunInterrupted(signum)

    def __enter__(self) -> "SignalController":
        for sig in HANDLED_SIGNALS:
            self._previous[sig] = signal.getsignal(sig)
            signal.signal(sig, self._handle)
        return self

    def __exit__(self, *_exc: object) -> None:
        for sig, previous in self._previous.items():
            signal.signal(sig, previous)
        self._previous.clear()


def new_run_id() -> str:
    return uuid.uuid4().hex


def attempted_compose_up(result: RunResult) -> bool:
    for step in result.steps:
        if not is_compose_up(step.argv):
            continue
        if step.status in {PENDING, BLOCKED}:
            continue
        if step.cause == COMPOSE_CONFIG:
            continue
        if step.cause == RUN_TIMEOUT and step.elapsed_seconds == 0.0:
            continue
        return True
    return False


def execute_plan(
    checkout: Path,
    plan: Plan,
    *,
    step_timeout: float = DEFAULT_STEP_TIMEOUT,
    run_timeout: float = DEFAULT_RUN_TIMEOUT,
    run_id: str | None = None,
    compose_project: str | None = None,
    stop_event: threading.Event | None = None,
) -> RunResult:
    """Run the planned commands in source order and stop at the first failure or interruption."""
    if step_timeout <= 0 or run_timeout <= 0:
        raise ValueError("timeouts must be positive numbers of seconds")

    actual_run_id = run_id or new_run_id()
    project = compose_project or compose_project_name(actual_run_id)
    env = _tool_environment() | {"COMPOSE_PROJECT_NAME": project}
    deadline = time.monotonic() + run_timeout
    cwd = "."
    results: list[StepResult] = []
    index = 0
    for index, step in enumerate(plan.steps, 1):
        result = StepResult(f"{index:02d}", step.line, step.argv, cwd, PENDING, expected_status=step.expected_status)
        results.append(result)
        if stop_event is not None and stop_event.is_set():
            result.status, result.cause = ERROR, INTERRUPTED
            if step.argv[0] == "cd":
                cwd = _change_directory(cwd, step.argv[1])
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result.status, result.cause = FAIL, RUN_TIMEOUT
            if step.argv[0] == "cd":
                cwd = _change_directory(cwd, step.argv[1])
            break
        if step.argv[0] == "cd":
            # The planner accepted this path against the tracked tree; it cannot fail here.
            cwd = _change_directory(cwd, step.argv[1])
            result.status = PASS
            continue
        try:
            if stop_event is None:
                step_result = _run_step(checkout / cwd, step, result, env, timeout=min(step_timeout, remaining))
            else:
                step_result = _run_step(
                    checkout / cwd, step, result, env, timeout=min(step_timeout, remaining), stop_event=stop_event,
                )
        except Exception as error:
            _, stderr, truncated = _capture(None, str(error).encode("utf-8"))
            step_result = replace(
                result,
                status=ERROR,
                exit_code=None,
                cause=INTERNAL_ERROR,
                stderr=stderr,
                output_truncated=truncated,
            )
        if step_result.cause == TIMEOUT and remaining < step_timeout:
            step_result = replace(step_result, cause=RUN_TIMEOUT)
        results[-1] = step_result
        if step_result.status in {FAIL, BLOCKED, ERROR}:
            break
    # Steps after the failure or interruption were never attempted; keep them so the report accounts for every line.
    for later, later_step in enumerate(plan.steps[index:], index + 1):
        results.append(
            StepResult(
                f"{later:02d}", later_step.line, later_step.argv, cwd, PENDING,
                expected_status=later_step.expected_status,
            )
        )
        if later_step.argv[0] == "cd":
            cwd = _change_directory(cwd, later_step.argv[1])

    interrupted_step = next((step_res for step_res in results if step_res.status == ERROR), None)
    blocked_step = next((step_res for step_res in results if step_res.status == BLOCKED), None)
    failure = next((step_res for step_res in results if step_res.status == FAIL), None)
    if interrupted_step is not None:
        status = ERROR
        first_failure = None
    elif blocked_step is not None:
        status = BLOCKED
        first_failure = None
    elif failure is not None:
        status = FAIL
        first_failure = {
            "step": failure.step, "line": failure.line, "exit_code": failure.exit_code, "cause": failure.cause,
        }
    else:
        status = PASS
        first_failure = None

    return RunResult(
        schema_version=1,
        run_id=actual_run_id,
        compose_project=project,
        status=status,
        commit=plan.commit,
        readme=plan.readme,
        readme_sha256=plan.readme_sha256,
        profile=plan.profile,
        steps=results,
        first_failure=first_failure,
        cleanup=pending_cleanup(project),
        interrupted=any(step_res.cause == INTERRUPTED for step_res in results),
    )


def _change_directory(cwd: str, path: str) -> str:
    parts = [] if cwd == "." else cwd.split("/")
    for component in path.split("/"):
        if component in {"", "."}:
            continue
        if component == "..":
            parts.pop()
        else:
            parts.append(component)
    return "/".join(parts) or "."


def _run_step(
    directory: Path,
    step: Step,
    result: StepResult,
    env: dict[str, str],
    timeout: float,
    *,
    stop_event: threading.Event | None = None,
) -> StepResult:
    started = time.monotonic()
    step_deadline = started + timeout
    if is_compose_up(step.argv):
        checkout = directory if result.cwd == "." else directory.parents[len(result.cwd.split("/")) - 1]
        project = env.get("COMPOSE_PROJECT_NAME", "")
        rejection = _validate_compose_up(
            checkout, directory, result, env, project, started, step_deadline, stop_event,
        )
        if rejection is not None:
            return rejection
        if stop_event is not None and stop_event.is_set():
            return replace(
                result, status=ERROR, exit_code=None, cause=INTERRUPTED,
                elapsed_seconds=time.monotonic() - started,
            )
        timeout = step_deadline - time.monotonic()
        if timeout <= 0:
            return replace(
                result, status=ERROR, exit_code=None, cause=INTERNAL_ERROR,
                elapsed_seconds=time.monotonic() - started,
                stderr="compose policy validation timed out",
            )
    try:
        returncode, stdout_bytes, stderr_bytes, timed_out, interrupted = run_process_group(
            step.argv,
            directory,
            env,
            timeout,
            output_limit=OUTPUT_LIMIT,
            stop_event=stop_event,
            grace_seconds=TERMINATE_GRACE_SECONDS,
            popen=subprocess.Popen,
            temp_file=TemporaryFile,
        )
    except ProcessStartError as error:
        cause_error = error.__cause__ if error.__cause__ is not None else error
        _, stderr, truncated = _capture(None, str(cause_error).encode("utf-8"))
        return replace(
            result, status=FAIL, cause=START_ERROR, elapsed_seconds=time.monotonic() - started,
            stderr=stderr, output_truncated=truncated,
        )

    elapsed = time.monotonic() - started
    stdout, stderr, truncated = _capture(stdout_bytes, stderr_bytes)
    if interrupted:
        return replace(
            result, status=ERROR, exit_code=None, cause=INTERRUPTED, elapsed_seconds=elapsed,
            stdout=stdout, stderr=stderr, output_truncated=truncated,
        )
    if timed_out:
        return replace(
            result, status=FAIL, exit_code=None, cause=TIMEOUT, elapsed_seconds=elapsed,
            stdout=stdout, stderr=stderr, output_truncated=truncated,
        )
    return replace(
        result,
        status=PASS if returncode == 0 else FAIL,
        exit_code=returncode,
        cause=None if returncode == 0 else EXIT_CODE,
        elapsed_seconds=elapsed,
        stdout=stdout, stderr=stderr, output_truncated=truncated,
    )


def _capture(*outputs: bytes | None) -> tuple[str, str, bool]:
    """Decode at most OUTPUT_LIMIT bytes of each stream and report whether anything was cut."""
    limited = [(output or b"")[:OUTPUT_LIMIT] for output in outputs]
    truncated = any(len(output or b"") > OUTPUT_LIMIT for output in outputs)
    return *(part.decode("utf-8", errors="replace") for part in limited), truncated


def _validate_compose_up(
    checkout: Path,
    directory: Path,
    result: StepResult,
    env: dict[str, str],
    project: str,
    started: float,
    step_deadline: float,
    stop_event: threading.Event | None,
) -> StepResult | None:
    """Validate rendered Compose config and foreign Docker resource names before compose up."""
    def _error(message: str) -> StepResult:
        return replace(
            result, status=ERROR, exit_code=None, cause=INTERNAL_ERROR,
            elapsed_seconds=time.monotonic() - started, stderr=message,
        )

    def _interrupted() -> StepResult:
        return replace(
            result, status=ERROR, exit_code=None, cause=INTERRUPTED,
            elapsed_seconds=time.monotonic() - started,
        )

    if stop_event is not None and stop_event.is_set():
        return _interrupted()
    remaining = step_deadline - time.monotonic()
    if remaining <= 0:
        return _error("compose policy validation timed out")

    try:
        returncode, stdout_bytes, stderr_bytes, timed_out, interrupted = run_process_group(
            ["docker", "compose", "config", "--format", "json"],
            directory,
            env,
            remaining,
            output_limit=COMPOSE_CONFIG_LIMIT,
            stop_event=stop_event,
            grace_seconds=TERMINATE_GRACE_SECONDS,
            popen=subprocess.Popen,
        )
    except ProcessStartError:
        return _error("could not start docker compose config")

    if interrupted or (stop_event is not None and stop_event.is_set()):
        return _interrupted()
    if timed_out:
        return _error("docker compose config timed out")
    if returncode != 0:
        _, stderr, truncated = _capture(None, stderr_bytes)
        return replace(
            result,
            status=FAIL,
            exit_code=returncode,
            cause=COMPOSE_CONFIG,
            elapsed_seconds=time.monotonic() - started,
            stdout="",
            stderr=stderr,
            output_truncated=truncated,
        )
    if len(stdout_bytes) > COMPOSE_CONFIG_LIMIT:
        return _error("docker compose config output exceeded 8 MiB limit")

    try:
        parsed_config = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _error("docker compose config produced unreadable JSON")

    existing, list_error = _list_foreign_resources(
        directory, env, project, started, step_deadline, stop_event, result,
    )
    if list_error is not None:
        return list_error
    assert existing is not None

    try:
        reasons = evaluate_compose_policy(parsed_config, checkout, existing)
    except ComposePolicyError:
        return _error("docker compose config produced an unexpected JSON structure")

    if reasons:
        return replace(
            result,
            status=BLOCKED,
            exit_code=None,
            cause=COMPOSE_POLICY,
            elapsed_seconds=time.monotonic() - started,
            stdout="",
            stderr="\n".join(reasons),
            output_truncated=False,
        )
    return None


def _list_foreign_resources(
    directory: Path,
    env: dict[str, str],
    project: str,
    started: float,
    step_deadline: float,
    stop_event: threading.Event | None,
    result: StepResult,
) -> tuple[ExistingDockerResources | None, StepResult | None]:
    """List existing Docker resource names not labeled with the current run's Compose project."""
    label_filter = f"label={COMPOSE_PROJECT_LABEL}={project}"
    queries = (
        ("containers", ["docker", "ps", "-a", "--format", "{{.Names}}"]),
        ("networks", ["docker", "network", "ls", "--format", "{{.Name}}"]),
        ("volumes", ["docker", "volume", "ls", "--format", "{{.Name}}"]),
        ("images", ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"]),
    )
    collected: dict[str, frozenset[str]] = {}

    for kind, base_argv in queries:
        all_names, err = _run_resource_list(
            base_argv, directory, env, started, step_deadline, stop_event, result, kind,
        )
        if err is not None:
            return None, err
        own_argv = [*base_argv[:3], "--filter", label_filter, *base_argv[3:]]
        own_names, err = _run_resource_list(
            own_argv, directory, env, started, step_deadline, stop_event, result, kind,
        )
        if err is not None:
            return None, err
        assert all_names is not None and own_names is not None
        if kind == "images":
            all_names = {n for n in all_names if not n.startswith("<none>:") and not n.endswith(":<none>")}
            own_names = {n for n in own_names if not n.startswith("<none>:") and not n.endswith(":<none>")}
        collected[kind] = frozenset(all_names - own_names)

    return ExistingDockerResources(
        containers=collected["containers"],
        networks=collected["networks"],
        volumes=collected["volumes"],
        images=collected["images"],
    ), None


def _run_resource_list(
    argv: list[str],
    directory: Path,
    env: dict[str, str],
    started: float,
    step_deadline: float,
    stop_event: threading.Event | None,
    result: StepResult,
    kind: str,
) -> tuple[set[str] | None, StepResult | None]:
    if stop_event is not None and stop_event.is_set():
        return None, replace(
            result, status=ERROR, exit_code=None, cause=INTERRUPTED,
            elapsed_seconds=time.monotonic() - started,
        )
    remaining = step_deadline - time.monotonic()
    if remaining <= 0:
        return None, replace(
            result, status=ERROR, exit_code=None, cause=INTERNAL_ERROR,
            elapsed_seconds=time.monotonic() - started,
            stderr=f"listing existing Docker {kind} timed out",
        )
    try:
        returncode, stdout_bytes, _stderr_bytes, timed_out, interrupted = run_process_group(
            argv,
            directory,
            env,
            remaining,
            output_limit=COMPOSE_CONFIG_LIMIT,
            stop_event=stop_event,
            grace_seconds=TERMINATE_GRACE_SECONDS,
            popen=subprocess.Popen,
        )
    except ProcessStartError:
        return None, replace(
            result, status=ERROR, exit_code=None, cause=INTERNAL_ERROR,
            elapsed_seconds=time.monotonic() - started,
            stderr=f"could not list existing Docker {kind}",
        )
    if interrupted or (stop_event is not None and stop_event.is_set()):
        return None, replace(
            result, status=ERROR, exit_code=None, cause=INTERRUPTED,
            elapsed_seconds=time.monotonic() - started,
        )
    if timed_out:
        return None, replace(
            result, status=ERROR, exit_code=None, cause=INTERNAL_ERROR,
            elapsed_seconds=time.monotonic() - started,
            stderr=f"listing existing Docker {kind} timed out",
        )
    if returncode != 0:
        return None, replace(
            result, status=ERROR, exit_code=None, cause=INTERNAL_ERROR,
            elapsed_seconds=time.monotonic() - started,
            stderr=f"could not list existing Docker {kind}",
        )
    names = {
        line.strip()
        for line in stdout_bytes.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    }
    return names, None


@contextmanager
def prepare_run(plan_path: Path) -> Iterator[tuple[Path, Plan]]:
    """Yield a clean checkout and the commands derived from its pinned commit."""
    document, expected_status = _load_plan(plan_path)
    if sys.platform != "linux":
        raise PlanBlocked("the linux-bash profile requires a Linux host")

    source = Path(document["repo"])
    if not source.is_absolute() or not source.is_dir():
        raise PlanBlocked("the plan must name an existing local Git repository by absolute path")

    env = _tool_environment()
    for tool in ("git", "curl", "docker"):
        if shutil.which(tool, path=env["PATH"]) is None:
            raise PlanBlocked(f"required executable {tool!r} was not found on PATH")

    with TemporaryDirectory(prefix="quickstart-replay-") as directory:
        workspace = Path(directory)
        checkout = workspace / "checkout"
        git_env = env | {
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        _checkout_commit(source, document["commit"], checkout, git_env)
        plan = _verify_plan(document, expected_status, checkout, git_env)
        _check_compose(workspace, env)
        yield checkout, plan


def _load_plan(path: Path) -> tuple[dict, int]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise PlanBlocked(f"cannot read plan {path}: {error}") from error

    if (
        not isinstance(document, dict)
        or type(document.get("schema_version")) is not int
        or document["schema_version"] != 1
    ):
        raise PlanBlocked("unsupported plan schema; regenerate the plan")
    if document.get("profile") != "linux-bash":
        raise PlanBlocked("unsupported plan profile; regenerate it for linux-bash")
    for field in ("repo", "commit", "readme", "readme_sha256", "section"):
        value = document.get(field)
        if not isinstance(value, str) or not value or "\0" in value:
            raise PlanBlocked(f"invalid plan field {field!r}; regenerate the plan")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", document["commit"]):
        raise PlanBlocked("plan must pin a full Git commit ID; regenerate the plan")

    steps = document.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        raise PlanBlocked("invalid plan steps; regenerate the plan")
    expectations = [step["expected_status"] for step in steps if step.get("expected_status") is not None]
    if len(expectations) != 1 or type(expectations[0]) is not int or not 100 <= expectations[0] <= 599:
        raise PlanBlocked("plan must specify one valid expected HTTP status; regenerate the plan")
    return document, expectations[0]


def _tool_environment() -> dict[str, str]:
    env = {
        name: os.environ[name]
        for name in ("HOME", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "USERPROFILE")
        if name in os.environ
    }
    env["PATH"] = os.pathsep.join(
        path for path in os.get_exec_path() if os.path.isabs(path)
    )
    if "DOCKER_CONFIG" in os.environ:
        env["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
    return env


def _checkout_commit(source: Path, commit: str, checkout: Path, env: dict[str, str]) -> None:
    run_git(
        checkout.parent, env, "clone", "--no-local", "--no-checkout", "--no-recurse-submodules",
        "--template=", "--config=core.autocrlf=false", f"--config=core.attributesFile={os.devnull}",
        "--", str(source), str(checkout),
    )
    try:
        run_git(checkout, env, "cat-file", "-e", f"{commit}^{{commit}}")
    except PlanBlocked:
        # A pinned local commit can outlive the branch that used to reference it.
        run_git(checkout, env, "fetch", "--no-tags", "--no-recurse-submodules", "--", str(source), commit)
    run_git(checkout, env, "checkout", "--detach", "--no-recurse-submodules", commit)


def _verify_plan(document: dict, expect_status: int, checkout: Path, env: dict[str, str]) -> Plan:
    try:
        plan = build_plan(checkout, "HEAD", document["readme"], document["section"], expect_status, git_env=env)
    except PlanBlocked as error:
        raise PlanBlocked(f"could not regenerate the plan from the checkout: {error}") from error

    if plan.commit != document["commit"]:
        raise PlanBlocked("checkout does not contain the pinned commit; regenerate the plan")

    readme = checkout / plan.readme
    try:
        with readme.open("rb") as content:
            digest = hashlib.file_digest(content, "sha256").hexdigest()
    except OSError as error:
        raise PlanBlocked(f"cannot read {plan.readme} in the checkout: {error}") from error
    if digest != plan.readme_sha256 or digest != document["readme_sha256"]:
        raise PlanBlocked(f"{plan.readme}: README digest differs from the plan; regenerate the plan")

    plan = replace(plan, repo=document["repo"])
    # Canonical JSON comparison also distinguishes numbers from strings and booleans.
    if json.dumps(document, sort_keys=True) != json.dumps(asdict(plan), sort_keys=True):
        raise PlanBlocked("plan does not match the steps derived from the committed README; regenerate the plan")
    return plan


MIN_COMPOSE_VERSION = (2, 24, 0)


def _check_compose(workspace: Path, env: dict[str, str]) -> None:
    try:
        result = subprocess.run(
            ["docker", "compose", "version", "--short"], cwd=workspace, env=env,
            capture_output=True, check=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise PlanBlocked("Docker Compose is unavailable; check `docker compose version --short`") from error

    version = result.stdout.decode("utf-8", errors="replace").strip()
    match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:[-+][^\s]+)?", version, flags=re.ASCII)
    if match is None:
        short = " ".join(version.splitlines()).strip()[:80] or "<empty>"
        raise PlanBlocked(
            f"Docker Compose 2.24.0 or later is required; found unreadable version {short!r}; "
            "check `docker compose version --short`"
        )
    parsed_version = (int(match[1]), int(match[2]), int(match[3]))
    if parsed_version < MIN_COMPOSE_VERSION:
        raise PlanBlocked(
            f"Docker Compose 2.24.0 or later is required; found {version}; "
            "check `docker compose version --short`"
        )

    _check_compose_config_json(workspace, env, version)
    _check_docker_context_local(workspace, env)


def _is_resolved_probe_path(value: str) -> bool:
    if not value or value.startswith("~"):
        return False
    return value.startswith("/") or Path(value).is_absolute()


def _check_compose_config_json(workspace: Path, env: dict[str, str], version: str) -> None:
    unsupported = f"this Docker Compose version ({version}) does not support `config --format json`; upgrade it"
    unresolved = f"this Docker Compose version ({version}) does not resolve paths in `config --format json`; upgrade it"
    probe_yaml = (
        "services:\n"
        "  probe:\n"
        "    image: scratch\n"
        "    build:\n"
        "      context: ./x\n"
        "    volumes:\n"
        "      - ./x:/a\n"
        "      - ~/x:/b\n"
    )
    with TemporaryDirectory(prefix="quickstart-replay-compose-probe-", dir=workspace) as probe_tmp:
        probe_dir = Path(probe_tmp)
        (probe_dir / "compose.yaml").write_text(probe_yaml, encoding="utf-8")
        try:
            completed = subprocess.run(
                ["docker", "compose", "config", "--format", "json"],
                cwd=probe_dir, env=env, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise PlanBlocked(unsupported) from error

    if completed.returncode != 0:
        raise PlanBlocked(unsupported)
    try:
        data = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise PlanBlocked(unsupported) from error

    if not isinstance(data, dict):
        raise PlanBlocked(unsupported)
    services = data.get("services")
    if not isinstance(services, dict) or not isinstance(services.get("probe"), dict):
        raise PlanBlocked(unsupported)
    probe = services["probe"]
    build = probe.get("build")
    volumes = probe.get("volumes")
    if (
        not isinstance(build, dict)
        or not isinstance(build.get("context"), str)
        or not isinstance(volumes, list)
        or len(volumes) < 2
    ):
        raise PlanBlocked(unsupported)

    bind_sources: list[str] = []
    for mount in volumes:
        if not isinstance(mount, dict) or not isinstance(mount.get("source"), str):
            raise PlanBlocked(unsupported)
        bind_sources.append(mount["source"])

    if not _is_resolved_probe_path(build["context"]) or not all(
        _is_resolved_probe_path(src) for src in bind_sources[:2]
    ):
        raise PlanBlocked(unresolved)


def _check_docker_context_local(workspace: Path, env: dict[str, str]) -> None:
    try:
        completed = subprocess.run(
            ["docker", "context", "inspect"],
            cwd=workspace, env=env, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise PlanBlocked(
            "could not inspect active Docker context; a local unix:// endpoint is required",
        ) from error

    if completed.returncode != 0:
        raise PlanBlocked("could not inspect active Docker context; a local unix:// endpoint is required")
    try:
        contexts = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise PlanBlocked(
            "could not inspect active Docker context; a local unix:// endpoint is required",
        ) from error

    if not isinstance(contexts, list) or not contexts or not isinstance(contexts[0], dict):
        raise PlanBlocked("could not inspect active Docker context; a local unix:// endpoint is required")
    endpoints = contexts[0].get("Endpoints")
    docker_ep = endpoints.get("docker") if isinstance(endpoints, dict) else None
    host = docker_ep.get("Host") if isinstance(docker_ep, dict) else None
    if not isinstance(host, str) or not host.startswith("unix://"):
        raise PlanBlocked("remote Docker contexts are not supported; active Docker context must use a unix:// endpoint")
