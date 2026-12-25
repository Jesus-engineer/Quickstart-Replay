"""Command-line interface for Quickstart Replay."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .plan import PlanBlocked, build_plan
from .runner import prepare_run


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
    run = commands.add_parser("run", help="validate an execution plan in a clean checkout")
    run.add_argument("--plan", type=Path, required=True, help="saved execution plan")
    run.add_argument("--out", type=Path, required=True, help="directory for preflight evidence")
    options = parser.parse_args(argv)

    if options.command == "run":
        return _run_preflight(options.plan, options.out)

    try:
        result = build_plan(options.repo, options.ref, options.readme, options.section, options.expect_status)
    except PlanBlocked as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        return 2
    return _write_json(options.out, asdict(result))


def _run_preflight(plan_path: Path, out: Path) -> int:
    try:
        with prepare_run(plan_path) as (_, plan):
            evidence = {
                "schema_version": 1,
                "stage": "preflight",
                "status": "READY",
                "commit": plan.commit,
                "profile": plan.profile,
                "readme": plan.readme,
                "readme_sha256": plan.readme_sha256,
            }
    except PlanBlocked as error:
        print(f"BLOCKED: preflight: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"ERROR: preflight checkout: {error}", file=sys.stderr)
        return 3

    status = _write_json(out / "preflight.json", evidence)
    if status == 0:
        print(f"READY: preflight passed for {plan.commit}")
    return status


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
