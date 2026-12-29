import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quickstart_replay.cli import main
from quickstart_replay.plan import PlanBlocked, build_plan
from quickstart_replay.runner import _check_compose, _checkout_commit, prepare_run


CURL = "curl --fail --silent --show-error http://127.0.0.1:18080/health"
README = f"## Quickstart (Linux)\n\n```bash\ncd demo\ndocker compose up -d --wait --wait-timeout 60\n{CURL}\n```\n"


class RepositoryTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git("init", "--quiet", "--template=")
        (self.repo / "demo").mkdir()
        (self.repo / "demo" / "source file").write_text("example", encoding="utf-8")
        self.readme = self.repo / "README.md"
        self.commit(README)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), "-c", "core.autocrlf=false", *args], stderr=subprocess.PIPE,
        )

    def commit(self, document):
        self.readme.write_bytes(document.encode("utf-8"))
        self.git("add", "--", "README.md", "demo")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--quiet", "--no-gpg-sign", "-m", "README")
        return self.git("rev-parse", "HEAD").decode().strip()

    def plan(self, ref="HEAD", section="Quickstart (Linux)", expect_status=200):
        return build_plan(self.repo, ref, "README.md", section, expect_status)


class PlanTests(RepositoryTestCase):
    def test_cli_reads_a_commit_even_when_readme_has_local_edits(self):
        base_commit = self.git("rev-parse", "HEAD").decode().strip()
        self.commit(README.replace("18080", "18081"))
        self.readme.write_text("Uncommitted content", encoding="utf-8")
        before = self.git("status", "--porcelain")
        output = self.repo / "evidence" / "plan.json"

        self.assertEqual(main([
            "plan", "--repo", str(self.repo / "demo"), "--ref", base_commit,
            "--section", "Quickstart (Linux)", "--expect-status", "204", "--out", str(output),
        ]), 0)

        plan = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(plan["commit"], base_commit)
        self.assertEqual(plan["readme_sha256"], hashlib.sha256(README.encode()).hexdigest())
        self.assertEqual(plan["profile"], "linux-bash")
        self.assertEqual([step["line"] for step in plan["steps"]], [4, 5, 6])
        self.assertEqual(plan["steps"][-1]["argv"], CURL.split())
        self.assertEqual(plan["steps"][-1]["expected_status"], 204)
        self.assertEqual(self.readme.read_text(encoding="utf-8"), "Uncommitted content")
        self.assertEqual(self.git("status", "--porcelain", "--", "README.md", "demo"), before)

    def test_preserves_source_lines_across_fences_and_subheadings(self):
        self.commit((
            "Quickstart (Linux)\n------------------\n\n"
            "See the commands below.\n\n"
            "- Configure the app:\n\n"
            "  ~~~sh\n  cd demo\n  # development settings\n\n"
            '  cp "source file" .env # local settings\n  cp .env backup.env\n  ~~~\n\n'
            "### Probe\n\n```bash\n"
            "docker compose up --wait --wait-timeout=60\n"
            "curl -fsS 'http://[::1]:18080/health?ready=true&detail=1'\n```\n\n"
            "## Windows\n\n```powershell\nGet-Location\n```\n"
        ).replace("\n", "\r\n"))

        plan = self.plan()

        self.assertEqual([step.line for step in plan.steps], [9, 12, 13, 19, 20])
        self.assertEqual(plan.steps[1].argv, ["cp", "source file", ".env"])
        self.assertEqual(plan.steps[-1].expected_status, 200)

    def test_ambiguous_section_exits_blocked_without_output(self):
        self.commit(README + "\n" + README)
        output = self.repo / "plan.json"
        errors = io.StringIO()

        with redirect_stderr(errors):
            status = main(["plan", "--repo", str(self.repo), "--section", "Quickstart (Linux)", "--out", str(output)])

        self.assertEqual(status, 2)
        self.assertIn("BLOCKED: README.md: section 'Quickstart (Linux)' is ambiguous (lines 1, 9)", errors.getvalue())
        self.assertFalse(output.exists())

    def test_missing_heading_and_missing_http_step_are_blocked(self):
        with self.assertRaisesRegex(PlanBlocked, "section 'Quickstart' was not found"):
            self.plan(section="Quickstart")
        self.commit(README.replace(CURL, ""))
        with self.assertRaisesRegex(PlanBlocked, "must document a curl check"):
            self.plan()

    def test_unsupported_fence_is_blocked(self):
        self.commit(README.replace("```bash", "```powershell"))
        with self.assertRaisesRegex(PlanBlocked, r"README\.md:3:.*fenced as bash or sh"):
            self.plan()

    def test_unsupported_commands_keep_the_original_line_number(self):
        for command, reason in (
            ("cd ../..", "escapes the checkout"),
            ("cp 'source file' ../.git/config", "Git metadata"),
            ("docker compose up --privileged", "unsupported docker compose up argument"),
            ("docker compose up web", "unsupported docker compose up argument"),
            ("docker compose up -d web", "unsupported docker compose up argument"),
            ("docker compose up --profile", "unsupported docker compose up argument"),
            ("docker compose up --profile dbg", "unsupported docker compose up argument"),
            ("docker compose --profile dbg up", "expected cd, cp, docker compose up, or curl"),
            ("docker compose up --wait-timeout=0", "positive integer"),
            ("curl http://example.com/health", "explicit loopback"),
            ("curl -L http://localhost/health", "accepts only"),
            ("curl http://localhost/health | cat", "unsupported shell syntax"),
            ('cp "$(echo file)" .env', "unsupported shell syntax"),
        ):
            with self.subTest(command=command):
                self.commit(README.replace(CURL, command))
                with self.assertRaisesRegex(PlanBlocked, rf"README\.md:6:.*{reason}"):
                    self.plan()

    def test_rejects_tracked_symlinks_even_when_no_link_exists_in_the_worktree(self):
        self.readme.write_bytes(README.replace("cd demo", "cd link").encode("utf-8"))
        self.git("add", "README.md")
        object_id = self.git("rev-parse", "HEAD:demo/source file").decode().strip()
        self.git("update-index", "--add", "--cacheinfo", f"120000,{object_id},link")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--quiet", "--no-gpg-sign", "-m", "Link")

        with self.assertRaisesRegex(PlanBlocked, r"README\.md:4:.*symlink or submodule"):
            self.plan()


