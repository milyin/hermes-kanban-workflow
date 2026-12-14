"""Reproduce the maintenance incident with a disposable source and upstream."""

from contextlib import closing, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import dashboard_field_service as dashboard
import field_service
import field_service_conflicts as conflicts
import roles
import runtime_sources
from dashboard_settings import Conflict
from project_branches import INSTALLATION_ID
from template_update import (INSTALLED_REF, MERGE_IDENTITY, PENDING_REF, PUBLICATION_REPOSITORY, SOURCE_REF,
                             UPSTREAM_KEY, VERIFIER_LOG, StageVerificationFailed, git, revision)


ROOT = Path(__file__).resolve().parents[2]


class FieldServiceReconciliationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / ".hermes-local"
        self.source = self.home / "kanban-workflow/source"
        self.source.mkdir(parents=True)
        git(self.source, "init", "-b", "main", "--template=")
        installer = self.source / "install.sh"
        installer.write_text('#!/bin/sh\nprintf "%s\\n" "$HERMES_TEMPLATE_UPDATE_COMMIT" > install-receipt\n')
        self.base = self.commit("def setting():\n    return 'baseline'\n", "Base")
        git(self.source, "branch", "hermes-local/fixture")
        self.incoming = self.commit("def setting():\n    return 'incoming'\n", "Incoming")
        upstream = self.root / "upstream.git"
        git(self.root, "clone", "--bare", str(self.source), str(upstream))
        git(self.source, "remote", "add", "origin", str(upstream))
        git(self.source, "switch", "hermes-local/fixture")
        self.local = self.commit("def setting():\n    return 'local'\n", "Local")
        git(self.source, "config", UPSTREAM_KEY, json.dumps({
            "remote": "origin", "source": "refs/heads/main", "tracking": "refs/remotes/origin/main",
            "branch": "hermes-local/fixture",
        }))
        git(self.source, "update-ref", SOURCE_REF, self.local)
        git(self.source, "update-ref", INSTALLED_REF, self.base)
        (self.home / INSTALLATION_ID).write_text("fixture\n")
        self.settings = self.home / "kanban-workflow/field-service.yaml"
        self.settings.write_text("downstream: true\n")
        self.verifier = self.home / conflicts.VERIFIER
        self.verifier.write_text("#!/bin/sh\nset -eu\ngrep -q 'local and incoming' setting.py\n")
        self.verifier.chmod(0o700)
        config = self.home / "profiles/field_service/config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text("{}\n")
        self.database = self.home / "kanban.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
            db.execute("INSERT INTO tasks VALUES ('prior-incident', 'archived')")
        self.prior_board = self.database.read_bytes()
        self.enterContext(patch.object(runtime_sources, "capture_runtime", side_effect=lambda *a, **_: a[2]))
        self.enterContext(patch.object(dashboard, "capture_runtime", side_effect=lambda *a, **_: a[2]))
        self.enterContext(patch.object(dashboard, "_capture_changes", return_value={}))
        self.enterContext(patch.object(roles, "private_role_directory", side_effect=lambda _: TemporaryDirectory(dir=self.root)))

    def commit(self, contents, message):
        (self.source / "setting.py").write_text(contents)
        git(self.source, "add", ".")
        git(self.source, *MERGE_IDENTITY, "commit", "-m", message)
        return revision(self.source)

    def pause(self):
        self.assertEqual(1, field_service.maintain(self.root))
        incident = dashboard.overview(self.home)["incident"]
        self.assertEqual((self.local, self.incoming), (incident["local"], incident["incoming"]))
        self.assertEqual(["setting.py"], incident["files"]["paths"])
        self.assertTrue(incident["can_prepare"])
        self.assertEqual(self.local, revision(self.source))
        self.assertEqual(self.prior_board, self.database.read_bytes())
        self.assertEqual(self.base, revision(self.source, INSTALLED_REF))
        return incident

    def prepare(self, incident, response):
        with patch.object(roles, "fresh_role_chat", return_value=json.dumps(response)) as profile:
            result = dashboard.prepare_reconciliation(self.home, {"incident": incident["id"]})
        args, kwargs = profile.call_args
        self.assertEqual("field_service", args[0])
        self.assertEqual("", kwargs["toolsets"])
        self.assertEqual("0", args[3]["HERMES_ENABLE_PROJECT_PLUGINS"])
        self.assertEqual(self.prior_board, self.database.read_bytes())
        self.assertEqual(self.local, revision(self.source))
        self.assertEqual(self.base, revision(self.source, INSTALLED_REF))
        return result

    def test_scheduled_conflict_is_deduplicated_and_confirmed_pull_adopts_candidate(self):
        incident = self.pause()
        unchanged = (self.home / conflicts.INCIDENT).read_bytes()
        with patch.object(roles, "fresh_role_chat") as profile:
            self.pause()
            profile.assert_not_called()
        self.assertEqual(unchanged, (self.home / conflicts.INCIDENT).read_bytes())
        before_candidate = dashboard.preview(self.home, "pull")
        text = "def setting():\n    return 'local and incoming'\n"
        self.assertEqual({"prepared": True}, self.prepare(incident, {"setting.py": text}))
        prepared = dashboard.overview(self.home)["incident"]["candidate"]
        self.assertIn("+    return 'local and incoming'", prepared["incoming"])
        self.pause()
        self.assertEqual(prepared, dashboard.overview(self.home)["incident"]["candidate"])
        fresh = dashboard.preview(self.home, "pull")
        self.assertEqual(prepared["head"], fresh["candidate"])
        with self.assertRaises(Conflict):
            dashboard.apply(self.home, "pull", {"version": before_candidate["version"], "confirmed": True})
        self.assertFalse((self.root / "install-receipt").exists())
        result = dashboard.apply(self.home, "pull", {"version": fresh["version"], "confirmed": True})
        self.assertEqual(prepared["head"], result["installed"])
        self.assertEqual(result["installed"], revision(self.source, INSTALLED_REF))
        self.assertEqual([self.incoming],
                         git(self.source, "show", "-s", "--format=%P", result["installed"]).stdout.split())
        self.assertEqual(text, (self.source / "setting.py").read_text())
        self.assertIsNone(conflicts.current(self.home))
        self.assertEqual(self.prior_board, self.database.read_bytes())

    def test_ambiguous_stale_and_invalid_proposals_remain_on_the_profile(self):
        incident = self.pause()
        with self.assertRaises(Conflict):
            dashboard.prepare_reconciliation(self.home, {"incident": "different"})
        self.assertEqual({"prepared": False}, self.prepare(incident, {}))
        self.assertIn("operator resolution", dashboard.overview(self.home)["incident"]["problem"])
        self.assertEqual({"prepared": False}, self.prepare(incident, {"setting.py": "def broken("}))
        self.assertIn("invalid file resolution", dashboard.overview(self.home)["incident"]["problem"])
        self.assertIsNone(dashboard.preview(self.home, "pull")["candidate"])
        self.assertFalse((self.root / "install-receipt").exists())

    def test_upstream_only_publishes_prepared_candidate_under_confirmed_push(self):
        self.settings.write_text("upstream: true\n")
        incident = self.pause()
        run_git = dashboard.git

        def app_remote(checkout, *args, **kwargs):
            if args[:2] == ("remote", "get-url"):
                return SimpleNamespace(stdout=f"https://github.com/{PUBLICATION_REPOSITORY}.git\n")
            return run_git(checkout, *args, **kwargs)

        with patch.object(dashboard, "git", side_effect=app_remote):
            result = self.prepare(incident, {"setting.py": "def setting():\n    return 'local and incoming'\n"})
            self.assertTrue(result["prepared"])
            preview = dashboard.preview(self.home, "push")
            with patch.object(dashboard, "publish_pull_request", return_value={"draft": "fixture"}) as publish:
                result = dashboard.apply(self.home, "push", {"version": preview["version"], "confirmed": True})
            self.assertEqual({"draft": "fixture"}, result)
            self.assertTrue(publish.call_args.kwargs["draft_only"])
            published = publish.call_args.args[3]
            self.assertEqual("def setting():\n    return 'local and incoming'\n",
                             git(self.source, "show", published + ":setting.py").stdout)
        self.assertEqual(self.local, revision(self.source))
        self.assertEqual(self.base, revision(self.source, INSTALLED_REF))
        self.assertFalse((self.root / "install-receipt").exists())
        self.assertEqual(self.prior_board, self.database.read_bytes())

    def test_failed_behavior_verification_preserves_source_checkpoints_and_remote(self):
        incident = self.pause()
        self.verifier.write_text("#!/bin/sh\nexit 24\n")
        remote = git(self.source, "ls-remote", "origin").stdout
        self.assertEqual({"prepared": False}, self.prepare(incident, {"setting.py": "def setting():\n    return 'incoming'\n"}))
        current = dashboard.overview(self.home)["incident"]
        self.assertIn("exited 24", current["problem"])
        self.assertEqual(self.local, revision(self.source, current["snapshot"] + "/head"))
        self.assertEqual(self.base, revision(self.source, current["snapshot"] + "/installed"))
        self.assertEqual(self.local, revision(self.source, SOURCE_REF))
        self.assertIsNone(current["candidate"])
        self.assertFalse((self.root / "install-receipt").exists())
        self.assertEqual(remote, git(self.source, "ls-remote", "origin").stdout)
        with self.assertRaises(PermissionError):
            dashboard.preview(self.home, "push")

    def test_profile_helper_keeps_verifier_output_out_of_json(self):
        git(self.source, "reset", "--hard", self.base)
        (self.source / "local-note").write_text("Local behavior\n")
        installed = self.commit("def setting():\n    return 'baseline'\n", "Keep a local note")
        for ref in (SOURCE_REF, INSTALLED_REF):
            git(self.source, "update-ref", ref, installed)
        env = {**os.environ, "HERMES_KANBAN_HOME": str(self.home),
               "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "workflow", ROOT / "scripts", ROOT / "workflow/code",
                                                     os.environ.get("PYTHONPATH", ""))))}

        def helper(action, *args, data=None):
            result = subprocess.run([sys.executable, "-B", str(ROOT / "workflow/code/dashboard_profiles.py"),
                                     action, "field_service", *args], cwd=self.root, env=env,
                                    input=json.dumps(data), capture_output=True, text=True, check=True, timeout=20)
            self.assertNotIn("Synthetic verifier", result.stderr)
            return json.loads(result.stdout)

        preview = helper("preview", "pull")
        self.verifier.write_text("#!/bin/sh\necho 'Synthetic verifier started'\n"
                                 "echo 'Synthetic verifier: local behavior failed' >&2\nexit 24\n")
        failed = helper("apply", "pull", data={"version": preview["version"], "confirmed": True})
        self.assertEqual(422, failed["status_code"])
        self.assertEqual(installed, revision(self.source, INSTALLED_REF))
        self.assertFalse((self.root / "install-receipt").exists())
        incident = helper("field")["incident"]
        self.assertIn("exited 24", incident["problem"])
        self.assertIn(str(VERIFIER_LOG), incident["problem"])
        self.assertNotIn("Synthetic verifier", json.dumps(incident))
        log = self.home / VERIFIER_LOG
        self.assertEqual(0o600, log.stat().st_mode & 0o777)
        self.assertIn("Synthetic verifier started", log.read_text())
        self.assertIn("Synthetic verifier: local behavior failed", log.read_text())

        self.verifier.write_text("#!/bin/sh\nset -eu\ngrep -qx 'Local behavior' local-note\n"
                                 "echo 'Synthetic verifier succeeded'\n")
        preview = helper("preview", "pull")
        receipt = helper("apply", "pull", data={"version": preview["version"], "confirmed": True})
        self.assertEqual({"installed": revision(self.source, INSTALLED_REF), "upstream": self.incoming}, receipt)
        self.assertNotEqual(installed, receipt["installed"])
        self.assertEqual(receipt["installed"] + "\n", (self.root / "install-receipt").read_text())
        self.assertIsNone(helper("field")["incident"])

    def test_clean_replay_requires_evidence_and_cli_can_repair_a_failed_verification(self):
        worktree = self.root / "upstream-edit"
        git(self.root, "clone", str(self.root / "upstream.git"), str(worktree))
        (worktree / "setting.py").write_text("def replacement():\n    return 'baseline'\n\nimprovement = True\n")
        git(worktree, *MERGE_IDENTITY, "commit", "-am", "Replace API and improve upstream")
        git(worktree, "push", "origin", "main")
        incoming = revision(worktree)

        git(self.source, "reset", "--hard", self.base)
        hook = self.source / "local_hook.py"
        hook.write_text("from setting import setting\n\nassert setting() == 'baseline'\n")
        local = self.commit("def setting():\n    return 'baseline'\n", "Keep a working local hook")
        for ref in (SOURCE_REF, INSTALLED_REF):
            git(self.source, "update-ref", ref, local)
        subprocess.run([sys.executable, "-B", "local_hook.py"], cwd=self.source, check=True, timeout=5)
        git(self.source, "fetch", "origin")
        git(self.source, "merge-tree", "--write-tree", local, incoming)
        self.verifier.unlink()
        remote = git(self.source, "ls-remote", "origin").stdout

        preview = dashboard.preview(self.home, "pull")
        with self.assertRaisesRegex(StageVerificationFailed, "requires a behavior verifier"):
            dashboard.apply(self.home, "pull", {"version": preview["version"], "confirmed": True})
        incident = dashboard.overview(self.home)["incident"]
        self.assertTrue(incident["verification_failed"])
        self.assertEqual(["local_hook.py"], incident["paths"])
        self.assertFalse(incident["can_prepare"])
        self.assertEqual(incoming, incident["incoming"])

        arguments = ["update.sh", "--deployment-root", str(self.root)]
        stderr = StringIO()
        with patch.object(sys, "argv", arguments), redirect_stderr(stderr):
            self.assertEqual(1, field_service.main())
        self.assertIn("requires a behavior verifier", stderr.getvalue())

        self.verifier.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B local_hook.py\n")
        self.verifier.chmod(0o700)
        stderr = StringIO()
        with patch.object(sys, "argv", arguments), redirect_stderr(stderr):
            self.assertEqual(1, field_service.main())
        self.assertIn("exited 1", stderr.getvalue())
        self.assertIn("ImportError", (self.home / VERIFIER_LOG).read_text())
        failed = conflicts.current(self.home)
        self.assertEqual(incident["id"], failed["id"])
        self.assertIn("exited 1", failed["problem"])
        self.assertEqual(local, revision(self.source, failed["snapshot"] + "/head"))
        for ref in ("HEAD", SOURCE_REF, INSTALLED_REF):
            self.assertEqual(local, revision(self.source, ref))
        self.assertFalse(revision(self.source, PENDING_REF))
        self.assertFalse((self.root / "install-receipt").exists())

        (worktree / "local_hook.py").write_text("from setting import replacement\n\nassert replacement() == 'baseline'\n")
        git(worktree, "add", "local_hook.py")
        git(worktree, *MERGE_IDENTITY, "commit", "-m", "Adapt the hook to the replacement API")
        with patch.object(sys, "argv", [*arguments, "--reconcile-from", str(worktree)]):
            self.assertEqual(0, field_service.main())
        installed = revision(self.source)
        self.assertEqual(revision(worktree), installed)
        self.assertEqual(installed, revision(self.source, INSTALLED_REF))
        self.assertEqual(installed, revision(self.source, SOURCE_REF))
        self.assertEqual(installed + "\n", (self.root / "install-receipt").read_text())
        self.assertEqual("local_hook.py", git(self.source, "diff", "--name-only", incoming, installed).stdout.strip())
        self.assertEqual(remote, git(self.source, "ls-remote", "origin").stdout)
        self.assertIsNone(conflicts.current(self.home))
