import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from quickstart_replay.cli import main
from quickstart_replay.plan import PlanBlocked, build_plan


CURL = "curl --fail --silent --show-error http://127.0.0.1:18080/health"
README = f"## Quickstart (Linux)\n\n```bash\ncd demo\ndocker compose up -d --wait --wait-timeout 60\n{CURL}\n```\n"


class PlanTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
