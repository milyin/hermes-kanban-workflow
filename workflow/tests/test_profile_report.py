"""Verify publication against a controlled GitHub-style Wiki readback."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from profile_history import begin, history, record_reference
import profile_report
from workprompts import initialize, register


class ProfileReportTest(unittest.TestCase):
    def test_wiki_publication_binds_the_exact_section_and_survives_retry(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / ".hermes-local"
            project = initialize(root / "project")
            register(home, project)
            (project / "repositories.yaml").write_text(
                "repositories:\n  example/project:\n    base_branch: main\n"
            )
            wiki = root / "wiki"
            wiki.mkdir()
            env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
            git = ["git", "-C", str(wiki), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
            subprocess.run([*git, "init", "-b", "master"], env=env, check=True, capture_output=True)
            original = begin(home, "custom-audit", "manual", "one")
            other = begin(home, "custom-audit", "manual", "two")
            (wiki / "Planning.md").write_text(
                f"## Older report\n\nEarlier evidence.\n\n## Workflow turn {original}\n\nSynthetic planning report.\n"
            )
            subprocess.run([*git, "add", "Planning.md"], env=env, check=True)
            subprocess.run([*git, "commit", "-m", "Publish fixture report"], env=env, check=True, capture_output=True)
            revision = subprocess.check_output([*git, "rev-parse", "HEAD"], env=env, text=True).strip()
            run = subprocess.run

            def controlled_transport(args, **kwargs):
                if "clone" in args:
                    self.assertIn("https://github.com/example/project.wiki.git", args)
                    args = [wiki.as_uri() if arg == "https://github.com/example/project.wiki.git" else arg
                            for arg in args]
                    kwargs["env"] = {**kwargs["env"], "GIT_ALLOW_PROTOCOL": "file"}
                return run(args, **kwargs)

            receipt = "Workflow report: https://github.com/example/project/wiki/"
            with patch.object(profile_report.subprocess, "run", side_effect=controlled_transport) as transport:
                record_reference(home, "custom-audit", "one", receipt + "Missing")
                record_reference(home, "custom-audit", "two", receipt + "Planning")
                record_reference(home, "custom-audit", "two", receipt + f"Planning#workflow-turn-{original}")
                record_reference(home, "custom-audit", "one", receipt + "Planning")
                requests = transport.call_count
                record_reference(home, "custom-audit", "one", receipt + "Missing")
                self.assertEqual(requests, transport.call_count)

            with history(home) as db:
                original_receipt = db.execute(
                    "SELECT url, revision, checked FROM report_publications WHERE turn = ?", (original,)
                ).fetchone()
                self.assertEqual(receipt.removeprefix("Workflow report: ") + f"Planning#workflow-turn-{original}",
                                 original_receipt["url"])
                self.assertEqual(revision, original_receipt["revision"])
                self.assertIsInstance(original_receipt["checked"], int)
                self.assertEqual((None, None), tuple(db.execute(
                    "SELECT url, revision FROM report_publications WHERE turn = ?", (other,)
                ).fetchone()))

    def test_issue_comment_readback_checks_the_target_and_report_body(self):
        turn = "a" * 32
        url = "https://github.com/example/project/pull/42#issuecomment-99"
        with patch.object(profile_report, "configured", return_value=False), \
                patch.object(profile_report, "api", return_value={
                    "html_url": url, "body": f"## Workflow turn {turn}\n\nSynthetic findings",
                }) as api:
            self.assertEqual(url, profile_report.readback(Path("/unused"), url, turn)[0])
            api.assert_called_once_with("/repos/example/project/issues/comments/99", None)
            self.assertIsNone(profile_report.readback(Path("/unused"), url.replace("/42", "/43"), turn))
            self.assertIsNone(profile_report.readback(Path("/unused"), url, "b" * 32))

    def test_heading_inside_code_or_comment_does_not_identify_a_report(self):
        turn = "a" * 32
        heading = f"## Workflow turn {turn}"
        for body in (f"```md\n{heading}\nText\n```", f"<!--\n{heading}\nText\n-->", heading):
            with self.subTest(body=body):
                self.assertFalse(profile_report.report_section(body, turn))
