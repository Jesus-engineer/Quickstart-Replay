"""Command-line interface for Quickstart Replay."""

import argparse
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path
from shlex import join as join_arguments
from tempfile import NamedTemporaryFile

from .compose import (
    CLEANUP_COMPLETE,
    CLEANUP_INCOMPLETE,
    CleanupResult,
    cleanup_compose_project,
    compose_project_name,
    empty_remaining,
    recovery_command,
)
from .plan import PlanBlocked, build_plan
from .runner import (
    BLOCKED,
    COMPOSE_CONFIG,
    DEFAULT_RUN_TIMEOUT,
    DEFAULT_STEP_TIMEOUT,
    ERROR,
    EXIT_CODE,
    FAIL,
    INTERNAL_ERROR,
    INTERRUPTED,
    PASS,
    RUN_TIMEOUT,
    START_ERROR,
    TIMEOUT,
    RunInterrupted,
    RunResult,
    SignalController,
    _tool_environment,
    attempted_compose_up,
    execute_plan,
    new_run_id,
    prepare_run,
)

EXIT_CODES = {PASS: 0, FAIL: 1, BLOCKED: 2, ERROR: 3}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quickstart-replay")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="read a committed Quickstart and write an execution plan")
    plan.add_argument("--repo", type=Path, default=Path("."), help="local Git repository (default: .)")
    plan.add_argument("--ref", default="HEAD", help="Git ref to resolve (default: HEAD)")
    plan.add_argument(
        "--readme", default="README.md", help="README path from the repository root (default: README.md)",
    )
    plan.add_argument("--section", required=True, help="exact README heading")
    plan.add_argument("--expect-status", type=int, default=200, help="expected HTTP status (default: 200)")
    plan.add_argument("--out", type=Path, required=True, help="JSON output file")
    run_help = "validate and run a saved execution plan in a clean checkout"
    run = commands.add_parser("run", help=run_help, description=run_help)
    run.add_argument("--plan", type=Path, required=True, help="saved execution plan")
    run.add_argument("--out", type=Path, required=True, help="directory for preflight and run evidence")
    run.add_argument(
        "--step-timeout", type=int, default=DEFAULT_STEP_TIMEOUT,
        help="seconds allowed to each Quickstart command (default: %(default)s)",
    )
    run.add_argument(
        "--run-timeout", type=int, default=DEFAULT_RUN_TIMEOUT,
        help="seconds allowed to all Quickstart commands together (default: %(default)s)",
    )
    options = parser.parse_args(argv)

    if options.command == "run":
        if options.step_timeout <= 0 or options.run_timeout <= 0:
            parser.error("--step-timeout and --run-timeout must be positive numbers of seconds")
        return _run(options.plan, options.out, options.step_timeout, options.run_timeout)

    try:
        result = build_plan(options.repo, options.ref, options.readme, options.section, options.expect_status)
    except PlanBlocked as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        return 2
    return _write_json(options.out, asdict(result))


def _clear_evidence(out: Path) -> int:
    for name in ("run.json", "preflight.json"):
        path = out / name
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            print(f"ERROR: could not remove {path}: {error}", file=sys.stderr)
            return 3
    return 0


