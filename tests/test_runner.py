import io
import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import patch

from quickstart_replay.cli import main
from quickstart_replay.plan import Step
from quickstart_replay.runner import FAIL, OUTPUT_LIMIT, PASS, PENDING, RUN_TIMEOUT, TIMEOUT, execute_plan
from test_plan import CURL, PreflightTestCase, RepositoryTestCase

REAL_RUN = subprocess.run
COMPOSE = "docker compose up -d --wait --wait-timeout 60"


class RunTests(PreflightTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.compose_exit = 0
        self.compose_stderr = b""

        def fake_run(argv, **options):
            if argv[0] in {"git", "cp"}:
                return REAL_RUN(argv, **options)
            self.calls.append(argv)
            if argv[:3] == ["docker", "compose", "up"]:
                return SimpleNamespace(returncode=self.compose_exit, stdout=b"", stderr=self.compose_stderr)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        run = patch("quickstart_replay.runner.subprocess.run", side_effect=fake_run)
        run.start()
        self.addCleanup(run.stop)

    def run_cli(self, *extra):
        self.save(asdict(self.plan()))
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out), *extra])
        return status, output.getvalue(), errors.getvalue()

    def evidence(self):
        return json.loads((self.out / "run.json").read_text(encoding="utf-8"))

    def test_records_every_step_with_its_working_directory_and_exit_code(self):
        status, output, errors = self.run_cli()

        self.assertEqual((status, errors), (0, ""))
        self.assertIn("PASS: 3 steps completed", output)
        result = self.evidence()
        self.assertEqual(result["status"], "PASS")
        self.assertIsNone(result["first_failure"])
        self.assertEqual([step["status"] for step in result["steps"]], [PASS, PASS, PASS])
        self.assertEqual([step["cwd"] for step in result["steps"]], [".", "demo", "demo"])
        self.assertEqual([step["exit_code"] for step in result["steps"]], [None, 0, 0])
        self.assertEqual(result["steps"][2]["expected_status"], 200)
        self.assertEqual(self.calls, [COMPOSE.split(), CURL.split()])
        self.assertEqual(self.calls[0][0], "docker")
        self.assertTrue((self.out / "preflight.json").exists())

    def test_stops_at_the_first_failing_command_and_leaves_later_steps_pending(self):
        self.compose_exit, self.compose_stderr = 1, b"env file .env not found"

        status, output, errors = self.run_cli()

        self.assertEqual((status, output.count("\n")), (1, 1))
        self.assertIn(f"FAIL: README.md:5: {COMPOSE} exited with status 1", errors)
        failure = self.evidence()
        self.assertEqual(failure["status"], "FAIL")
        self.assertEqual(failure["first_failure"], {"step": "02", "line": 5, "exit_code": 1, "cause": "exit_code"})
        self.assertEqual([step["status"] for step in failure["steps"]], [PASS, FAIL, PENDING])
        self.assertEqual(failure["steps"][1]["stderr"], "env file .env not found")
        self.assertEqual((failure["steps"][2]["exit_code"], failure["steps"][2]["elapsed_seconds"]), (None, 0.0))
        self.assertEqual([call[0] for call in self.calls], ["docker"])

    def test_run_timeout_leaves_the_next_command_unexecuted(self):
        clock = iter([0, 10, 20, 200])
        steps = [Step(4, ["cd", "demo"]), Step(5, COMPOSE.split()), Step(6, CURL.split(), 200)]
        passed = []

        def succeed(directory, step, result, env, timeout):
            passed.append(result)
            return replace(result, status=PASS)

        with patch("quickstart_replay.runner.time", SimpleNamespace(monotonic=lambda: next(clock))), patch(
            "quickstart_replay.runner._run_step", side_effect=succeed,
        ):
            result = execute_plan(self.repo, replace(self.plan(), steps=steps), run_timeout=150)

        self.assertEqual([step.status for step in result.steps], [PASS, PASS, FAIL])
        self.assertEqual(result.first_failure, {"step": "03", "line": 6, "exit_code": None, "cause": RUN_TIMEOUT})
        self.assertEqual([result.step for result in passed], ["02"])

    def test_non_positive_timeout_is_rejected_before_the_checkout(self):
        for option in ("--step-timeout", "--run-timeout"):
            with self.subTest(option=option), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stop:
                    main(["run", "--plan", str(self.plan_path), "--out", str(self.out), option, "0"])
            self.assertEqual(stop.exception.code, 2)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.calls, [])


class StepTests(RepositoryTestCase):
    """Real processes, to exercise timeouts and output limits without stubs."""

    def setUp(self):
        super().setUp()
        real = patch("quickstart_replay.runner.subprocess.run", REAL_RUN)
        real.start()
        self.addCleanup(real.stop)

    def test_command_timeout_records_the_cause_and_the_elapsed_time(self):
        plan = replace(self.plan(), steps=[Step(5, [sys.executable, "-c", "import time; time.sleep(5)"], 200)])

        result = execute_plan(self.repo, plan, step_timeout=0.5)

        self.assertEqual(result.status, FAIL)
        self.assertEqual(result.first_failure, {"step": "01", "line": 5, "exit_code": None, "cause": TIMEOUT})
        self.assertLess(result.steps[0].elapsed_seconds, 5)

    def test_output_is_limited_and_the_cut_is_recorded(self):
        plan = replace(self.plan(), steps=[Step(5, [sys.executable, "-c", f"print('x' * {OUTPUT_LIMIT * 2})"], 200)])

        result = execute_plan(self.repo, plan)

        self.assertEqual(result.status, PASS)
        self.assertTrue(result.steps[0].output_truncated)
        self.assertLessEqual(len(result.steps[0].stdout), OUTPUT_LIMIT)


if __name__ == "__main__":
    import unittest

    unittest.main()
