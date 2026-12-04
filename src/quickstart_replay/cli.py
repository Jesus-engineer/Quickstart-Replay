"""Command-line interface for Quickstart Replay."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .plan import PlanBlocked, build_plan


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
    options = parser.parse_args(argv)

    try:
        result = build_plan(options.repo, options.ref, options.readme, options.section, options.expect_status)
    except PlanBlocked as error:
        print(f"BLOCKED: {error}", file=sys.stderr)
        return 2

    temporary = None
    try:
        options.out.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=options.out.parent, delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(asdict(result), output, indent=2)
            output.write("\n")
        temporary.replace(options.out)
    except OSError as error:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                print(f"ERROR: could not remove {temporary}: {cleanup_error}", file=sys.stderr)
        print(f"ERROR: could not write plan to {options.out}: {error}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