def _run(plan_path: Path, out: Path, step_timeout: int, run_timeout: int) -> int:
    status = _clear_evidence(out)
    if status != 0:
        return status

    run_id = new_run_id()
    project = compose_project_name(run_id)
    stage = "preflight checkout"
    result: RunResult | None = None
    cleanup: CleanupResult | None = None
    checkout_path: Path | None = None
    write_status = 0
    internal_error: str | None = None

    with SignalController() as signals:
        try:
            with prepare_run(plan_path) as (checkout, plan):
                if signals.interrupted.is_set():
                    raise RunInterrupted(signals.signal_number or 0)
                checkout_path = checkout
                evidence = {
                    "schema_version": 1,
                    "stage": "preflight",
                    "status": "READY",
                    "run_id": run_id,
                    "compose_project": project,
                    "commit": plan.commit,
                    "profile": plan.profile,
                    "readme": plan.readme,
                    "readme_sha256": plan.readme_sha256,
                }
                status = _safe_write_json(out / "preflight.json", evidence)
                if status != 0:
                    stage = "checkout cleanup"
                    return status
                print(f"READY: preflight passed for {plan.commit} (project {project})")

                stage = "step execution"
                signals.enter_execution()
                try:
                    result = execute_plan(
                        checkout, plan, step_timeout=step_timeout, run_timeout=run_timeout,
                        run_id=run_id, compose_project=project, stop_event=signals.interrupted,
                    )
                    if signals.enter_cleanup():
                        if result.status == FAIL:
                            result = replace(result, interrupted=True)
                        else:
                            result = replace(result, status=ERROR, first_failure=None, interrupted=True)
                    write_status = _safe_write_json(out / "run.json", asdict(result))
                    if result.status in {FAIL, BLOCKED}:
                        print(_summary(result), file=sys.stderr)
                except Exception as error:
                    internal_error = f"{stage}: {error}"
                finally:
                    signals.enter_cleanup()
                    run_down = True if result is None else attempted_compose_up(result)
                    try:
                        cleanup = cleanup_compose_project(
                            project, _tool_environment(), run_down=run_down, checkout=checkout,
                        )
                    except Exception as error:
                        cleanup = CleanupResult(
                            status=CLEANUP_INCOMPLETE,
                            project=project,
                            remaining=empty_remaining(),
                            errors=[f"unexpected cleanup error: {error}"],
                        )
                    if result is not None:
                        result = replace(result, cleanup=cleanup)
                        update_status = _safe_write_json(out / "run.json", asdict(result))
                        if update_status != 0:
                            write_status = update_status
                    stage = "checkout cleanup"
        except RunInterrupted:
            print("ERROR: preflight was interrupted", file=sys.stderr)
            return 3
        except PlanBlocked as error:
            if signals.interrupted.is_set():
                print("ERROR: preflight was interrupted", file=sys.stderr)
                return 3
            print(f"BLOCKED: preflight: {error}", file=sys.stderr)
            return 2
        except Exception as error:
            detail = str(error) if isinstance(error, OSError) else f"{type(error).__name__}: {error}"
            if stage == "checkout cleanup" and cleanup is not None:
                remaining = {kind: list(items) for kind, items in cleanup.remaining.items()}
                if checkout_path is not None:
                    remaining.setdefault("checkout", []).append(str(checkout_path))
                errors = [*cleanup.errors, f"checkout cleanup: {detail}"]
                cleanup = CleanupResult(
                    status=CLEANUP_INCOMPLETE,
                    project=project,
                    remaining=remaining,
                    errors=errors,
                )
                if result is not None:
                    result = replace(result, cleanup=cleanup)
                    update_status = _safe_write_json(out / "run.json", asdict(result))
                    if update_status != 0:
                        write_status = update_status
            else:
                message = f"ERROR: {stage}: {detail}"
                if not isinstance(error, OSError) and checkout_path is not None:
                    message = f"{message} (checkout: {checkout_path})"
                print(message, file=sys.stderr)
                return 3

    if internal_error is not None:
        print(f"ERROR: {internal_error}", file=sys.stderr)
    if result is not None and result.status == ERROR:
        print(_summary(result), file=sys.stderr)
    elif result is not None and result.interrupted:
        print(f"ERROR: run was interrupted for {result.commit}", file=sys.stderr)
    if cleanup is not None and cleanup.status != CLEANUP_COMPLETE:
        print(_cleanup_error_summary(cleanup), file=sys.stderr)
        return 3
    if internal_error is not None or write_status != 0:
        return 3
    if result is not None and result.interrupted:
        return 3
    assert result is not None
    if result.status == PASS:
        print(_summary(result), file=sys.stdout)
    return EXIT_CODES[result.status]


def _summary(result: RunResult) -> str:
    if result.status == PASS:
        return f"PASS: {len(result.steps)} steps completed for {result.commit}"
    if result.status == BLOCKED:
        blocked_step = next((step for step in result.steps if step.status == BLOCKED), None)
        if blocked_step is not None:
            reasons = "; ".join(line.strip() for line in blocked_step.stderr.splitlines() if line.strip())
            return f"BLOCKED: {result.readme}:{blocked_step.line}: {join_arguments(blocked_step.argv)}: {reasons}"
        return f"BLOCKED: run blocked for {result.commit}"
    if result.status == ERROR:
        error_step = next((step for step in result.steps if step.status == ERROR), None)
        if error_step is not None and error_step.cause == INTERRUPTED:
            return f"ERROR: {result.readme}:{error_step.line}: {join_arguments(error_step.argv)} was interrupted"
        if error_step is not None and error_step.cause == INTERNAL_ERROR:
            detail = error_step.stderr.strip() or "internal error"
            return (
                f"ERROR: {result.readme}:{error_step.line}: "
                f"{join_arguments(error_step.argv)} failed due to an internal error: {detail}"
            )
        if result.interrupted:
            return f"ERROR: run was interrupted for {result.commit}"
        return f"ERROR: run failed for {result.commit}"

    step = result.steps[int(result.first_failure["step"]) - 1]
    reasons = {
        RUN_TIMEOUT: "stopped because the run timed out",
        TIMEOUT: "timed out",
        START_ERROR: "could not be started",
        EXIT_CODE: f"exited with status {step.exit_code}",
        COMPOSE_CONFIG: f"compose config exited with status {step.exit_code}",
    }
    return f"FAIL: {result.readme}:{step.line}: {join_arguments(step.argv)} {reasons[step.cause]}"


def _cleanup_error_summary(cleanup: CleanupResult) -> str:
    parts = [f"ERROR: cleanup incomplete for project {cleanup.project}"]
    remaining_parts = [
        f"{kind}={', '.join(items)}"
        for kind, items in cleanup.remaining.items()
        if items
    ]
    if remaining_parts:
        parts.append(f"remaining: {'; '.join(remaining_parts)}")
    if cleanup.errors:
        parts.append(f"errors: {'; '.join(cleanup.errors)}")
    parts.append(f"recovery: {recovery_command(cleanup.project)}")
    return "; ".join(parts)


def _safe_write_json(path: Path, payload: dict) -> int:
    try:
        return _write_json(path, payload)
    except Exception as error:
        print(f"ERROR: could not write {path}: {error}", file=sys.stderr)
        return 3


def _write_json(path: Path, payload: dict) -> int:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(payload, output, indent=2)
            output.write("\n")
        temporary.replace(path)
    except OSError as error:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                print(f"ERROR: could not remove {temporary}: {cleanup_error}", file=sys.stderr)
        print(f"ERROR: could not write {path}: {error}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
