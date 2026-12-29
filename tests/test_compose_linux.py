import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _docker_labeled_resources(project: str) -> dict[str, list[str]]:
    label = f"label=com.docker.compose.project={project}"
    queries = {
        "containers": ["docker", "ps", "-a", "-q", "--filter", label],
        "networks": ["docker", "network", "ls", "-q", "--filter", label],
        "volumes": ["docker", "volume", "ls", "-q", "--filter", label],
        "images": ["docker", "image", "ls", "-q", "--filter", label],
    }
    found = {}
    for kind, argv in queries.items():
        completed = subprocess.run(argv, capture_output=True, text=True, check=True, timeout=15)
        found[kind] = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    return found


@unittest.skipUnless(sys.platform == "linux", "Linux Docker Compose integration tests")
class LinuxComposeIntegrationTests(unittest.TestCase):
    """End-to-end Compose isolation and cleanup tests on Linux with real Docker."""

    @classmethod
    def setUpClass(cls):
        # On Linux, missing Docker or Compose v2 must fail rather than skip.
        subprocess.run(["docker", "info"], capture_output=True, check=True, timeout=15)
        subprocess.run(["docker", "compose", "version", "--short"], capture_output=True, check=True, timeout=15)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="qr-linux-it-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.out = self.root / "out"
        self.plan_path = self.root / "plan.json"
        self.tmp_root = self.root / "tmp"
        self.tmp_root.mkdir()
        self.port = _free_port()

        # Start an unrelated second Compose project that must remain untouched.
        self.other_project = f"qr-other-{uuid.uuid4().hex[:12]}"
        self.other_dir = self.root / "other"
        self.other_dir.mkdir()
        (self.other_dir / "compose.yaml").write_text(
            "services:\n"
            "  keeper:\n"
            "    image: busybox:1.36\n"
            '    command: ["sh", "-c", "sleep 300"]\n',
            encoding="utf-8",
        )
        subprocess.run(
            ["docker", "compose", "-p", self.other_project, "up", "-d"],
            cwd=self.other_dir, capture_output=True, check=True, timeout=60,
        )
        self.addCleanup(self._cleanup_other_project)
        self.other_before = _docker_labeled_resources(self.other_project)
        self.assertTrue(self.other_before["containers"])

        self._git("init", "--quiet", "--template=")
        (self.repo / "demo").mkdir()

    def _cleanup_other_project(self):
        subprocess.run(
            ["docker", "compose", "-p", self.other_project, "down", "--volumes", "--timeout", "5"],
            cwd=self.other_dir, capture_output=True, check=False, timeout=30,
        )

    def _git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), "-c", "core.autocrlf=false", *args],
            stderr=subprocess.PIPE,
        )

    def _commit_fixture(
        self,
        *,
        readme: str,
        compose_yaml: str,
        include_env_example: bool = True,
        dockerfile: str | None = None,
    ):
        (self.repo / "README.md").write_text(readme, encoding="utf-8")
        (self.repo / "demo" / "compose.yaml").write_text(compose_yaml, encoding="utf-8")
        if dockerfile is not None:
            (self.repo / "demo" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        if include_env_example:
            (self.repo / "demo" / ".env.example").write_text("GREETING=ok\n", encoding="utf-8")
        self._git("add", "--", "README.md", "demo")
        self._git(
            "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--quiet", "--no-gpg-sign", "-m", "fixture",
        )

    def _cli_env(self):
        env = os.environ.copy()
        src = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src if not env.get("PYTHONPATH") else f"{src}{os.pathsep}{env['PYTHONPATH']}"
        env["TMPDIR"] = str(self.tmp_root)
        return env

    def _build_plan(self, section="Quickstart (Linux)"):
        completed = subprocess.run(
            [
                sys.executable, "-m", "quickstart_replay.cli", "plan",
                "--repo", str(self.repo), "--section", section, "--out", str(self.plan_path),
            ],
            env=self._cli_env(), capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def _assert_clean_after_run(self, project: str, before_git_status: bytes):
        self.assertEqual(
            _docker_labeled_resources(project),
            {"containers": [], "networks": [], "volumes": [], "images": []},
        )
        # Temporary checkout under TMPDIR must be deleted.
        leftover_dirs = [p for p in self.tmp_root.iterdir() if p.name.startswith("quickstart-replay-")]
        self.assertEqual(leftover_dirs, [])
        # Source repo untouched.
        self.assertEqual(self._git("status", "--porcelain"), before_git_status)
        # Second Compose project untouched.
        self.assertEqual(_docker_labeled_resources(self.other_project), self.other_before)

    def test_pass_isolates_and_cleans_up(self):
        dockerfile = (
            "FROM busybox:1.36\n"
            "RUN mkdir -p /www && echo ok > /www/health\n"
        )
        compose_yaml = (
            "services:\n"
            "  web:\n"
            "    build: .\n"
            "    env_file: .env\n"
            '    command: ["sh", "-c", "sleep 2 && exec httpd -f -p 8000 -h /www"]\n'
            "    volumes:\n"
            "      - appdata:/data\n"
            "    ports:\n"
            f'      - "127.0.0.1:{self.port}:8000"\n'
            "    healthcheck:\n"
            '      test: ["CMD", "wget", "-qO-", "http://127.0.0.1:8000/health"]\n'
            "      interval: 1s\n"
            "      timeout: 2s\n"
            "      retries: 15\n"
            "volumes:\n"
            "  appdata:\n"
        )
        readme = (
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            "cp .env.example .env\n"
            "docker compose up -d --build --wait --wait-timeout 30\n"
            f"curl --fail --silent --show-error http://127.0.0.1:{self.port}/health\n"
            "```\n"
        )
        self._commit_fixture(readme=readme, compose_yaml=compose_yaml, dockerfile=dockerfile)
        self._build_plan()
        before_status = self._git("status", "--porcelain")

        observed = {"image": False, "volume": False}
        stop_watch = threading.Event()

        def watch_resources():
            project = None
            while not stop_watch.is_set():
                preflight_file = self.out / "preflight.json"
                if project is None and preflight_file.exists():
                    try:
                        project = json.loads(preflight_file.read_text(encoding="utf-8"))["compose_project"]
                    except (OSError, ValueError, KeyError):
                        pass
                if project is not None:
                    image_out = subprocess.run(
                        ["docker", "image", "ls", "-q", f"{project}-web"],
                        capture_output=True, text=True, check=False, timeout=10,
                    ).stdout.strip()
                    if image_out:
                        observed["image"] = True
                    volumes = _docker_labeled_resources(project)["volumes"]
                    if volumes:
                        observed["volume"] = True
                    if observed["image"] and observed["volume"]:
                        return
                time.sleep(0.1)

        watcher = threading.Thread(target=watch_resources, daemon=True)
        watcher.start()
        try:
            completed = subprocess.run(
                [
                    sys.executable, "-m", "quickstart_replay.cli", "run",
                    "--plan", str(self.plan_path), "--out", str(self.out),
                ],
                env=self._cli_env(), capture_output=True, text=True, check=False, timeout=120,
            )
        finally:
            stop_watch.set()
            watcher.join(timeout=5)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
        project = run_data["compose_project"]
        self.assertEqual(run_data["status"], "PASS")
        self.assertEqual(run_data["cleanup"]["status"], "complete")
        self.assertTrue(observed["image"], "built image was not observed during the run")
        self.assertTrue(observed["volume"], "named volume was not observed during the run")
        remaining_image = subprocess.run(
            ["docker", "image", "ls", "-q", f"{project}-web"],
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout.strip()
        self.assertEqual(remaining_image, "", f"built image {project}-web was not removed")
        self._assert_clean_after_run(project, before_status)

    def test_missing_env_is_normal_fail_and_cleans_up(self):
        compose_yaml = (
            "services:\n"
            "  web:\n"
            "    image: busybox:1.36\n"
            "    env_file: .env\n"
            '    command: ["sh", "-c", "sleep 60"]\n'
        )
        readme = (
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            "docker compose up -d --wait --wait-timeout 15\n"
            f"curl --fail --silent --show-error http://127.0.0.1:{self.port}/health\n"
            "```\n"
        )
        self._commit_fixture(readme=readme, compose_yaml=compose_yaml)
        self._build_plan()
        before_status = self._git("status", "--porcelain")

        completed = subprocess.run(
            [
                sys.executable, "-m", "quickstart_replay.cli", "run",
                "--plan", str(self.plan_path), "--out", str(self.out),
            ],
            env=self._cli_env(), capture_output=True, text=True, check=False, timeout=120,
        )
        self.assertEqual(completed.returncode, 1, completed.stderr)
        run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["status"], "FAIL")
        self.assertEqual(run_data["first_failure"]["cause"], "compose_config")
        self.assertEqual(run_data["cleanup"]["status"], "complete")
        self._assert_clean_after_run(run_data["compose_project"], before_status)

    def test_wait_timeout_cleans_up_started_resources(self):
        compose_yaml = (
            "services:\n"
            "  unhealthy:\n"
            "    image: busybox:1.36\n"
            '    command: ["sh", "-c", "sleep 300"]\n'
            "    healthcheck:\n"
            '      test: ["CMD", "false"]\n'
            "      interval: 1s\n"
            "      timeout: 1s\n"
            "      retries: 100\n"
        )
        readme = (
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            "docker compose up -d --wait --wait-timeout 2\n"
            f"curl --fail --silent --show-error http://127.0.0.1:{self.port}/health\n"
            "```\n"
        )
        self._commit_fixture(readme=readme, compose_yaml=compose_yaml)
        self._build_plan()
        before_status = self._git("status", "--porcelain")

        completed = subprocess.run(
            [
                sys.executable, "-m", "quickstart_replay.cli", "run",
                "--plan", str(self.plan_path), "--out", str(self.out),
            ],
            env=self._cli_env(), capture_output=True, text=True, check=False, timeout=120,
        )
        self.assertEqual(completed.returncode, 1, completed.stderr)
        run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["status"], "FAIL")
        self.assertEqual(run_data["cleanup"]["status"], "complete")
        self._assert_clean_after_run(run_data["compose_project"], before_status)

    def test_sigint_to_real_cli_interrupts_and_cleans_up(self):
        compose_yaml = (
            "services:\n"
            "  slow:\n"
            "    image: busybox:1.36\n"
            '    command: ["sh", "-c", "sleep 300"]\n'
            "    healthcheck:\n"
            '      test: ["CMD", "false"]\n'
            "      interval: 1s\n"
            "      timeout: 1s\n"
            "      retries: 100\n"
        )
        readme = (
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            "docker compose up -d --wait --wait-timeout 60\n"
            f"curl --fail --silent --show-error http://127.0.0.1:{self.port}/health\n"
            "```\n"
        )
        self._commit_fixture(readme=readme, compose_yaml=compose_yaml)
        self._build_plan()
        before_status = self._git("status", "--porcelain")

        proc = subprocess.Popen(
            [
                sys.executable, "-m", "quickstart_replay.cli", "run",
                "--plan", str(self.plan_path), "--out", str(self.out),
            ],
            env=self._cli_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            # Wait for preflight READY so docker compose up has started.
            deadline = time.monotonic() + 30
            project = None
            while time.monotonic() < deadline:
                preflight_file = self.out / "preflight.json"
                if preflight_file.exists():
                    project = json.loads(preflight_file.read_text(encoding="utf-8"))["compose_project"]
                    # Wait briefly until a container appears for the project.
                    if _docker_labeled_resources(project)["containers"]:
                        break
                time.sleep(0.2)
            self.assertIsNotNone(project, "preflight did not complete before timeout")
            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        self.assertEqual(proc.returncode, 3, stderr)
        run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["status"], "ERROR")
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual(run_data["steps"][1]["status"], "ERROR")
        self.assertEqual(run_data["steps"][1]["cause"], "interrupted")
        self.assertEqual(run_data["steps"][2]["status"], "PENDING")
        self.assertEqual(run_data["cleanup"]["status"], "complete")
        self._assert_clean_after_run(run_data["compose_project"], before_status)

    def test_privileged_service_is_blocked_without_creating_resources(self):
        compose_yaml = (
            "services:\n"
            "  web:\n"
            "    image: busybox:1.36\n"
            "    privileged: true\n"
            '    command: ["sh", "-c", "sleep 60"]\n'
        )
        readme = (
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            "docker compose up -d --wait --wait-timeout 15\n"
            f"curl --fail --silent --show-error http://127.0.0.1:{self.port}/health\n"
            "```\n"
        )
        self._commit_fixture(readme=readme, compose_yaml=compose_yaml)
        self._build_plan()
        before_status = self._git("status", "--porcelain")

        completed = subprocess.run(
            [
                sys.executable, "-m", "quickstart_replay.cli", "run",
                "--plan", str(self.plan_path), "--out", str(self.out),
            ],
            env=self._cli_env(), capture_output=True, text=True, check=False, timeout=120,
        )
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("BLOCKED:", completed.stderr)
        run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["status"], "BLOCKED")
        self.assertIsNone(run_data["first_failure"])
        self.assertEqual(run_data["steps"][1]["status"], "BLOCKED")
        self.assertEqual(run_data["steps"][1]["cause"], "compose_policy")
        self.assertEqual(run_data["steps"][2]["status"], "PENDING")
        self.assertEqual(run_data["cleanup"]["status"], "complete")
        self._assert_clean_after_run(run_data["compose_project"], before_status)

    def test_colliding_container_name_is_blocked_and_leaves_foreign_container_intact(self):
        foreign_name = f"qr-foreign-{uuid.uuid4().hex[:12]}"
        subprocess.run(
            ["docker", "run", "-d", "--name", foreign_name, "busybox:1.36", "sleep", "300"],
            capture_output=True, check=True, timeout=30,
        )
        self.addCleanup(
            lambda: subprocess.run(
                ["docker", "rm", "-f", foreign_name],
                capture_output=True, check=False, timeout=15,
            )
        )
        before_id = subprocess.run(
            ["docker", "inspect", "-f", "{{.Id}} {{.State.Running}}", foreign_name],
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout.strip()

        compose_yaml = (
            "services:\n"
            "  web:\n"
            "    image: busybox:1.36\n"
            f"    container_name: {foreign_name}\n"
            '    command: ["sh", "-c", "sleep 60"]\n'
        )
        readme = (
            "## Quickstart (Linux)\n\n```bash\n"
            "cd demo\n"
            "docker compose up -d --wait --wait-timeout 15\n"
            f"curl --fail --silent --show-error http://127.0.0.1:{self.port}/health\n"
            "```\n"
        )
        self._commit_fixture(readme=readme, compose_yaml=compose_yaml)
        self._build_plan()
        before_status = self._git("status", "--porcelain")

        completed = subprocess.run(
            [
                sys.executable, "-m", "quickstart_replay.cli", "run",
                "--plan", str(self.plan_path), "--out", str(self.out),
            ],
            env=self._cli_env(), capture_output=True, text=True, check=False, timeout=120,
        )
        self.assertEqual(completed.returncode, 2, completed.stderr)
        run_data = json.loads((self.out / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_data["status"], "BLOCKED")
        self.assertEqual(run_data["steps"][1]["cause"], "compose_policy")
        after_id = subprocess.run(
            ["docker", "inspect", "-f", "{{.Id}} {{.State.Running}}", foreign_name],
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout.strip()
        self.assertEqual(after_id, before_id)
        self._assert_clean_after_run(run_data["compose_project"], before_status)


if __name__ == "__main__":
    unittest.main()
