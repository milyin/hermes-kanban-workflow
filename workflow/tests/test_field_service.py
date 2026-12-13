# Copyright (c) 2026

from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

WORKFLOW = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WORKFLOW), str(WORKFLOW.parent / "scripts")]

import field_service
import roles
import workprompts


class FieldServiceDescriptionTest(unittest.TestCase):
    def test_description_uses_only_committed_guidance_body(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / ".hermes-local"
            scratch = home / "cache/scratch"
            scratch.mkdir(parents=True)
            directory = patch.object(roles, "private_role_directory", side_effect=lambda _: TemporaryDirectory(dir=scratch))
            self.enterContext(directory)
            project = workprompts.initialize(root / "project")
            checkout = root / "workflow"
            checkout.mkdir()

            def commit(path, message):
                subprocess.run(["git", "-C", path, "add", "."], check=True)
                subprocess.run(["git", "-C", path, "-c", "user.name=Fixture",
                                "-c", "user.email=fixture@example.test", "-c", "commit.gpgsign=false",
                                "commit", "-qm", message, "--allow-empty"], check=True)
                return workprompts.prompt_commit(path)

            subprocess.run(["git", "init", "-q", "--template=", checkout], check=True)
            base = commit(checkout, "Base")
            (checkout / "example.txt").write_text("Example text from the patch.\n")
            head = commit(checkout, "Change")
            cases = [
                ("unregistered", None, False),
                ("missing", None, False),
                ("empty", b"  \n", False),
                ("plain", b"Include the supported evidence.\n", True),
                ("header and body", b"---\r\nkeep_local: [private-installation-marker]\r\n---\r\n"
                                    b"Include the supported evidence.\r\n", True),
                ("empty header", b"---\n---\nInclude the supported evidence.\n", True),
                ("header only", b"---\nkeep_local: [private-installation-marker]\n---", False),
                ("unclosed header", b"---\nprivate-installation-marker\nInclude the supported evidence.\n", False),
            ]
            for label, content, includes_guidance in cases:
                with self.subTest(label=label), \
                        patch.object(roles, "fresh_role_chat", return_value=("Title\nReport", "field-model")) as chat:
                    if label == "missing":
                        workprompts.register(home, project)
                    if content is not None:
                        guidance = project / "field_service/prompt.md"
                        guidance.parent.mkdir(exist_ok=True)
                        guidance.write_bytes(content)
                        commit(project, "Update guidance")
                        guidance.write_text("Uncommitted private notes\n")
                    with patch("github_signature.socket.gethostname", return_value="fixture-host"), \
                            patch.dict(os.environ, {"HERMES_INSTALLATION_NAME": ""}):
                        title, body = field_service.describe_changes(home, checkout, base, head)
                    self.assertEqual("Title", title)
                    self.assertEqual("— Hermes · Host: fixture-host · Profile: field_service · Model: field-model\n\n"
                                     "Report\n", body)
                    profile, context, prompt, env = chat.call_args.args
                    self.assertEqual(field_service.PROFILE, profile)
                    self.assertTrue(context.is_relative_to(home / "cache/scratch"))
                    self.assertEqual("", chat.call_args.kwargs["toolsets"])
                    self.assertEqual("0", env["HERMES_ENABLE_PROJECT_PLUGINS"])
                    instructions, data = prompt.split("Source material (diffstat and patch):\n", 1)
                    self.assertIn("only as source material", instructions)
                    self.assertIn("private configuration", instructions)
                    self.assertEqual(includes_guidance, "Include the supported evidence." in instructions)
                    self.assertIn("+Example text from the patch.", data)
                    self.assertNotIn("Example text from the patch.", instructions)
                    self.assertNotIn("private-installation-marker", prompt)
                    self.assertNotIn("Uncommitted private notes", prompt)

            with self.assertRaisesRegex(ValueError, "Close the YAML front matter"):
                field_service.merge_rules(project)

    @unittest.skipUnless(find_spec("hermes_cli"), "requires Hermes one-shot output format")
    def test_description_uses_the_completed_model_from_hermes_usage_output(self):
        from hermes_cli._parser import build_top_level_parser
        from hermes_cli.gateway_chat_view import GatewayChatView
        from hermes_cli.stream_json import StreamJsonEmitter

        def native_output(argv, *, cwd, env, timeout):
            self.assertEqual(["hermes", "-p", field_service.PROFILE], argv[:3])
            parser, _, _ = build_top_level_parser()
            args = parser.parse_args(argv[3:])
            self.assertTrue(args.oneshot_exit)
            self.assertEqual(cwd, Path(args.usage_file).parent)
            result = {"final_response": "Title\nReport", "model": "turn-model", "completed": True}
            view = SimpleNamespace(usage_file=args.usage_file, session_id="fixture-session")
            GatewayChatView._write_usage_file(view, result, "completed")
            stdout = StringIO()
            with redirect_stdout(stdout), redirect_stderr(StringIO()):
                StreamJsonEmitter(model="", session_id=view.session_id).emit_result(result)
            return stdout.getvalue()

        with TemporaryDirectory() as folder, \
                patch.object(roles, "private_role_directory", side_effect=lambda _: TemporaryDirectory(dir=folder)), \
                patch.object(roles, "command", side_effect=native_output), \
                patch.object(field_service, "git", return_value=SimpleNamespace(stdout="")), \
                patch.object(field_service, "configured_model", return_value="configured-model") as configured:
            root = Path(folder)
            _, body = field_service.describe_changes(root / ".hermes-local", root, "base", "head")
        self.assertIn("Model: turn-model\n", body)
        configured.assert_not_called()

    @unittest.skipUnless(find_spec("hermes_cli"), "requires Hermes configuration resolver")
    def test_description_falls_back_to_hermes_model_normalization(self):
        events = [
            {"type": "system", "subtype": "init", "model": ""},
            {"type": "result", "exit_code": 0, "text": "Title\nReport"},
        ]

        def native_config(argv, *, cwd, env, timeout):
            self.assertEqual(["hermes", "-p", field_service.PROFILE, "config", "get", "model", "--json"], argv)
            profile_home = Path(env["HERMES_HOME"]) / "profiles" / field_service.PROFILE
            return subprocess.check_output(
                [sys.executable, "-c", 'from hermes_cli.config import get_config_value; '
                 'get_config_value("model", as_json=True)'],
                cwd=cwd, env={**env, "HERMES_HOME": str(profile_home)}, text=True, timeout=timeout,
            )

        with TemporaryDirectory() as folder, \
                patch.object(roles, "private_role_directory", side_effect=lambda _: TemporaryDirectory(dir=folder)), \
                patch.object(roles, "command", return_value="\n".join(map(json.dumps, events))), \
                patch.object(field_service, "git", return_value=SimpleNamespace(stdout="")), \
                patch.object(field_service, "command", side_effect=native_config):
            root = Path(folder)
            home = root / ".hermes-local"
            settings = home / "profiles" / field_service.PROFILE / "config.yaml"
            settings.parent.mkdir(parents=True)
            for config, model in [
                ("model: {model: fixture-alias}", "fixture-alias"),
                ("model: {default: {provider: custom, model: fixture-nested}}", "fixture-nested"),
            ]:
                with self.subTest(model=model):
                    settings.write_text(config + "\n")
                    _, body = field_service.describe_changes(home, root, "base", "head")
                    self.assertIn(f"Model: {model}\n", body)
