"""Validate an execution plan in a temporary checkout, then run its approved steps."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from .plan import Plan, PlanBlocked, Step, build_plan, run_git

PASS = "PASS"
FAIL = "FAIL"
PENDING = "PENDING"
EXIT_CODE = "exit_code"
TIMEOUT = "timeout"
RUN_TIMEOUT = "run_timeout"
START_ERROR = "start_error"
DEFAULT_STEP_TIMEOUT = 300
DEFAULT_RUN_TIMEOUT = 600
OUTPUT_LIMIT = 64 * 1024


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
    status: str
    commit: str
    readme: str
    readme_sha256: str
    profile: str
    steps: list[StepResult]
    first_failure: dict[str, object] | None


def execute_plan(
    checkout: Path,
    plan: Plan,
    *,
    step_timeout: float = DEFAULT_STEP_TIMEOUT,
    run_timeout: float = DEFAULT_RUN_TIMEOUT,
) -> RunResult:
    """Run the planned commands in source order and stop at the first failure."""
    if step_timeout <= 0 or run_timeout <= 0:
        raise ValueError("timeouts must be positive numbers of seconds")

    env = _tool_environment()
    deadline = time.monotonic() + run_timeout
    cwd = "."
    results: list[StepResult] = []
    index = 0
    for index, step in enumerate(plan.steps, 1):
        result = StepResult(f"{index:02d}", step.line, step.argv, cwd, PENDING, expected_status=step.expected_status)
        results.append(result)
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
        step_result = _run_step(checkout / cwd, step, result, env, timeout=min(step_timeout, remaining))
        if step_result.cause == TIMEOUT and remaining < step_timeout:
            step_result = replace(step_result, cause=RUN_TIMEOUT)
        results[-1] = step_result
        if step_result.status == FAIL:
            break
    # Steps after the failure were never attempted; keep them so the report accounts for every line.
    for later, later_step in enumerate(plan.steps[index:], index + 1):
        results.append(
            StepResult(
                f"{later:02d}", later_step.line, later_step.argv, cwd, PENDING,
                expected_status=later_step.expected_status,
            )
        )
        if later_step.argv[0] == "cd":
            cwd = _change_directory(cwd, later_step.argv[1])

    failure = next((result for result in results if result.status == FAIL), None)
    first_failure = None if failure is None else {
        "step": failure.step, "line": failure.line, "exit_code": failure.exit_code, "cause": failure.cause,
    }
    return RunResult(
        schema_version=1,
        run_id=uuid.uuid4().hex,
        status=FAIL if failure is not None else PASS,
        commit=plan.commit,
        readme=plan.readme,
        readme_sha256=plan.readme_sha256,
        profile=plan.profile,
        steps=results,
        first_failure=first_failure,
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


def _run_step(directory: Path, step: Step, result: StepResult, env: dict[str, str], timeout: float) -> StepResult:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            step.argv, cwd=directory, env=env, capture_output=True, check=False, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        stdout, stderr, truncated = _capture(error.stdout, error.stderr)
        return replace(
            result, status=FAIL, cause=TIMEOUT, elapsed_seconds=time.monotonic() - started,
            stdout=stdout, stderr=stderr, output_truncated=truncated,
        )
    except OSError as error:
        _, stderr, truncated = _capture(None, str(error).encode("utf-8"))
        return replace(
            result, status=FAIL, cause=START_ERROR, elapsed_seconds=time.monotonic() - started,
            stderr=stderr, output_truncated=truncated,
        )
    stdout, stderr, truncated = _capture(completed.stdout, completed.stderr)
    return replace(
        result,
        status=PASS if completed.returncode == 0 else FAIL,
        exit_code=completed.returncode,
        cause=None if completed.returncode == 0 else EXIT_CODE,
        elapsed_seconds=time.monotonic() - started,
        stdout=stdout, stderr=stderr, output_truncated=truncated,
    )


def _capture(*outputs: bytes | None) -> tuple[str, str, bool]:
    """Decode at most OUTPUT_LIMIT bytes of each stream and report whether anything was cut."""
    limited = [(output or b"")[:OUTPUT_LIMIT] for output in outputs]
    truncated = any(len(output or b"") > OUTPUT_LIMIT for output in outputs)
    return *(part.decode("utf-8", errors="replace") for part in limited), truncated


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


def _check_compose(workspace: Path, env: dict[str, str]) -> None:
    try:
        result = subprocess.run(
            ["docker", "compose", "version", "--short"], cwd=workspace, env=env,
            capture_output=True, check=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise PlanBlocked("Docker Compose is unavailable; check `docker compose version --short`") from error

    version = result.stdout.decode("utf-8", errors="replace").strip()
    match = re.fullmatch(r"v?([0-9]+)\.[0-9]+\.[0-9]+(?:[-+][^\s]+)?", version, flags=re.ASCII)
    if match is None or int(match[1]) < 2:
        raise PlanBlocked("Docker Compose v2 or later is required; check `docker compose version --short`")