class PreflightTestCase(RepositoryTestCase):
    """Linux preflight with the host tools and the Compose probe replaced by stubs."""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)
        self.plan_path = self.scratch / "plan.json"
        self.out = self.scratch / "run"
        linux = patch("quickstart_replay.runner.sys", SimpleNamespace(platform="linux"))
        tools = patch("quickstart_replay.runner.shutil.which", return_value="/usr/bin/tool")
        compose = patch("quickstart_replay.runner._check_compose")
        self.addCleanup(linux.stop)
        self.addCleanup(tools.stop)
        self.addCleanup(compose.stop)
        linux.start()
        self.which = tools.start()
        self.compose = compose.start()

    def save(self, document):
        self.plan_path.write_text(json.dumps(document), encoding="utf-8")


class PreflightTests(PreflightTestCase):
    def test_checks_out_pinned_commit_without_local_changes_and_removes_the_clone(self):
        plan = self.plan(expect_status=204)
        self.save(asdict(plan))
        self.commit(README.replace("18080", "18081"))
        self.readme.write_text("Local edits", encoding="utf-8")
        (self.repo / "demo" / ".env").write_text("local settings", encoding="utf-8")
        before = self.git("status", "--porcelain")

        with prepare_run(self.plan_path) as (checkout, verified):
            self.assertEqual(verified, plan)
            self.assertEqual((checkout / "README.md").read_bytes(), README.encode())
            self.assertFalse((checkout / "demo" / ".env").exists())
            self.assertFalse((checkout / ".git" / "objects" / "info" / "alternates").exists())
            head = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "--abbrev-ref", "HEAD"])
            self.assertEqual(head.strip(), b"HEAD")

        self.assertFalse(checkout.parent.exists())
        self.assertEqual(self.git("status", "--porcelain"), before)

    def test_fetches_an_unreferenced_commit_from_the_local_repository(self):
        branch = self.git("symbolic-ref", "--short", "HEAD").decode().strip()
        self.git("checkout", "--detach", "HEAD")
        local_commit = self.commit(README.replace("18080", "18081"))
        self.save(asdict(self.plan()))
        self.git("checkout", branch)

        with prepare_run(self.plan_path) as (checkout, plan):
            self.assertEqual(plan.commit, local_commit)
            self.assertIn("18081/health", (checkout / "README.md").read_text(encoding="utf-8"))

    def test_cli_records_ready_after_preflight(self):
        plan = self.plan()
        self.save(asdict(plan))
        # Later tests cover execution; here every Quickstart command is assumed to succeed.
        steps = patch("quickstart_replay.runner._run_step", side_effect=lambda *args, **options: replace(args[2], status="PASS"))
        cleanup = patch(
            "quickstart_replay.compose._run_isolated",
            return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
        )
        with steps, cleanup, redirect_stdout(io.StringIO()) as output:
            status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

        self.assertEqual(status, 0)
        self.assertIn(f"READY: preflight passed for {plan.commit}", output.getvalue())
        evidence = json.loads((self.out / "preflight.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence["status"], "READY")
        self.assertEqual(evidence["commit"], plan.commit)
        self.assertEqual(evidence["readme_sha256"], plan.readme_sha256)
        self.compose.assert_called_once()

    def test_altered_plan_exits_blocked_before_probing_compose(self):
        plan = self.plan()
        for field, value, message in (
            ("readme_sha256", "0" * 64, "README digest differs"),
            ("steps", [asdict(plan.steps[-1]) | {"argv": ["echo", "altered"]}], "does not match the steps"),
            ("profile", "powershell", "unsupported plan profile"),
            ("commit", "HEAD", "must pin a full Git commit ID"),
        ):
            with self.subTest(field=field), redirect_stderr(io.StringIO()) as errors:
                self.save(asdict(plan) | {field: value})
                status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])
                self.assertEqual(status, 2)
                self.assertIn("BLOCKED: preflight: ", errors.getvalue())
                self.assertIn(message, errors.getvalue())

        self.assertFalse(self.out.exists())
        self.compose.assert_not_called()

    def test_detects_a_readme_changed_in_the_checkout_and_cleans_up(self):
        self.save(asdict(self.plan()))
        workspaces = []

        def change_readme(source, commit, checkout, env):
            _checkout_commit(source, commit, checkout, env)
            workspaces.append(checkout.parent)
            (checkout / "README.md").write_text("Changed during checkout", encoding="utf-8")

        with patch("quickstart_replay.runner._checkout_commit", side_effect=change_readme):
            with self.assertRaisesRegex(PlanBlocked, "README digest differs"):
                with prepare_run(self.plan_path):
                    self.fail("modified checkout was accepted")

        self.assertFalse(workspaces[0].exists())
        self.compose.assert_not_called()

    def test_missing_tool_is_identified_before_cloning(self):
        self.save(asdict(self.plan()))
        self.which.side_effect = lambda tool, path: None if tool == "curl" else "/usr/bin/tool"
        with patch("quickstart_replay.runner._checkout_commit") as checkout:
            with self.assertRaisesRegex(PlanBlocked, "required executable 'curl' was not found"):
                with prepare_run(self.plan_path):
                    self.fail("missing curl was accepted")
        checkout.assert_not_called()

    def test_windows_is_blocked_at_preflight(self):
        self.save(asdict(self.plan()))
        with patch("quickstart_replay.runner.sys", SimpleNamespace(platform="win32")):
            with self.assertRaisesRegex(PlanBlocked, "requires a Linux host"):
                with prepare_run(self.plan_path):
                    self.fail("Windows was accepted for linux-bash")

    def test_compose_probe_instantiates_no_services(self):
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(list(argv))
            if argv[:3] == ["docker", "compose", "version"]:
                return SimpleNamespace(returncode=0, stdout=b"v5.7.1\n", stderr=b"")
            if argv[:3] == ["docker", "compose", "config"]:
                payload = {
                    "services": {
                        "probe": {
                            "build": {"context": "/tmp/probe/x"},
                            "volumes": [
                                {"type": "bind", "source": "/tmp/probe/x", "target": "/a"},
                                {"type": "bind", "source": "/home/user/x", "target": "/b"},
                            ],
                        },
                    },
                }
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")
            if argv[:3] == ["docker", "context", "inspect"]:
                payload = [{"Endpoints": {"docker": {"Host": "unix:///var/run/docker.sock"}}}]
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")
            raise AssertionError(f"unexpected command: {argv}")

        with patch("quickstart_replay.runner.subprocess.run", side_effect=fake_run):
            _check_compose(self.scratch, {"PATH": "/usr/bin"})

        self.assertEqual(
            seen,
            [
                ["docker", "compose", "version", "--short"],
                ["docker", "compose", "config", "--format", "json"],
                ["docker", "context", "inspect"],
            ],
        )

    def test_compose_v1_is_rejected(self):
        with patch("quickstart_replay.runner.subprocess.run") as run:
            run.return_value.stdout = b"1.29.2\n"
            with self.assertRaisesRegex(PlanBlocked, "Docker Compose 2.24.0 or later is required; found 1.29.2"):
                _check_compose(self.scratch, {"PATH": "/usr/bin"})

    def test_preflight_blocks_compose_versions_below_2_24_0_or_unreadable(self):
        real_run = subprocess.run
        self.save(asdict(self.plan()))
        cases = (
            ("2.9.0", "found 2.9.0"),
            ("2.23.3", "found 2.23.3"),
            ("not-a-version\nextra detail line", "not-a-version extra detail line"),
        )
        for raw_version, expected_fragment in cases:
            def fake_run(argv, **kwargs):
                if argv[0] == "git":
                    return real_run(argv, **kwargs)
                if argv[:3] == ["docker", "compose", "version"]:
                    return SimpleNamespace(returncode=0, stdout=f"{raw_version}\n".encode("utf-8"), stderr=b"")
                raise AssertionError(f"unexpected command after rejected version: {argv}")

            with self.subTest(version=raw_version), patch(
                "quickstart_replay.runner._check_compose", side_effect=_check_compose,
            ), patch(
                "quickstart_replay.runner.subprocess.run", side_effect=fake_run,
            ), patch("quickstart_replay.cli.execute_plan") as exec_plan, redirect_stderr(io.StringIO()) as errors:
                status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

            self.assertEqual(status, 2)
            err_text = errors.getvalue()
            self.assertIn("Docker Compose 2.24.0 or later is required", err_text)
            self.assertIn(expected_fragment, err_text)
            self.assertEqual(len(err_text.strip().splitlines()), 1)
            self.assertFalse((self.out / "run.json").exists())
            exec_plan.assert_not_called()

    def test_preflight_accepts_compose_versions_2_24_0_and_later(self):
        valid_probe = {
            "services": {
                "probe": {
                    "build": {"context": "/tmp/probe/x"},
                    "volumes": [
                        {"type": "bind", "source": "/tmp/probe/x", "target": "/a"},
                        {"type": "bind", "source": "/home/user/x", "target": "/b"},
                    ],
                },
            },
        }
        valid_ctx = [{"Endpoints": {"docker": {"Host": "unix:///var/run/docker.sock"}}}]
        for accepted in ("2.24.0", "2.38.2", "5.7.1", "v2.38.2", "2.24.6-desktop.1"):
            def fake_run(argv, **kwargs):
                if argv[:3] == ["docker", "compose", "version"]:
                    return SimpleNamespace(returncode=0, stdout=f"{accepted}\n".encode("utf-8"), stderr=b"")
                if argv[:3] == ["docker", "compose", "config"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(valid_probe).encode("utf-8"), stderr=b"")
                if argv[:3] == ["docker", "context", "inspect"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(valid_ctx).encode("utf-8"), stderr=b"")
                raise AssertionError(f"unexpected command: {argv}")

            with self.subTest(version=accepted), patch("quickstart_replay.runner.subprocess.run", side_effect=fake_run):
                _check_compose(self.scratch, {"PATH": "/usr/bin"})

    def test_preflight_blocks_unsupported_compose_config_json(self):
        real_run = subprocess.run
        self.save(asdict(self.plan()))
        for config_result in (
            SimpleNamespace(returncode=1, stdout=b"", stderr=b"unknown flag: --format"),
            SimpleNamespace(returncode=0, stdout=b"not-json", stderr=b""),
            SimpleNamespace(returncode=0, stdout=b"{}", stderr=b""),
        ):
            def fake_run(argv, **kwargs):
                if argv[0] == "git":
                    return real_run(argv, **kwargs)
                if argv[:3] == ["docker", "compose", "version"]:
                    return SimpleNamespace(returncode=0, stdout=b"v2.24.0\n", stderr=b"")
                if argv[:3] == ["docker", "compose", "config"]:
                    return config_result
                raise AssertionError(f"unexpected command: {argv}")

            with self.subTest(config_result=config_result), patch(
                "quickstart_replay.runner._check_compose", side_effect=_check_compose,
            ), patch(
                "quickstart_replay.runner.subprocess.run", side_effect=fake_run,
            ), patch("quickstart_replay.cli.execute_plan") as exec_plan, redirect_stderr(io.StringIO()) as errors:
                status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

            self.assertEqual(status, 2)
            self.assertIn(
                "this Docker Compose version (v2.24.0) does not support `config --format json`; upgrade it",
                errors.getvalue(),
            )
            self.assertFalse((self.out / "run.json").exists())
            exec_plan.assert_not_called()

    def test_preflight_blocks_unresolved_paths_in_compose_config_json(self):
        real_run = subprocess.run
        self.save(asdict(self.plan()))
        cases = (
            ("build.context", "./x", "/tmp/probe/x", "/home/user/x"),
            ("relative bind", "/tmp/probe/x", "./x", "/home/user/x"),
            ("tilde bind", "/tmp/probe/x", "/tmp/probe/x", "~/x"),
        )
        for label, build_ctx, bind_rel, bind_tilde in cases:
            payload = {
                "services": {
                    "probe": {
                        "build": {"context": build_ctx},
                        "volumes": [
                            {"type": "bind", "source": bind_rel, "target": "/a"},
                            {"type": "bind", "source": bind_tilde, "target": "/b"},
                        ],
                    },
                },
            }

            def fake_run(argv, **kwargs):
                if argv[0] == "git":
                    return real_run(argv, **kwargs)
                if argv[:3] == ["docker", "compose", "version"]:
                    return SimpleNamespace(returncode=0, stdout=b"v2.24.0\n", stderr=b"")
                if argv[:3] == ["docker", "compose", "config"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")
                raise AssertionError(f"unexpected command: {argv}")

            with self.subTest(label=label), patch(
                "quickstart_replay.runner._check_compose", side_effect=_check_compose,
            ), patch(
                "quickstart_replay.runner.subprocess.run", side_effect=fake_run,
            ), patch("quickstart_replay.cli.execute_plan") as exec_plan, redirect_stderr(io.StringIO()) as errors:
                status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

            self.assertEqual(status, 2)
            self.assertIn(
                "this Docker Compose version (v2.24.0) does not resolve paths in `config --format json`; upgrade it",
                errors.getvalue(),
            )
            self.assertFalse((self.out / "run.json").exists())
            exec_plan.assert_not_called()

    def test_preflight_blocks_remote_or_uninspectable_docker_context(self):
        real_run = subprocess.run
        self.save(asdict(self.plan()))
        valid_probe = {
            "services": {
                "probe": {
                    "build": {"context": "/tmp/probe/x"},
                    "volumes": [
                        {"type": "bind", "source": "/tmp/probe/x", "target": "/a"},
                        {"type": "bind", "source": "/home/user/x", "target": "/b"},
                    ],
                },
            },
        }
        cases = (
            ("tcp", SimpleNamespace(returncode=0, stdout=json.dumps([{"Endpoints": {"docker": {"Host": "tcp://10.0.0.5:2376"}}}]).encode("utf-8"), stderr=b"")),
            ("ssh", SimpleNamespace(returncode=0, stdout=json.dumps([{"Endpoints": {"docker": {"Host": "ssh://user@host"}}}]).encode("utf-8"), stderr=b"")),
            ("inspect_error", SimpleNamespace(returncode=1, stdout=b"", stderr=b"context error")),
        )
        for label, inspect_result in cases:
            def fake_run(argv, **kwargs):
                if argv[0] == "git":
                    return real_run(argv, **kwargs)
                if argv[:3] == ["docker", "compose", "version"]:
                    return SimpleNamespace(returncode=0, stdout=b"v2.38.2\n", stderr=b"")
                if argv[:3] == ["docker", "compose", "config"]:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(valid_probe).encode("utf-8"), stderr=b"")
                if argv[:3] == ["docker", "context", "inspect"]:
                    return inspect_result
                raise AssertionError(f"unexpected command: {argv}")

            with self.subTest(label=label), patch(
                "quickstart_replay.runner._check_compose", side_effect=_check_compose,
            ), patch(
                "quickstart_replay.runner.subprocess.run", side_effect=fake_run,
            ), patch("quickstart_replay.cli.execute_plan") as exec_plan, redirect_stderr(io.StringIO()) as errors:
                status = main(["run", "--plan", str(self.plan_path), "--out", str(self.out)])

            self.assertEqual(status, 2)
            self.assertIn("BLOCKED: preflight:", errors.getvalue())
            self.assertIn("unix://", errors.getvalue())
            self.assertFalse((self.out / "run.json").exists())
            exec_plan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
