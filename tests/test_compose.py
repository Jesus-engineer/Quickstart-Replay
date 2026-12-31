import io
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quickstart_replay.cli import main
from quickstart_replay.compose import (
    CLEANUP_COMPLETE,
    CLEANUP_INCOMPLETE,
    CLEANUP_PENDING,
    COMPOSE_PROJECT_LABEL,
    cleanup_compose_project,
    compose_project_name,
    recovery_command,
)
from quickstart_replay.runner import ERROR, FAIL, INTERRUPTED, PASS, PENDING, RUN_TIMEOUT, START_ERROR, TIMEOUT
from test_plan import CURL, PreflightTestCase

COMPOSE = "docker compose up -d --wait --wait-timeout 60"
REAL_POPEN = subprocess.Popen


class FakePopen:
    """Minimal Popen double that writes bytes to the caller's stdout/stderr file objects."""

    def __init__(self, argv, *, returncode=0, out_bytes=b"", err_bytes=b"", wait_hook=None, **options):
        self.argv = list(argv)
        self.options = options
        self.returncode = returncode
        self._wait_hook = wait_hook
        self.pid = 424242
        self._done = False
        self.terminated = False
        self.killed = False
        if options.get("stdout") is not None and out_bytes:
            options["stdout"].write(out_bytes)
            options["stdout"].flush()
        if options.get("stderr") is not None and err_bytes:
            options["stderr"].write(err_bytes)
            options["stderr"].flush()

    def poll(self):
        return self.returncode if self._done else None

    def wait(self, timeout=None):
        if self._wait_hook is not None and not self._done:
            self._wait_hook(self, timeout)
        self._done = True
        return self.returncode

    def terminate(self):
        self.terminated = True
        self._done = True

    def kill(self):
        self.killed = True
        self._done = True


