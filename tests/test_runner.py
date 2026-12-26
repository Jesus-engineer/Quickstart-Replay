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
from quickstart_replay.runner import FAIL, OUTPUT_LIMIT, PASS, PENDING, RUN_TIMEOUT, TIMEOUT, execute_plan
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
