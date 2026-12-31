import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quickstart_replay.cli import main
from quickstart_replay.plan import Plan, Step
from quickstart_replay.runner import (
    BLOCKED,
    COMPOSE_CONFIG,
    COMPOSE_CONFIG_LIMIT,
    COMPOSE_POLICY,
    ERROR,
    FAIL,
    INTERNAL_ERROR,
    INTERRUPTED,
    OUTPUT_LIMIT,
    PASS,
    PENDING,
    RUN_TIMEOUT,
    TIMEOUT,
    execute_plan,
)
from test_plan import CURL, README, PreflightTestCase, RepositoryTestCase

REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen
COMPOSE = "docker compose up -d --wait --wait-timeout 60"


class _StubPopen:
    def __init__(self, argv, *, returncode=0, out_bytes=b"", err_bytes=b"", hang=False, **options):
        self.argv = list(argv)
        self.returncode = returncode
        self._hang = hang
        self._done = False
        self.pid = 999999
        if options.get("stdout") is not None and out_bytes:
            options["stdout"].write(out_bytes)
            options["stdout"].flush()
        if options.get("stderr") is not None and err_bytes:
            options["stderr"].write(err_bytes)
            options["stderr"].flush()

    def poll(self):
        return self.returncode if self._done else None

    def wait(self, timeout=None):
        if self._hang and not self._done:
            if timeout:
                time.sleep(min(timeout, 0.05))
            raise subprocess.TimeoutExpired(self.argv, timeout)
        self._done = True
        return self.returncode

    def terminate(self):
        self._done = True

    def kill(self):
        self._done = True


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

        def fake_popen(argv, **options):
            if argv[0] in {"git", "cp"}:
                return REAL_POPEN(argv, **options)
            if argv[:3] == ["docker", "compose", "config"]:
                return _StubPopen(argv, returncode=0, out_bytes=b'{"services": {}}', **options)
            if argv[:2] in (["docker", "ps"], ["docker", "network"], ["docker", "volume"], ["docker", "image"]):
                return _StubPopen(argv, returncode=0, out_bytes=b"", **options)
            self.calls.append(argv)
            if argv[:3] == ["docker", "compose", "up"]:
                if self.on_compose is not None:
                    self.on_compose(options)
                if self.compose_error is not None:
                    error = self.compose_error(argv, options | {"timeout": 0})
                    if isinstance(error, subprocess.TimeoutExpired):
                        return _StubPopen(argv, hang=True, **options)
                    raise error
                return _StubPopen(argv, returncode=self.compose_exit, err_bytes=self.compose_stderr, **options)
            if argv[0] == "curl":
                return _StubPopen(argv, returncode=self.curl_exit, err_bytes=self.curl_stderr, **options)
            return _StubPopen(argv, returncode=0, **options)

        popen = patch("quickstart_replay.runner.subprocess.Popen", side_effect=fake_popen)
        cleanup = patch(
            "quickstart_replay.compose._run_isolated",
            return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
        )
        popen.start()
        cleanup.start()
        self.addCleanup(popen.stop)
        self.addCleanup(cleanup.stop)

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