class ComposeUnitTests(unittest.TestCase):
    def test_project_name_uses_run_id_prefix(self):
        self.assertEqual(compose_project_name("abc123"), "quickstart-replay-abc123")

    def test_cleanup_runs_down_from_empty_dir_and_inspects_by_exact_label(self):
        commands = []
        cwds = []

        def fake_run(argv, workdir, env, timeout):
            commands.append(argv)
            cwd = Path(workdir)
            cwds.append((cwd, list(cwd.iterdir())))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        project = "quickstart-replay-deadbeef"
        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project(project, {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(result.status, CLEANUP_COMPLETE)
        self.assertEqual(result.project, project)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.remaining, {"containers": [], "networks": [], "volumes": [], "images": [], "checkout": []})
        self.assertEqual(
            commands[0],
            ["docker", "compose", "-p", project, "down", "--volumes", "--rmi", "local", "--timeout", "10"],
        )
        # Empty directory outside any checkout
        self.assertEqual(cwds[0][1], [])
        label_filter = f"label={COMPOSE_PROJECT_LABEL}={project}"
        self.assertEqual(
            commands[1:],
            [
                ["docker", "ps", "-a", "-q", "--filter", label_filter],
                ["docker", "network", "ls", "-q", "--filter", label_filter],
                ["docker", "volume", "ls", "-q", "--filter", label_filter],
                ["docker", "image", "ls", "-q", "--filter", label_filter],
            ],
        )
        for argv in commands:
            self.assertNotIn("prune", argv)

    def test_cleanup_repeats_down_once_when_resources_remain(self):
        commands = []
        ps_calls = 0

        def fake_run(argv, workdir, env, timeout):
            nonlocal ps_calls
            commands.append(argv)
            if argv[:2] == ["docker", "ps"]:
                ps_calls += 1
                if ps_calls == 1:
                    return SimpleNamespace(returncode=0, stdout=b"cid-1\n", stderr=b"")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        project = "quickstart-replay-retry1"
        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project(project, {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(result.status, CLEANUP_COMPLETE)
        down_calls = [cmd for cmd in commands if cmd[:2] == ["docker", "compose"] and "down" in cmd]
        self.assertEqual(len(down_calls), 2)

    def test_cleanup_is_incomplete_when_resources_still_remain_after_retry(self):
        def fake_run(argv, workdir, env, timeout):
            if argv[:2] == ["docker", "ps"]:
                return SimpleNamespace(returncode=0, stdout=b"stuck-container\n", stderr=b"")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        project = "quickstart-replay-stuck1"
        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project(project, {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(result.status, CLEANUP_INCOMPLETE)
        self.assertEqual(result.remaining["containers"], ["stuck-container"])

    def test_cleanup_is_incomplete_when_inspection_fails(self):
        def fake_run(argv, workdir, env, timeout):
            if argv[:3] == ["docker", "network", "ls"]:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"daemon unreachable")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        project = "quickstart-replay-inspectfail"
        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project(project, {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(result.status, CLEANUP_INCOMPLETE)
        self.assertTrue(any("daemon unreachable" in err for err in result.errors))

    def test_cleanup_uses_own_timeouts_independent_of_run_timeout(self):
        seen_timeouts = []

        def fake_run(argv, workdir, env, timeout):
            seen_timeouts.append(timeout)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            cleanup_compose_project(
                "quickstart-replay-timeouts", {"PATH": "/usr/bin"}, run_down=True,
                down_timeout=25.0, inspect_timeout=12.0,
            )

        self.assertEqual(seen_timeouts, [25.0, 12.0, 12.0, 12.0, 12.0])

    def test_cleanup_treats_no_config_file_with_zero_remaining_as_complete(self):
        def fake_run(argv, workdir, env, timeout):
            if argv[:2] == ["docker", "compose"]:
                return SimpleNamespace(returncode=14, stdout=b"", stderr=b"no configuration file provided: not found")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project("quickstart-replay-noenv", {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(result.status, CLEANUP_COMPLETE)
        self.assertEqual(result.errors, [])

    def test_first_down_fails_and_second_clears_everything_is_complete_with_recorded_error(self):
        down_calls = 0
        ps_calls = 0

        def fake_run(argv, workdir, env, timeout):
            nonlocal down_calls, ps_calls
            if argv[:2] == ["docker", "compose"]:
                down_calls += 1
                if down_calls == 1:
                    return SimpleNamespace(returncode=1, stdout=b"", stderr=b"transient daemon hiccup")
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            if argv[:2] == ["docker", "ps"]:
                ps_calls += 1
                if ps_calls == 1:
                    return SimpleNamespace(returncode=0, stdout=b"cid-retry\n", stderr=b"")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project("quickstart-replay-recovered", {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(down_calls, 2)
        self.assertEqual(result.status, CLEANUP_COMPLETE)
        self.assertEqual(result.remaining, {"containers": [], "networks": [], "volumes": [], "images": [], "checkout": []})
        self.assertTrue(any("transient daemon hiccup" in err for err in result.errors))

    def test_down_error_with_verified_zero_remaining_is_complete_with_recorded_error(self):
        def fake_run(argv, workdir, env, timeout):
            if argv[:2] == ["docker", "compose"]:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"down returned error")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with patch("quickstart_replay.compose._run_isolated", side_effect=fake_run):
            result = cleanup_compose_project("quickstart-replay-downerr", {"PATH": "/usr/bin"}, run_down=True)

        self.assertEqual(result.status, CLEANUP_COMPLETE)
        self.assertTrue(any("down returned error" in err for err in result.errors))

    def test_cleanup_falls_back_to_existing_dir_when_empty_dir_creation_fails(self):
        seen_dirs = []

        def fake_run(argv, workdir, env, timeout):
            seen_dirs.append(Path(workdir))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        checkout_dir = Path(tempfile.gettempdir()) / "fake-checkout-dir"
        with patch("quickstart_replay.compose.TemporaryDirectory", side_effect=OSError("No space left on device")), patch(
            "quickstart_replay.compose._run_isolated", side_effect=fake_run,
        ):
            result = cleanup_compose_project(
                "quickstart-replay-nodir", {"PATH": "/usr/bin"}, run_down=True, checkout=checkout_dir,
            )

        self.assertEqual(result.status, CLEANUP_COMPLETE)
        self.assertTrue(seen_dirs)
        for used in seen_dirs:
            self.assertTrue(used.is_dir())
            self.assertNotEqual(used.resolve(), checkout_dir.resolve())
        self.assertTrue(any("No space left on device" in err for err in result.errors))


class ComposeRunIntegrationUnitTests(PreflightTestCase):
    """CLI + runner unit tests without Docker covering isolation, order, signals, and cleanup."""

    def setUp(self):
        super().setUp()
        self.step_calls = []
        self.step_envs = []
        self.docker_cleanup_calls = []
        self.compose_exit = 0
        self.compose_stderr = b""
        self.compose_error = None
        self.compose_wait_hook = None
        self.curl_exit = 0
        self.cleanup_down_result = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        self.cleanup_remaining_stdout = {"ps": b"", "network": b"", "volume": b"", "image": b""}
        self.cleanup_inspect_error = None
        self.on_cleanup_down = None

        def fake_popen(argv, **options):
            if argv[0] in {"git", "cp"}:
                return REAL_POPEN(argv, **options)
            if argv[:3] == ["docker", "compose", "config"]:
                return FakePopen(argv, returncode=0, out_bytes=b'{"services": {}}', **options)
            if argv[:2] in (["docker", "ps"], ["docker", "network"], ["docker", "volume"], ["docker", "image"]):
                return FakePopen(argv, returncode=0, out_bytes=b"", **options)
            self.step_calls.append(list(argv))
            self.step_envs.append(dict(options.get("env") or {}))
            if argv[:3] == ["docker", "compose", "up"]:
                if self.compose_error is not None:
                    raise self.compose_error(argv, options)
                return FakePopen(
                    argv, returncode=self.compose_exit, err_bytes=self.compose_stderr,
                    wait_hook=self.compose_wait_hook, **options,
                )
            if argv[0] == "curl":
                return FakePopen(argv, returncode=self.curl_exit, **options)
            return FakePopen(argv, returncode=0, **options)

        def fake_compose_run(argv, workdir, env, timeout):
            self.docker_cleanup_calls.append((list(argv), Path(workdir)))
            if argv[:2] == ["docker", "compose"]:
                if self.on_cleanup_down is not None:
                    self.on_cleanup_down(argv, {"cwd": workdir, "env": env, "timeout": timeout})
                return self.cleanup_down_result
            if self.cleanup_inspect_error is not None:
                return self.cleanup_inspect_error
            resource = argv[1]
            return SimpleNamespace(returncode=0, stdout=self.cleanup_remaining_stdout.get(resource, b""), stderr=b"")

        popen_patch = patch("quickstart_replay.runner.subprocess.Popen", side_effect=fake_popen)
        cleanup_patch = patch("quickstart_replay.compose._run_isolated", side_effect=fake_compose_run)
        popen_patch.start()
        cleanup_patch.start()
        self.addCleanup(popen_patch.stop)
        self.addCleanup(cleanup_patch.stop)

    def run_cli(self, *extra):
        self.save(asdict(self.plan()))
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out), *extra])
        return status, output.getvalue(), errors.getvalue()

    def read_json(self, name):
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def test_unique_project_in_env_and_evidence_without_changing_argv(self):
        with patch("quickstart_replay.cli.new_run_id", return_value="11223344aabbccdd"):
            status, output, errors = self.run_cli()

        project = "quickstart-replay-11223344aabbccdd"
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(self.step_calls[0], COMPOSE.split())
        self.assertEqual(self.step_envs[0]["COMPOSE_PROJECT_NAME"], project)
        self.assertIn(project, output.splitlines()[0])

        preflight = self.read_json("preflight.json")
        run_data = self.read_json("run.json")
        self.assertEqual(preflight["run_id"], "11223344aabbccdd")
        self.assertEqual(preflight["compose_project"], project)
        self.assertEqual(run_data["run_id"], "11223344aabbccdd")
        self.assertEqual(run_data["compose_project"], project)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)
        self.assertEqual(run_data["cleanup"]["project"], project)

    def test_cleanup_order_writes_pending_prints_fail_runs_down_updates_run_json_then_deletes_checkout(self):
        self.compose_exit, self.compose_stderr = 1, b"env file .env not found"
        events = []
        original_write = None

        import quickstart_replay.cli as cli_module
        original_write = cli_module._write_json

        def record_write(path, payload):
            if path.name == "run.json":
                events.append(("write_run", payload["cleanup"]["status"]))
            return original_write(path, payload)

        def record_down(argv, options):
            events.append(("compose_down", Path(options["cwd"]).exists()))

        self.on_cleanup_down = record_down

        class TrackingTempDir(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                events.append(("delete_checkout", True))
                return super().__exit__(exc, value, tb)

        with patch("quickstart_replay.cli._write_json", side_effect=record_write), patch(
            "quickstart_replay.runner.TemporaryDirectory", TrackingTempDir,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 1)
        self.assertIn("FAIL:", errors)
        self.assertEqual(
            events,
            [
                ("write_run", CLEANUP_PENDING),
                ("compose_down", True),
                ("write_run", CLEANUP_COMPLETE),
                ("delete_checkout", True),
            ],
        )

    def test_compose_cleanup_failure_after_pass_exits_3_and_preserves_pass_in_run_json(self):
        self.cleanup_remaining_stdout["ps"] = b"orphan-container-1\n"

        with patch("quickstart_replay.cli.new_run_id", return_value="passfailcleanup"):
            status, output, errors = self.run_cli()

        project = "quickstart-replay-passfailcleanup"
        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertIn("ERROR:", errors)
        self.assertIn("orphan-container-1", errors)
        self.assertIn(recovery_command(project), errors)

        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], PASS)
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertEqual(run_data["cleanup"]["remaining"]["containers"], ["orphan-container-1"])

    def test_compose_cleanup_failure_after_fail_exits_3_and_preserves_fail_and_first_failure(self):
        self.compose_exit, self.compose_stderr = 1, b"boom"
        self.cleanup_remaining_stdout["network"] = b"orphan-net-1\n"

        with patch("quickstart_replay.cli.new_run_id", return_value="failfailcleanup"):
            status, output, errors = self.run_cli()

        project = "quickstart-replay-failfailcleanup"
        self.assertEqual(status, 3)
        self.assertIn("FAIL:", errors)
        self.assertIn("ERROR:", errors)
        self.assertIn("orphan-net-1", errors)
        self.assertIn(recovery_command(project), errors)

        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], FAIL)
        self.assertEqual(run_data["first_failure"], {"step": "02", "line": 5, "exit_code": 1, "cause": "exit_code"})
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertEqual(run_data["cleanup"]["remaining"]["networks"], ["orphan-net-1"])

    def test_inspection_failure_marks_cleanup_incomplete_and_exits_3(self):
        self.cleanup_inspect_error = SimpleNamespace(returncode=1, stdout=b"", stderr=b"cannot connect to docker")

        status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertIn("ERROR:", errors)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], PASS)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertTrue(run_data["cleanup"]["errors"])

    def test_interruption_sets_error_interrupted_restores_handlers_and_ignores_second_signal_in_cleanup(self):
        before_sigint = signal.getsignal(signal.SIGINT)
        before_sigterm = signal.getsignal(signal.SIGTERM)
        second_signal_sent = []

        def send_sigint(proc, timeout):
            signal.raise_signal(signal.SIGINT)
            raise subprocess.TimeoutExpired(proc.argv, timeout)

        def send_second_signal_during_cleanup(argv, options):
            second_signal_sent.append(True)
            signal.raise_signal(signal.SIGINT)

        self.compose_wait_hook = send_sigint
        self.on_cleanup_down = send_second_signal_during_cleanup

        status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(signal.getsignal(signal.SIGINT), before_sigint)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before_sigterm)
        self.assertTrue(second_signal_sent)
        self.assertIn("ERROR:", errors)

        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], ERROR)
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual(run_data["steps"][0]["status"], PASS)
        self.assertEqual(run_data["steps"][1]["status"], ERROR)
        self.assertEqual(run_data["steps"][1]["cause"], INTERRUPTED)
        self.assertEqual(run_data["steps"][2]["status"], PENDING)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)

    def test_checkout_deletion_failure_adds_path_to_remaining_and_updates_run_json(self):
        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise PermissionError("cannot remove temporary checkout")

        with patch("quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], PASS)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertEqual(len(run_data["cleanup"]["remaining"]["checkout"]), 1)

    def test_checkout_deletion_runtime_error_after_pass_exits_3_and_records_incomplete_cleanup(self):
        created_dirs = []

        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_dirs.append(Path(self.name))

            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise RuntimeError("cannot remove temporary checkout")

        with patch("quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertEqual(len(created_dirs), 1)
        checkout_path = str(created_dirs[0] / "checkout")
        self.assertFalse(created_dirs[0].exists())
        self.assertIn(checkout_path, errors)
        self.assertIn("RuntimeError: cannot remove temporary checkout", errors)
        self.assertNotIn("Traceback", errors)

        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], PASS)
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual([step["status"] for step in run_data["steps"]], [PASS, PASS, PASS])
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertEqual(run_data["cleanup"]["remaining"]["checkout"], [checkout_path])
        self.assertEqual(run_data["cleanup"]["errors"], ["checkout cleanup: RuntimeError: cannot remove temporary checkout"])

    def test_checkout_deletion_runtime_error_after_fail_preserves_fail_and_first_failure(self):
        self.compose_exit, self.compose_stderr = 1, b"boom"
        created_dirs = []

        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_dirs.append(Path(self.name))

            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise RuntimeError("cannot remove temporary checkout")

        with patch("quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(len(created_dirs), 1)
        checkout_path = str(created_dirs[0] / "checkout")
        self.assertFalse(created_dirs[0].exists())
        self.assertIn("FAIL:", errors)
        self.assertIn(checkout_path, errors)
        self.assertIn("RuntimeError: cannot remove temporary checkout", errors)
        self.assertNotIn("Traceback", errors)

        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], FAIL)
        self.assertEqual(run_data["first_failure"], {"step": "02", "line": 5, "exit_code": 1, "cause": "exit_code"})
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertEqual(run_data["cleanup"]["remaining"]["checkout"], [checkout_path])
        self.assertEqual(run_data["cleanup"]["errors"], ["checkout cleanup: RuntimeError: cannot remove temporary checkout"])

    def test_checkout_deletion_runtime_error_after_blocked_preflight_exits_3_without_run_json(self):
        from quickstart_replay.plan import PlanBlocked

        created_dirs = []

        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_dirs.append(Path(self.name))

            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise RuntimeError("cannot remove preflight checkout")

        with patch("quickstart_replay.runner._check_compose", side_effect=PlanBlocked("Docker Compose is unavailable")), patch(
            "quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(len(created_dirs), 1)
        self.assertFalse(created_dirs[0].exists())
        self.assertFalse((self.out / "run.json").exists())
        self.assertFalse((self.out / "preflight.json").exists())
        self.assertNotIn("Traceback", errors)
        self.assertEqual(errors, "ERROR: preflight checkout: RuntimeError: cannot remove preflight checkout\n")

    def test_checkout_deletion_runtime_error_after_preflight_write_failure_includes_checkout_path(self):
        created_dirs = []

        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_dirs.append(Path(self.name))

            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise RuntimeError("cannot remove checkout after write failure")

        with patch("quickstart_replay.cli._safe_write_json", return_value=3), patch(
            "quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(len(created_dirs), 1)
        checkout_path = str(created_dirs[0] / "checkout")
        self.assertFalse(created_dirs[0].exists())
        self.assertFalse((self.out / "run.json").exists())
        self.assertNotIn("Traceback", errors)
        self.assertIn("ERROR: checkout cleanup: RuntimeError: cannot remove checkout after write failure", errors)
        self.assertIn(checkout_path, errors)

    def test_checkout_deletion_oserror_preserves_exact_messages_with_and_without_cleanup(self):
        from quickstart_replay.plan import PlanBlocked

        created_dirs = []

        class FailingCleanupTemporaryDirectory(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_dirs.append(Path(self.name))

            def __exit__(self, exc, value, tb):
                super().__exit__(exc, value, tb)
                raise PermissionError("cannot remove temporary checkout")

        with self.subTest(case="with_cleanup"):
            with patch("quickstart_replay.cli.new_run_id", return_value="oserrorcleanup"), patch(
                "quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory,
            ):
                status, output, errors = self.run_cli()

            self.assertEqual(status, 3)
            checkout_path = str(created_dirs[-1] / "checkout")
            self.assertFalse(created_dirs[-1].exists())
            project = "quickstart-replay-oserrorcleanup"
            self.assertEqual(
                errors,
                f"ERROR: cleanup incomplete for project {project}; "
                f"remaining: checkout={checkout_path}; "
                "errors: checkout cleanup: cannot remove temporary checkout; "
                f"recovery: {recovery_command(project)}\n",
            )
            run_data = self.read_json("run.json")
            self.assertEqual(run_data["cleanup"]["errors"], ["checkout cleanup: cannot remove temporary checkout"])

        with self.subTest(case="without_cleanup_preflight_blocked"):
            with patch("quickstart_replay.runner._check_compose", side_effect=PlanBlocked("Docker Compose is unavailable")), patch(
                "quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory,
            ):
                status, output, errors = self.run_cli()

            self.assertEqual(status, 3)
            self.assertFalse(created_dirs[-1].exists())
            self.assertEqual(errors, "ERROR: preflight checkout: cannot remove temporary checkout\n")

        with self.subTest(case="without_cleanup_preflight_write_failure"):
            with patch("quickstart_replay.cli._safe_write_json", return_value=3), patch(
                "quickstart_replay.runner.TemporaryDirectory", FailingCleanupTemporaryDirectory,
            ):
                status, output, errors = self.run_cli()

            self.assertEqual(status, 3)
            self.assertFalse(created_dirs[-1].exists())
            self.assertEqual(errors, "ERROR: checkout cleanup: cannot remove temporary checkout\n")

    def test_start_error_and_timeouts_all_run_cleanup_when_compose_up_was_attempted(self):
        self.compose_error = lambda argv, options: FileNotFoundError(2, "No such file", argv[0])
        status, _, _ = self.run_cli()
        self.assertEqual(status, 1)
        self.assertEqual(self.read_json("run.json")["first_failure"]["cause"], START_ERROR)
        self.assertTrue(any(cmd[:2] == ["docker", "compose"] for cmd, _ in self.docker_cleanup_calls))

        self.compose_error = None
        self.docker_cleanup_calls.clear()

        def hang_forever(proc, timeout):
            raise subprocess.TimeoutExpired(proc.argv, timeout)

        self.compose_wait_hook = hang_forever
        status, _, _ = self.run_cli("--step-timeout", "1", "--run-timeout", "60")
        self.assertEqual(status, 1)
        self.assertEqual(self.read_json("run.json")["first_failure"]["cause"], TIMEOUT)
        self.assertTrue(any(cmd[:2] == ["docker", "compose"] for cmd, _ in self.docker_cleanup_calls))

        self.docker_cleanup_calls.clear()
        status, _, _ = self.run_cli("--step-timeout", "60", "--run-timeout", "1")
        self.assertEqual(status, 1)
        self.assertEqual(self.read_json("run.json")["first_failure"]["cause"], RUN_TIMEOUT)
        self.assertTrue(any(cmd[:2] == ["docker", "compose"] for cmd, _ in self.docker_cleanup_calls))

    def test_error_preparing_cleanup_still_runs_down_before_deleting_checkout(self):
        events = []
        self.on_cleanup_down = lambda argv, options: events.append("compose_down")

        class TrackingTempDir(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                events.append("delete_checkout")
                return super().__exit__(exc, value, tb)

        with patch("quickstart_replay.compose.TemporaryDirectory", side_effect=OSError("disk full")), patch(
            "quickstart_replay.runner.TemporaryDirectory", TrackingTempDir,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 0)
        self.assertEqual(events, ["compose_down", "delete_checkout"])
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)
        self.assertTrue(any("disk full" in err for err in run_data["cleanup"]["errors"]))

    def test_internal_error_starting_step_after_up_runs_down_before_deleting_checkout(self):
        events = []
        self.on_cleanup_down = lambda argv, options: events.append("compose_down")

        class TrackingTempDir(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                events.append("delete_checkout")
                return super().__exit__(exc, value, tb)

        real_temp_file = tempfile.TemporaryFile
        calls = 0

        def fail_on_curl_temp_file(*args, **kwargs):
            nonlocal calls
            calls += 1
            # Step 2 (compose up) opens 2 temp files; fail on step 3 (curl).
            if calls >= 3:
                raise OSError("No space left on device")
            return real_temp_file(*args, **kwargs)

        with patch("quickstart_replay.runner.TemporaryFile", side_effect=fail_on_curl_temp_file), patch(
            "quickstart_replay.runner.TemporaryDirectory", TrackingTempDir,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(events, ["compose_down", "delete_checkout"])
        self.assertIn("ERROR:", errors)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], ERROR)
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual(run_data["steps"][0]["status"], PASS)
        self.assertEqual(run_data["steps"][1]["status"], PASS)
        self.assertEqual(run_data["steps"][2]["status"], ERROR)
        self.assertEqual(run_data["steps"][2]["cause"], "internal_error")
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)

    def test_unexpected_exception_during_step_runs_down_before_deleting_checkout(self):
        events = []
        self.on_cleanup_down = lambda argv, options: events.append("compose_down")

        class TrackingTempDir(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                events.append("delete_checkout")
                return super().__exit__(exc, value, tb)

        import quickstart_replay.runner as runner_module
        real_run_step = runner_module._run_step

        def boom_on_curl(directory, step, result, env, timeout, **kwargs):
            if step.argv[0] == "curl":
                raise RuntimeError("unexpected runner crash")
            return real_run_step(directory, step, result, env, timeout, **kwargs)

        with patch("quickstart_replay.runner._run_step", side_effect=boom_on_curl), patch(
            "quickstart_replay.runner.TemporaryDirectory", TrackingTempDir,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(events, ["compose_down", "delete_checkout"])
        self.assertIn("ERROR:", errors)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], ERROR)
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual(run_data["steps"][1]["status"], PASS)
        self.assertEqual(run_data["steps"][2]["status"], ERROR)
        self.assertEqual(run_data["steps"][2]["cause"], "internal_error")
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)

    def test_run_json_write_failure_still_runs_down_before_deleting_checkout_and_exits_3(self):
        events = []
        self.on_cleanup_down = lambda argv, options: events.append("compose_down")

        class TrackingTempDir(tempfile.TemporaryDirectory):
            def __exit__(self, exc, value, tb):
                events.append("delete_checkout")
                return super().__exit__(exc, value, tb)

        import quickstart_replay.cli as cli_module
        real_write_json = cli_module._write_json

        def fail_run_json(path, payload):
            if path.name == "run.json":
                raise OSError("disk full writing run.json")
            return real_write_json(path, payload)

        with patch("quickstart_replay.cli._write_json", side_effect=fail_run_json), patch(
            "quickstart_replay.runner.TemporaryDirectory", TrackingTempDir,
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertEqual(events, ["compose_down", "delete_checkout"])
        self.assertIn("ERROR:", errors)

    def test_recovered_down_error_does_not_change_pass_exit_code(self):
        self.cleanup_down_result = SimpleNamespace(returncode=1, stdout=b"", stderr=b"recoverable down error")

        status, output, errors = self.run_cli()

        self.assertEqual(status, 0)
        self.assertIn("PASS:", output)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)
        self.assertTrue(any("recoverable down error" in err for err in run_data["cleanup"]["errors"]))

    def test_signal_during_preflight_exits_3_error_without_blocked_or_run_json(self):
        from quickstart_replay.plan import PlanBlocked

        def interrupt_during_checkout(source, commit, checkout, env):
            signal.raise_signal(signal.SIGINT)
            raise PlanBlocked("Git clone failed: interrupted")

        with patch("quickstart_replay.runner._checkout_commit", side_effect=interrupt_during_checkout):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertIn("ERROR:", errors)
        self.assertNotIn("BLOCKED:", errors)
        self.assertFalse((self.out / "run.json").exists())
        self.assertEqual(self.step_calls, [])

    def test_all_compose_down_calls_isolate_project_without_file_flags_or_compose_file_env(self):
        for mode, temp_dir_error in (("normal", None), ("fallback", OSError("disk full"))):
            with self.subTest(mode=mode):
                down_calls = []

                def record_down(argv, options):
                    down_calls.append((list(argv), dict(options["env"])))
                    self.cleanup_remaining_stdout["ps"] = b"cid-1\n" if len(down_calls) == 1 else b""

                self.on_cleanup_down = record_down
                self.cleanup_remaining_stdout["ps"] = b""

                with ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, {"COMPOSE_FILE": "/tmp/external-compose.yaml"}))
                    if temp_dir_error is not None:
                        stack.enter_context(
                            patch("quickstart_replay.compose.TemporaryDirectory", side_effect=temp_dir_error),
                        )
                    status, output, errors = self.run_cli()

                self.assertEqual(status, 0, errors)
                self.assertEqual(len(down_calls), 2)
                project = self.read_json("run.json")["compose_project"]
                for argv, env in down_calls:
                    self.assertIn("-p", argv)
                    p_index = argv.index("-p")
                    self.assertLess(p_index + 1, len(argv))
                    self.assertEqual(argv[p_index + 1], project)
                    self.assertNotIn("-f", argv)
                    self.assertNotIn("--file", argv)
                    self.assertFalse(any(arg.startswith("--file=") for arg in argv))
                    self.assertNotIn("COMPOSE_FILE", env)

    def test_unexpected_exception_in_compose_down_records_error_runs_inspection_and_exits_3(self):
        def crash_on_down(argv, options):
            raise RuntimeError("unexpected down crash")

        self.on_cleanup_down = crash_on_down
        self.cleanup_remaining_stdout["ps"] = b"leaked-cid\n"

        with patch("quickstart_replay.cli.new_run_id", return_value="downcrash123"):
            status, output, errors = self.run_cli()

        project = "quickstart-replay-downcrash123"
        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertIn(recovery_command(project), errors)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], PASS)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        self.assertEqual(run_data["cleanup"]["remaining"]["containers"], ["leaked-cid"])
        self.assertTrue(any("unexpected down crash" in err for err in run_data["cleanup"]["errors"]))

    def test_cleanup_fallback_survives_cwd_file_not_found_and_runs_down(self):
        down_calls = []
        self.on_cleanup_down = lambda argv, options: down_calls.append(list(argv))

        with patch("quickstart_replay.compose.TemporaryDirectory", side_effect=OSError("disk full")), patch(
            "quickstart_replay.compose.Path.cwd", side_effect=FileNotFoundError("cwd removed"),
        ):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 0, errors)
        self.assertEqual(len(down_calls), 1)
        run_data = self.read_json("run.json")
        self.assertIs(run_data["interrupted"], False)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)

    def test_cleanup_temp_dir_deletion_failure_marks_incomplete_with_path_and_recovery_command(self):
        created_dirs = []

        class FailingCleanupDir(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_dirs.append(self.name)

            def cleanup(self):
                super().cleanup()
                raise PermissionError("cannot remove cleanup dir")

            def __exit__(self, exc, value, tb):
                self.cleanup()

        with patch("quickstart_replay.compose.TemporaryDirectory", FailingCleanupDir), patch(
            "quickstart_replay.cli.new_run_id", return_value="cleandirfail",
        ):
            status, output, errors = self.run_cli()

        project = "quickstart-replay-cleandirfail"
        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertEqual(len(created_dirs), 1)
        self.assertIn(created_dirs[0], errors)
        self.assertIn(recovery_command(project), errors)
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], PASS)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
        all_remaining = [item for items in run_data["cleanup"]["remaining"].values() for item in items]
        self.assertIn(created_dirs[0], all_remaining)

    def test_signal_after_failed_step_preserves_fail_and_first_failure_records_interrupted_and_exits_3(self):
        self.compose_exit, self.compose_stderr = 1, b"compose failed"

        def fail_then_signal(proc, timeout):
            signal.raise_signal(signal.SIGINT)

        self.compose_wait_hook = fail_then_signal

        status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertIn("FAIL:", errors)
        self.assertIn("interrupted", errors.lower())
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], FAIL)
        self.assertEqual(run_data["first_failure"], {"step": "02", "line": 5, "exit_code": 1, "cause": "exit_code"})
        self.assertIs(run_data["interrupted"], True)
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)

    def test_signal_after_last_passing_step_sets_error_records_interrupted_and_exits_3(self):
        import quickstart_replay.runner as runner_module
        real_run_step = runner_module._run_step

        def signal_after_curl(directory, step, result, env, timeout, **kwargs):
            step_result = real_run_step(directory, step, result, env, timeout, **kwargs)
            if step.argv[0] == "curl":
                signal.raise_signal(signal.SIGINT)
            return step_result

        with patch("quickstart_replay.runner._run_step", side_effect=signal_after_curl):
            status, output, errors = self.run_cli()

        self.assertEqual(status, 3)
        self.assertNotIn("PASS:", output)
        self.assertIn("ERROR:", errors)
        self.assertIn("interrupted", errors.lower())
        run_data = self.read_json("run.json")
        self.assertEqual(run_data["status"], ERROR)
        self.assertIsNone(run_data["first_failure"])
        self.assertIs(run_data["interrupted"], True)
        self.assertEqual([step["status"] for step in run_data["steps"]], [PASS, PASS, PASS])
        self.assertEqual(run_data["cleanup"]["status"], CLEANUP_COMPLETE)


