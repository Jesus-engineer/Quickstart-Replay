import io
import json
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quickstart_replay.cli import main
from quickstart_replay.plan import Step
from quickstart_replay.runner import FAIL, OUTPUT_LIMIT, PASS, PENDING, RUN_TIMEOUT, TIMEOUT, execute_plan
from test_plan import CURL, README, PreflightTestCase, RepositoryTestCase

REAL_RUN = subprocess.run
COMPOSE = "docker compose up -d --wait --wait-timeout 60"


class RunTests(PreflightTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.compose_exit = 0
        self.compose_stderr = b""
        self.compose_error = None
        self.curl_exit = 0
        self.curl_stderr = b""
        self.on_compose = None

        def fake_run(argv, **options):
            if argv[0] in {"git", "cp"}:
                return REAL_RUN(argv, **options)
            self.calls.append(argv)
            if argv[:3] == ["docker", "compose", "up"]:
                if self.on_compose is not None:
                    self.on_compose(options)
                if self.compose_error is not None:
                    raise self.compose_error(argv, options)
                return SimpleNamespace(returncode=self.compose_exit, stdout=b"", stderr=self.compose_stderr)
            if argv[0] == "curl":
                return SimpleNamespace(returncode=self.curl_exit, stdout=b"", stderr=self.curl_stderr)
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

    def test_command_start_error_records_failure_and_leaves_later_steps_pending(self):
        self.compose_error = lambda argv, options: FileNotFoundError(2, "No such file or directory", argv[0])

        status, output, errors = self.run_cli()

        self.assertEqual(status, 1)
        self.assertIn(f"FAIL: README.md:5: {COMPOSE}", errors)
        result = self.evidence()
        self.assertEqual(result["status"], FAIL)
        self.assertEqual(result["first_failure"], {"step": "02", "line": 5, "exit_code": None, "cause": "start_error"})
        self.assertEqual([step["status"] for step in result["steps"]], [PASS, FAIL, PENDING])
        self.assertIsNone(result["steps"][1]["exit_code"])
        self.assertIn("No such file or directory", result["steps"][1]["stderr"])

    def test_cleanup_failure_after_pass_exits_3_preserves_run_json_and_omits_pass(self):
        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise PermissionError("cannot remove temporary checkout")

        with patch("quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertNotIn("PASS:", errors)
        self.assertIn("ERROR:", errors)
        self.assertIn("cleanup", errors.lower())
        self.assertTrue((self.out / "run.json").exists())
        self.assertEqual(self.evidence()["status"], PASS)

    def test_cleanup_failure_after_step_failure_shows_both_fail_and_cleanup_error(self):
        self.compose_exit, self.compose_stderr = 1, b"env file .env not found"

        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise PermissionError("cannot remove temporary checkout")

        with patch("quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertIn(f"FAIL: README.md:5: {COMPOSE} exited with status 1", errors)
        self.assertIn("ERROR:", errors)
        self.assertIn("cleanup", errors.lower())
        self.assertTrue((self.out / "run.json").exists())
        self.assertEqual(self.evidence()["status"], FAIL)

    def test_run_timeout_during_running_step_records_run_timeout_and_accurate_message(self):
        self.compose_error = lambda argv, options: subprocess.TimeoutExpired(argv, options["timeout"])

        status, output, errors = self.run_cli("--step-timeout", "300", "--run-timeout", "1")

        self.assertEqual(status, 1)
        self.assertIn(f"FAIL: README.md:5: {COMPOSE}", errors)
        self.assertNotIn("was not run", errors)
        result = self.evidence()
        self.assertEqual(result["first_failure"], {"step": "02", "line": 5, "exit_code": None, "cause": RUN_TIMEOUT})

    def test_pending_steps_record_expected_cwd_across_unexecuted_cd(self):
        steps = [Step(4, COMPOSE.split()), Step(5, ["cd", "demo"]), Step(6, CURL.split(), 200)]
        self.compose_exit = 1
        result = execute_plan(self.repo, replace(self.plan(), steps=steps))
        self.assertEqual([step.status for step in result.steps], [FAIL, PENDING, PENDING])
        self.assertEqual([step.cwd for step in result.steps], [".", ".", "demo"])

        cd_steps = [
            Step(4, ["cd", "demo"]),
            Step(5, COMPOSE.split()),
            Step(6, ["cd", ".."]),
            Step(7, CURL.split(), 200),
        ]
        clock = iter([0, 200])
        with patch("quickstart_replay.runner.time", SimpleNamespace(monotonic=lambda: next(clock))):
            timed_out = execute_plan(self.repo, replace(self.plan(), steps=cd_steps), run_timeout=10)
        self.assertEqual([step.status for step in timed_out.steps], [FAIL, PENDING, PENDING, PENDING])
        self.assertEqual(timed_out.first_failure, {"step": "01", "line": 4, "exit_code": None, "cause": RUN_TIMEOUT})
        self.assertEqual([step.cwd for step in timed_out.steps], [".", "demo", "demo", "."])

    def test_reusing_out_clears_only_evidence_files_before_preflight(self):
        self.out.mkdir(parents=True)
        run_json = self.out / "run.json"
        preflight_json = self.out / "preflight.json"
        other_file = self.out / "keep.txt"
        run_json.write_text('{"stale": true}\n', encoding="utf-8")
        preflight_json.write_text('{"stale": true}\n', encoding="utf-8")
        other_file.write_text("keep me", encoding="utf-8")

        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                main(["run", "--plan", str(self.plan_path), "--out", str(self.out), "--step-timeout", "0"])
        self.assertEqual(stop.exception.code, 2)
        self.assertTrue(run_json.exists())
        self.assertTrue(preflight_json.exists())
        self.assertTrue(other_file.exists())

        self.save(asdict(self.plan()) | {"profile": "powershell"})
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

        self.assertEqual(status, 2)
        self.assertFalse(run_json.exists())
        self.assertFalse(preflight_json.exists())
        self.assertEqual(other_file.read_text(encoding="utf-8"), "keep me")

    def test_reusing_out_removal_failure_exits_3_without_preflight(self):
        self.out.mkdir(parents=True)
        (self.out / "run.json").mkdir()
        self.save(asdict(self.plan()))
        output, errors = io.StringIO(), io.StringIO()

        with patch("quickstart_replay.cli.prepare_run") as prepare, redirect_stdout(output), redirect_stderr(errors):
            status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

        self.assertEqual(status, 3)
        self.assertIn("ERROR:", errors.getvalue())
        prepare.assert_not_called()

    def test_run_help_describes_validating_and_running_the_saved_plan(self):
        output = io.StringIO()
        with redirect_stdout(output):
            with self.assertRaises(SystemExit) as stop:
                main(["run", "--help"])
        self.assertEqual(stop.exception.code, 0)
        text = output.getvalue().lower()
        self.assertIn("validate", text)
        self.assertIn("run", text)
        self.assertIn("saved", text)

    def test_real_cp_runs_in_checkout_before_compose_without_touching_source_repo(self):
        self.commit(README.replace("cd demo\n", 'cd demo\ncp "source file" .env\n'))
        copied = {}

        def inspect_before_compose(options):
            env_file = Path(options["cwd"]) / ".env"
            copied["exists"] = env_file.exists()
            copied["content"] = env_file.read_text(encoding="utf-8") if env_file.exists() else None

        self.on_compose = inspect_before_compose
        status, output, errors = self.run_cli()

        self.assertEqual((status, errors), (0, ""))
        result = self.evidence()
        self.assertEqual(result["steps"][1]["argv"], ["cp", "source file", ".env"])
        self.assertEqual(result["steps"][1]["cwd"], "demo")
        self.assertEqual(result["steps"][1]["status"], PASS)
        self.assertEqual(result["steps"][1]["exit_code"], 0)
        self.assertEqual(copied, {"exists": True, "content": "example"})
        self.assertFalse((self.repo / "demo" / ".env").exists())

    def test_curl_exit_22_records_fail_on_its_line_and_exits_1(self):
        self.curl_exit, self.curl_stderr = 22, b"curl: (22) The requested URL returned error: 500"

        status, output, errors = self.run_cli()

        self.assertEqual(status, 1)
        self.assertIn(f"FAIL: README.md:6: {CURL} exited with status 22", errors)
        result = self.evidence()
        self.assertEqual(result["first_failure"], {"step": "03", "line": 6, "exit_code": 22, "cause": "exit_code"})

    def test_step_timeout_cli_reports_timed_out_exits_1_and_writes_run_json(self):
        self.compose_error = lambda argv, options: subprocess.TimeoutExpired(argv, options["timeout"])

        status, output, errors = self.run_cli("--step-timeout", "5", "--run-timeout", "60")

        self.assertEqual(status, 1)
        self.assertIn("timed out", errors)
        self.assertIn(f"FAIL: README.md:5: {COMPOSE}", errors)
        self.assertTrue((self.out / "run.json").exists())
        result = self.evidence()
        self.assertEqual(result["first_failure"], {"step": "02", "line": 5, "exit_code": None, "cause": TIMEOUT})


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