class ComposePolicyRunnerIntegrationTests(PreflightTestCase):
    """Etapa 2 integration tests for compose policy validation before docker compose up."""

    def setUp(self):
        super().setUp()
        self.all_calls = []
        self.up_calls = []
        self.down_calls = []
        self.config_handler = lambda argv, options: _StubPopen(
            argv, returncode=0, out_bytes=b'{"services": {}}', **options,
        )
        self.list_handler = lambda argv, options: _StubPopen(argv, returncode=0, out_bytes=b"", **options)
        self.up_handler = lambda argv, options: _StubPopen(argv, returncode=0, **options)
        self.cleanup_remaining_stdout = {"ps": b"", "network": b"", "volume": b"", "image": b""}

        def fake_popen(argv, **options):
            if argv[0] in {"git", "cp"}:
                return REAL_POPEN(argv, **options)
            self.all_calls.append(list(argv))
            if argv[:3] == ["docker", "compose", "config"]:
                return self.config_handler(argv, options)
            if argv[:2] in (["docker", "ps"], ["docker", "network"], ["docker", "volume"], ["docker", "image"]):
                return self.list_handler(argv, options)
            if argv[:3] == ["docker", "compose", "up"]:
                self.up_calls.append(list(argv))
                return self.up_handler(argv, options)
            if argv[0] == "curl":
                return _StubPopen(argv, returncode=0, **options)
            return _StubPopen(argv, returncode=0, **options)

        def fake_cleanup_run(argv, workdir, env, timeout):
            if argv[:2] == ["docker", "compose"] and "down" in argv:
                self.down_calls.append(list(argv))
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            resource = argv[1]
            return SimpleNamespace(
                returncode=0,
                stdout=self.cleanup_remaining_stdout.get(resource, b""),
                stderr=b"",
            )

        popen = patch("quickstart_replay.runner.subprocess.Popen", side_effect=fake_popen)
        cleanup = patch("quickstart_replay.compose._run_isolated", side_effect=fake_cleanup_run)
        popen.start()
        cleanup.start()
        self.addCleanup(popen.stop)
        self.addCleanup(cleanup.stop)

    def run_cli(self, *extra):
        self.save(asdict(self.plan()))
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out), *extra])
        return status, output.getvalue(), errors.getvalue()

    def evidence(self):
        return json.loads((self.out / "run.json").read_text(encoding="utf-8"))

    def test_policy_violation_blocks_step_and_run_without_running_up_or_down(self):
        secret = "TOP_SECRET_POLICY_VAL_42"
        payload = {
            "services": {
                "web": {
                    "privileged": True,
                    "environment": {"API_KEY": secret},
                },
            },
        }
        self.config_handler = lambda argv, options: _StubPopen(
            argv,
            returncode=0,
            out_bytes=json.dumps(payload).encode("utf-8"),
            err_bytes=f"compose warning {secret}".encode("utf-8"),
            **options,
        )

        status, output, errors = self.run_cli()

        self.assertEqual(status, 2)
        self.assertEqual(self.up_calls, [])
        self.assertEqual(self.down_calls, [])
        self.assertIn(
            f"BLOCKED: README.md:5: {COMPOSE}: service web: privileged is enabled",
            errors,
        )
        run_text = (self.out / "run.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, run_text)
        self.assertNotIn(secret, output)
        self.assertNotIn(secret, errors)
        result = self.evidence()
        self.assertEqual(result["status"], BLOCKED)
        self.assertIsNone(result["first_failure"])
        self.assertEqual([s["status"] for s in result["steps"]], [PASS, BLOCKED, PENDING])
        self.assertEqual(result["steps"][1]["cause"], COMPOSE_POLICY)
        self.assertEqual(result["steps"][1]["stderr"], "service web: privileged is enabled")
        self.assertEqual(result["steps"][1]["stdout"], "")

    def test_config_error_fails_with_compose_config_and_64kib_stderr_limit_without_up_or_down(self):
        big_err = b"E" * (OUTPUT_LIMIT + 512)
        self.config_handler = lambda argv, options: _StubPopen(
            argv, returncode=14, err_bytes=big_err, **options,
        )

        status, output, errors = self.run_cli()

        self.assertEqual(status, 1)
        self.assertEqual(self.up_calls, [])
        self.assertEqual(self.down_calls, [])
        self.assertIn(f"FAIL: README.md:5: {COMPOSE}", errors)
        result = self.evidence()
        self.assertEqual(result["status"], FAIL)
        self.assertEqual(
            result["first_failure"],
            {"step": "02", "line": 5, "exit_code": 14, "cause": COMPOSE_CONFIG},
        )
        self.assertEqual(result["steps"][1]["output_truncated"], True)
        self.assertEqual(len(result["steps"][1]["stderr"]), OUTPUT_LIMIT)
        self.assertEqual(result["steps"][1]["stdout"], "")

    def test_internal_error_cases_exit_3_without_up_and_do_not_copy_compose_stderr(self):
        secret_err = b"COMPOSE_STDERR_SECRET_DO_NOT_LEAK"
        cases = (
            ("start_error", lambda argv, opts: (_ for _ in ()).throw(FileNotFoundError(2, "missing", "docker")), None),
            ("unreadable_json", lambda argv, opts: _StubPopen(argv, returncode=0, out_bytes=b"{bad", err_bytes=secret_err, **opts), None),
            ("unexpected_shape", lambda argv, opts: _StubPopen(argv, returncode=0, out_bytes=b"{}", err_bytes=secret_err, **opts), None),
            ("over_8mib", lambda argv, opts: _StubPopen(argv, returncode=0, out_bytes=b" " * (COMPOSE_CONFIG_LIMIT + 1), err_bytes=secret_err, **opts), None),
            ("list_error", None, lambda argv, opts: _StubPopen(argv, returncode=1, err_bytes=secret_err, **opts)),
        )
        for label, cfg_h, list_h in cases:
            with self.subTest(label=label):
                self.up_calls.clear()
                self.config_handler = cfg_h or (
                    lambda argv, opts: _StubPopen(argv, returncode=0, out_bytes=b'{"services": {}}', **opts)
                )
                self.list_handler = list_h or (
                    lambda argv, opts: _StubPopen(argv, returncode=0, out_bytes=b"", **opts)
                )

                status, output, errors = self.run_cli()

                self.assertEqual(status, 3)
                self.assertEqual(self.up_calls, [])
                self.assertNotIn("COMPOSE_STDERR_SECRET_DO_NOT_LEAK", errors)
                self.assertNotIn("COMPOSE_STDERR_SECRET_DO_NOT_LEAK", output)
                result = self.evidence()
                self.assertEqual(result["status"], ERROR)
                self.assertIsNone(result["first_failure"])
                self.assertEqual(result["steps"][1]["status"], ERROR)
                self.assertEqual(result["steps"][1]["cause"], INTERNAL_ERROR)
                self.assertNotIn("COMPOSE_STDERR_SECRET_DO_NOT_LEAK", result["steps"][1]["stderr"])

    def test_signal_during_validation_records_interrupted_without_up(self):
        stop_event = threading.Event()

        def interrupt_during_config(argv, options):
            stop_event.set()
            return _StubPopen(argv, returncode=0, out_bytes=b'{"services": {}}', **options)

        self.config_handler = interrupt_during_config
        result = execute_plan(self.repo, self.plan(), stop_event=stop_event)

        self.assertEqual(self.up_calls, [])
        self.assertEqual(result.status, ERROR)
        self.assertIsNone(result.first_failure)
        self.assertTrue(result.interrupted)
        self.assertEqual(result.steps[1].status, ERROR)
        self.assertEqual(result.steps[1].cause, INTERRUPTED)

    def test_valid_config_over_64kib_is_validated_completely(self):
        padding = "x" * (OUTPUT_LIMIT + 4096)
        blocked_payload = {
            "services": {
                "a_pad": {"image": "nginx:1.27", "environment": {"BIG": padding}},
                "z_bad": {"privileged": True},
            },
        }
        self.config_handler = lambda argv, opts: _StubPopen(
            argv, returncode=0, out_bytes=json.dumps(blocked_payload).encode("utf-8"), **opts,
        )
        status, _, _ = self.run_cli()
        self.assertEqual(status, 2)
        self.assertEqual(self.up_calls, [])
        self.assertEqual(self.evidence()["steps"][1]["cause"], COMPOSE_POLICY)

        clean_payload = {
            "services": {
                "a_pad": {"image": "nginx:1.27", "environment": {"BIG": padding}},
                "z_ok": {"image": "busybox:1.36"},
            },
        }
        self.config_handler = lambda argv, opts: _StubPopen(
            argv, returncode=0, out_bytes=json.dumps(clean_payload).encode("utf-8"), **opts,
        )
        status, _, _ = self.run_cli()
        self.assertEqual(status, 0)
        self.assertEqual(len(self.up_calls), 1)

    def test_shared_timeout_budget_across_config_listing_and_up(self):
        seen_timeouts = []
        now = [0.0]

        def fake_run_pg(argv, cwd, env, timeout, **kwargs):
            seen_timeouts.append((argv[:3], timeout))
            if argv[:3] == ["docker", "compose", "config"]:
                now[0] += 3.0
                return 0, b'{"services": {}}', b"", False, False
            if argv[:2] in (["docker", "ps"], ["docker", "network"], ["docker", "volume"], ["docker", "image"]):
                now[0] += 0.5
                return 0, b"", b"", False, False
            if argv[:3] == ["docker", "compose", "up"]:
                self.up_calls.append(list(argv))
                return 0, b"", b"", False, False
            return 0, b"", b"", False, False

        with patch("quickstart_replay.runner.time", SimpleNamespace(monotonic=lambda: now[0])), patch(
            "quickstart_replay.runner.run_process_group", side_effect=fake_run_pg,
        ):
            result = execute_plan(self.repo, self.plan(), step_timeout=20.0, run_timeout=100.0)

        self.assertEqual(result.status, PASS)
        up_entry = next(t for cmd, t in seen_timeouts if cmd == ["docker", "compose", "up"])
        # config took 3.0s and 8 listing commands took 4.0s -> up gets 13.0s remaining.
        self.assertAlmostEqual(up_entry, 13.0, places=5)

    def test_shared_timeout_exhausted_before_up_returns_error_without_up_for_step_and_run_limits(self):
        for label, step_t, run_t in (("step_timeout", 2.0, 100.0), ("run_timeout", 100.0, 2.0)):
            with self.subTest(label=label):
                self.up_calls.clear()
                now = [0.0]

                def fake_run_pg(argv, cwd, env, timeout, **kwargs):
                    if argv[:3] == ["docker", "compose", "config"]:
                        now[0] += 3.0
                        return 0, b'{"services": {}}', b"", False, False
                    if argv[:3] == ["docker", "compose", "up"]:
                        self.up_calls.append(list(argv))
                    return 0, b"", b"", False, False

                with patch("quickstart_replay.runner.time", SimpleNamespace(monotonic=lambda: now[0])), patch(
                    "quickstart_replay.runner.run_process_group", side_effect=fake_run_pg,
                ):
                    result = execute_plan(self.repo, self.plan(), step_timeout=step_t, run_timeout=run_t)

                self.assertEqual(self.up_calls, [])
                self.assertEqual(result.status, ERROR)
                self.assertEqual(result.steps[1].status, ERROR)
                self.assertEqual(result.steps[1].cause, INTERNAL_ERROR)

    def test_two_ups_blocked_second_cleans_up_first_and_ignores_own_project_resources(self):
        self.commit(
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            f"{COMPOSE}\n"
            f"{COMPOSE}\n"
            f"{CURL}\n"
            "```\n"
        )
        config_calls = [0]

        def config_for_two_ups(argv, options):
            config_calls[0] += 1
            if config_calls[0] == 1:
                payload = {"services": {"web": {"container_name": "own-ctr"}}}
            else:
                payload = {"services": {"web": {"container_name": "own-ctr", "privileged": True}}}
            return _StubPopen(argv, returncode=0, out_bytes=json.dumps(payload).encode("utf-8"), **options)

        def list_with_own_container(argv, options):
            if argv[:2] == ["docker", "ps"]:
                # Both unfiltered and project-filtered queries include "own-ctr" -> belongs to this run!
                return _StubPopen(argv, returncode=0, out_bytes=b"own-ctr\n", **options)
            return _StubPopen(argv, returncode=0, out_bytes=b"", **options)

        self.config_handler = config_for_two_ups
        self.list_handler = list_with_own_container

        status, output, errors = self.run_cli()

        self.assertEqual(status, 2)
        self.assertEqual(len(self.up_calls), 1)
        self.assertEqual(len(self.down_calls), 1)
        result = self.evidence()
        self.assertEqual(result["status"], BLOCKED)
        self.assertEqual([s["status"] for s in result["steps"]], [PASS, PASS, BLOCKED, PENDING])
        # own-ctr belonged to this run so only privileged is reported.
        self.assertEqual(result["steps"][2]["stderr"], "service web: privileged is enabled")

        # Incomplete cleanup after BLOCKED on second up exits 3.
        config_calls[0] = 0
        self.up_calls.clear()
        self.down_calls.clear()
        self.cleanup_remaining_stdout["ps"] = b"stuck-ctr\n"
        status, _, errors = self.run_cli()
        self.assertEqual(status, 3)
        self.assertIn("ERROR: cleanup incomplete", errors)

    def test_valid_config_over_8mib_returns_internal_error_without_up(self):
        prefix = b'{"services":{"web":{"image":"nginx:1.27","labels":{"pad":"'
        suffix = b'"}}}}'
        pad_len = (COMPOSE_CONFIG_LIMIT + 1) - len(prefix) - len(suffix)
        oversized_valid_json = prefix + (b"a" * pad_len) + suffix
        self.assertEqual(len(oversized_valid_json), COMPOSE_CONFIG_LIMIT + 1)
        self.config_handler = lambda argv, opts: _StubPopen(
            argv, returncode=0, out_bytes=oversized_valid_json, **opts,
        )

        status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(self.up_calls, [])
        result = self.evidence()
        self.assertEqual(result["status"], ERROR)
        self.assertIsNone(result["first_failure"])
        self.assertEqual(result["steps"][1]["status"], ERROR)
        self.assertEqual(result["steps"][1]["cause"], INTERNAL_ERROR)
        self.assertIn("8 MiB", result["steps"][1]["stderr"])
        self.assertIn("8 MiB", errors)

    def test_config_timeout_returns_internal_error_never_compose_config_without_up(self):
        self.config_handler = lambda argv, opts: _StubPopen(
            argv,
            returncode=1,
            err_bytes=b"COMPOSE_TIMEOUT_STDERR_SECRET",
            hang=True,
            **opts,
        )
        with patch("quickstart_replay.runner.TERMINATE_GRACE_SECONDS", 0.05):
            status, output, errors = self.run_cli("--step-timeout", "1", "--run-timeout", "10")

        self.assertEqual(status, 3)
        self.assertEqual(self.up_calls, [])
        self.assertNotIn("COMPOSE_TIMEOUT_STDERR_SECRET", errors)
        result = self.evidence()
        self.assertEqual(result["status"], ERROR)
        self.assertIsNone(result["first_failure"])
        self.assertEqual(result["steps"][1]["status"], ERROR)
        self.assertEqual(result["steps"][1]["cause"], INTERNAL_ERROR)
        self.assertNotEqual(result["steps"][1]["cause"], COMPOSE_CONFIG)
        self.assertNotIn("COMPOSE_TIMEOUT_STDERR_SECRET", result["steps"][1]["stderr"])

    def test_foreign_resources_without_project_label_block_before_up(self):
        cases = (
            (
                "containers",
                ["docker", "ps"],
                b"foreign-ctr\n",
                {"services": {"web": {"container_name": "foreign-ctr"}}},
                "container_name collides with an existing container",
            ),
            (
                "networks",
                ["docker", "network"],
                b"foreign-net\n",
                {"services": {"web": {}}, "networks": {"app": {"name": "foreign-net"}}},
                "network app: name collides with an existing network",
            ),
            (
                "volumes",
                ["docker", "volume"],
                b"foreign-vol\n",
                {"services": {"web": {}}, "volumes": {"data": {"name": "foreign-vol"}}},
                "volume data: name collides with an existing volume",
            ),
            (
                "images",
                ["docker", "image"],
                b"foreign-img:latest\n",
                {
                    "services": {
                        "web": {
                            "build": {"context": "https://github.com/example/repo.git"},
                            "image": "foreign-img",
                        },
                    },
                },
                "image collides with an existing image when build is set",
            ),
        )
        for kind, cmd_prefix, all_stdout, config_payload, expected_reason in cases:
            with self.subTest(kind=kind):
                self.up_calls.clear()
                self.down_calls.clear()
                self.config_handler = lambda argv, opts, p=config_payload: _StubPopen(
                    argv, returncode=0, out_bytes=json.dumps(p).encode("utf-8"), **opts,
                )

                def list_foreign(argv, opts, prefix=cmd_prefix, out=all_stdout):
                    if argv[:2] == prefix and "--filter" not in argv:
                        return _StubPopen(argv, returncode=0, out_bytes=out, **opts)
                    return _StubPopen(argv, returncode=0, out_bytes=b"", **opts)

                self.list_handler = list_foreign

                status, output, errors = self.run_cli()

                self.assertEqual(status, 2)
                self.assertEqual(self.up_calls, [])
                self.assertEqual(self.down_calls, [])
                result = self.evidence()
                self.assertEqual(result["status"], BLOCKED)
                self.assertIsNone(result["first_failure"])
                self.assertEqual(result["steps"][1]["status"], BLOCKED)
                self.assertEqual(result["steps"][1]["cause"], COMPOSE_POLICY)
                self.assertIn(expected_reason, result["steps"][1]["stderr"])


class StepTests(RepositoryTestCase):
    """Real processes, to exercise timeouts and output limits without stubs."""

    def setUp(self):
        super().setUp()
        real = patch("quickstart_replay.runner.subprocess.Popen", REAL_POPEN)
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


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_until_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


@unittest.skipUnless(os.name == "posix", "POSIX process group semantics required")
class ProcessTests(unittest.TestCase):
    """POSIX process-group isolation, termination, and non-blocking I/O without Git or Docker."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="qr-proc-")
        self.addCleanup(temporary.cleanup)
        self.workdir = Path(temporary.name)

    def _plan_for(self, argv: list[str]) -> Plan:
        return Plan(
            schema_version=1,
            repo=str(self.workdir),
            commit="0" * 40,
            readme="README.md",
            section="Quickstart (Linux)",
            profile="linux-bash",
            readme_sha256="0" * 64,
            steps=[Step(5, argv, 200)],
        )

    def _spawn_ignoring_grandchild_script(self, pid_file: Path) -> str:
        grandchild = (
            "import os, pathlib, signal, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
            "print('partial-before-kill', flush=True); "
            "time.sleep(60)"
        )
        return (
            "import subprocess, sys; "
            f"p = subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
            "p.wait()"
        )

    def test_grandchild_ignoring_sigterm_dies_after_timeout_and_preserves_partial_output(self):
        pid_file = self.workdir / "grandchild-timeout.pid"
        script = self._spawn_ignoring_grandchild_script(pid_file)
        plan = self._plan_for([sys.executable, "-c", script])

        with patch("quickstart_replay.runner.TERMINATE_GRACE_SECONDS", 0.2):
            result = execute_plan(self.workdir, plan, step_timeout=0.6)

        self.assertEqual(result.status, FAIL)
        self.assertEqual(result.first_failure, {"step": "01", "line": 5, "exit_code": None, "cause": TIMEOUT})
        self.assertIn("partial-before-kill", result.steps[0].stdout)
        self.assertTrue(pid_file.exists(), "grandchild did not start before timeout")
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.addCleanup(lambda: _pid_alive(grandchild_pid) and os.kill(grandchild_pid, signal.SIGKILL))
        self.assertTrue(_wait_until_dead(grandchild_pid), f"grandchild {grandchild_pid} survived timeout")

    def test_grandchild_ignoring_sigterm_dies_after_interruption_and_preserves_partial_output(self):
        pid_file = self.workdir / "grandchild-interrupt.pid"
        script = self._spawn_ignoring_grandchild_script(pid_file)
        plan = self._plan_for([sys.executable, "-c", script])
        stop_event = threading.Event()

        def trigger_interrupt():
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not pid_file.exists():
                time.sleep(0.05)
            time.sleep(0.1)
            stop_event.set()

        trigger = threading.Thread(target=trigger_interrupt, daemon=True)
        trigger.start()
        with patch("quickstart_replay.runner.TERMINATE_GRACE_SECONDS", 0.2):
            result = execute_plan(self.workdir, plan, step_timeout=10.0, stop_event=stop_event)
        trigger.join(timeout=2.0)

        self.assertEqual(result.status, "ERROR")
        self.assertIsNone(result.first_failure)
        self.assertEqual(result.steps[0].status, "ERROR")
        self.assertEqual(result.steps[0].cause, "interrupted")
        self.assertIn("partial-before-kill", result.steps[0].stdout)
        self.assertTrue(pid_file.exists(), "grandchild did not start before interruption")
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.addCleanup(lambda: _pid_alive(grandchild_pid) and os.kill(grandchild_pid, signal.SIGKILL))
        self.assertTrue(_wait_until_dead(grandchild_pid), f"grandchild {grandchild_pid} survived interruption")

    def test_descendant_holding_pipes_open_does_not_block_runner(self):
        pid_file = self.workdir / "holder.pid"
        holder = (
            "import os, pathlib, time; "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
            "time.sleep(15)"
        )
        parent = (
            "import subprocess, sys; "
            f"subprocess.Popen([sys.executable, '-c', {holder!r}], start_new_session=True); "
            "print('parent-finished', flush=True)"
        )
        plan = self._plan_for([sys.executable, "-c", parent])

        started = time.monotonic()
        result = execute_plan(self.workdir, plan, step_timeout=10.0)
        elapsed = time.monotonic() - started

        if pid_file.exists():
            holder_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.addCleanup(lambda: _pid_alive(holder_pid) and os.kill(holder_pid, signal.SIGKILL))

        self.assertEqual(result.status, PASS)
        self.assertIn("parent-finished", result.steps[0].stdout)
        self.assertLess(elapsed, 4.0)

    def test_cleanup_command_timeout_kills_child_ignoring_sigterm_and_does_not_hang_on_pipes(self):
        from quickstart_replay.compose import _run_isolated

        pid_file = self.workdir / "cleanup-child.pid"
        script = self._spawn_ignoring_grandchild_script(pid_file)
        started = time.monotonic()
        with patch("quickstart_replay.compose.TERMINATE_GRACE_SECONDS", 0.2):
            with self.assertRaises(subprocess.TimeoutExpired):
                _run_isolated([sys.executable, "-c", script], self.workdir, os.environ.copy(), 0.6)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 4.0)
        self.assertTrue(pid_file.exists(), "child did not start before timeout")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.addCleanup(lambda: _pid_alive(child_pid) and os.kill(child_pid, signal.SIGKILL))
        self.assertTrue(_wait_until_dead(child_pid), f"cleanup child {child_pid} survived timeout")


@unittest.skipUnless(os.name == "posix", "POSIX signal process-group semantics required")
class PreflightSignalTests(RepositoryTestCase):
    """Real CLI preflight signal test on POSIX with Git (kept outside ProcessTests)."""

    def test_sigint_to_process_group_during_git_clone_exits_3_without_blocked_or_run_json(self):
        temporary = tempfile.TemporaryDirectory(prefix="qr-sig-preflight-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        out = root / "out"
        tmp_root = root / "tmp"
        tmp_root.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        marker = root / "git-clone-started"
        plan_path = root / "plan.json"
        plan_path.write_text(json.dumps(asdict(self.plan())), encoding="utf-8")

        real_git = subprocess.check_output(["which", "git"], text=True).strip()
        git_wrapper = bin_dir / "git"
        git_wrapper.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "clone" ]; then\n'
            f'    printf started > "{marker}"\n'
            "    sleep 30\n"
            "    exit 130\n"
            "  fi\n"
            "done\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        git_wrapper.chmod(0o755)
        for tool in ("curl", "docker"):
            stub = bin_dir / tool
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)

        env = os.environ.copy()
        src = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src if not env.get("PYTHONPATH") else f"{src}{os.pathsep}{env['PYTHONPATH']}"
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["TMPDIR"] = str(tmp_root)

        proc = subprocess.Popen(
            [sys.executable, "-m", "quickstart_replay.cli", "run", "--plan", str(plan_path), "--out", str(out)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not marker.exists():
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "git clone did not start in time")
            os.killpg(proc.pid, signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)

        self.assertEqual(proc.returncode, 3, f"stdout={stdout!r} stderr={stderr!r}")
        self.assertIn("ERROR:", stderr)
        self.assertNotIn("BLOCKED:", stderr)
        self.assertFalse((out / "run.json").exists())
        leftover_dirs = [p for p in tmp_root.iterdir() if p.name.startswith("quickstart-replay-")]
        self.assertEqual(leftover_dirs, [])


if __name__ == "__main__":
    unittest.main()