class ComposeDiskFullCleanupTests(PreflightTestCase):
    """Tests exercising real _run_isolated when TemporaryFile fails during cleanup (no real Docker)."""

    def test_cli_runs_down_with_devnull_when_cleanup_temp_files_fail_and_exits_3(self):
        real_temp_file = tempfile.TemporaryFile

        for fail_on_call in (1, 2):
            with self.subTest(fail_on_cleanup_temp_file=fail_on_call):
                docker_calls = []
                in_cleanup = False
                cleanup_temp_calls = 0

                def fake_popen(argv, **options):
                    nonlocal in_cleanup
                    if argv[0] in {"git", "cp"}:
                        return REAL_POPEN(argv, **options)
                    if argv[:3] == ["docker", "compose", "config"]:
                        return FakePopen(argv, returncode=0, out_bytes=b'{"services": {}}', **options)
                    if not in_cleanup and argv[:2] in (["docker", "ps"], ["docker", "network"], ["docker", "volume"], ["docker", "image"]):
                        return FakePopen(argv, returncode=0, out_bytes=b"", **options)
                    if argv[:3] == ["docker", "compose", "up"]:
                        return FakePopen(argv, returncode=0, **options)
                    if argv[0] == "curl":
                        in_cleanup = True
                        return FakePopen(argv, returncode=0, **options)
                    docker_calls.append((list(argv), options.get("stdout"), options.get("stderr")))
                    return FakePopen(argv, returncode=0, **options)

                def fake_compose_temp_file(*args, **kwargs):
                    nonlocal cleanup_temp_calls
                    if in_cleanup:
                        cleanup_temp_calls += 1
                        if cleanup_temp_calls >= fail_on_call:
                            raise OSError("No space left on device")
                    return real_temp_file(*args, **kwargs)

                self.save(asdict(self.plan()))
                output, errors = io.StringIO(), io.StringIO()
                with patch("quickstart_replay.runner.subprocess.Popen", side_effect=fake_popen), patch(
                    "quickstart_replay.compose.subprocess.Popen", side_effect=fake_popen,
                ), patch("quickstart_replay.compose.TemporaryFile", side_effect=fake_compose_temp_file), patch(
                    "quickstart_replay.compose.TemporaryDirectory", side_effect=OSError("No space left on device"),
                ), redirect_stdout(output), redirect_stderr(errors):
                    status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

                self.assertEqual(status, 3)
                run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
                project = run_data["compose_project"]
                self.assertEqual(run_data["status"], PASS)
                self.assertEqual(run_data["cleanup"]["status"], CLEANUP_INCOMPLETE)
                self.assertIn(recovery_command(project), errors.getvalue())
                self.assertTrue(
                    any("capture" in err.lower() or "output" in err.lower() for err in run_data["cleanup"]["errors"]),
                    run_data["cleanup"]["errors"],
                )
                down_calls = [call for call in docker_calls if call[0][:2] == ["docker", "compose"] and "down" in call[0]]
                self.assertEqual(len(down_calls), 1, f"expected 1 down call, got {docker_calls}")
                argv, stdout_target, stderr_target = down_calls[0]
                self.assertIn("-p", argv)
                self.assertEqual(argv[argv.index("-p") + 1], project)
                self.assertEqual(stdout_target, subprocess.DEVNULL)
                self.assertEqual(stderr_target, subprocess.DEVNULL)
                # Inspections must never discard output or run Popen after TemporaryFile fails.
                inspect_calls = [call for call in docker_calls if call[0][:2] != ["docker", "compose"]]
                self.assertEqual(inspect_calls, [])

    def test_timeout_applies_to_down_when_temp_files_fail(self):
        down_timeout = 0.15
        spawned = []
        killpg_calls = []
        wait_cap_errors = []
        wait_calls = 0
        started = time.monotonic()

        def hang(proc, timeout):
            nonlocal wait_calls
            wait_calls += 1
            if timeout is None:
                wait_cap_errors.append("down waited without a timeout")
                raise RuntimeError(wait_cap_errors[-1])
            if wait_calls > 25 or (time.monotonic() - started) > 1.0:
                wait_cap_errors.append(
                    f"down exceeded down_timeout={down_timeout}s cap ({wait_calls} waits)"
                )
                raise RuntimeError(wait_cap_errors[-1])
            time.sleep(min(timeout, 0.02))
            raise subprocess.TimeoutExpired(proc.argv, timeout)

        def fake_popen(argv, **options):
            proc = FakePopen(argv, wait_hook=hang, **options)
            spawned.append((list(argv), proc, dict(options)))
            return proc

        def fake_killpg(pgid, sig):
            killpg_calls.append((pgid, sig))
            proc = spawned[0][1]
            if sig == signal.SIGKILL:
                proc._done = True
                return
            if sig == 0 and proc._done:
                raise ProcessLookupError(pgid)

        with ExitStack() as stack:
            stack.enter_context(
                patch("quickstart_replay.compose.TemporaryDirectory", side_effect=OSError("No space left on device")),
            )
            stack.enter_context(
                patch("quickstart_replay.compose.TemporaryFile", side_effect=OSError("No space left on device")),
            )
            stack.enter_context(patch("quickstart_replay.compose.subprocess.Popen", side_effect=fake_popen))
            stack.enter_context(patch("quickstart_replay.compose.TERMINATE_GRACE_SECONDS", 0.05))
            if os.name == "posix":
                stack.enter_context(patch("quickstart_replay.compose.os.killpg", side_effect=fake_killpg))
            result = cleanup_compose_project(
                "quickstart-replay-diskfull-timeout",
                {"PATH": "/usr/bin"},
                run_down=True,
                down_timeout=down_timeout,
                inspect_timeout=0.15,
            )
        elapsed = time.monotonic() - started

        self.assertEqual(wait_cap_errors, [], f"timeout was not enforced: {wait_cap_errors}")
        self.assertLess(elapsed, 1.0)
        self.assertEqual(result.status, CLEANUP_INCOMPLETE)
        self.assertEqual(len(spawned), 1)
        argv, proc, options = spawned[0]
        self.assertEqual(argv[:4], ["docker", "compose", "-p", "quickstart-replay-diskfull-timeout"])
        self.assertEqual(options.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(options.get("stderr"), subprocess.DEVNULL)
        if os.name == "posix":
            self.assertIs(options.get("start_new_session"), True)
            self.assertTrue(killpg_calls)
            self.assertTrue(all(pgid == proc.pid for pgid, _ in killpg_calls), killpg_calls)
            signals_sent = [sig for _, sig in killpg_calls]
            self.assertIn(signal.SIGTERM, signals_sent)
            self.assertIn(signal.SIGKILL, signals_sent)
            self.assertLess(signals_sent.index(signal.SIGTERM), signals_sent.index(signal.SIGKILL))
        else:
            self.assertTrue(proc.terminated)
        self.assertTrue(any("timed out" in err for err in result.errors), result.errors)
        self.assertTrue(
            any("capture" in err.lower() or "output" in err.lower() for err in result.errors),
            result.errors,
        )


if __name__ == "__main__":
    unittest.main()
