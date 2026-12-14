"""Reproduce the two shared source conflicts with the public #129 predecessor."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

import field_service
import field_service_conflicts
import runtime_sources
import template_update as update


project = Path.cwd()
old_public = "042c639d22539f9c76d4efee2ba3294db231b459"
upstream = update.revision(project, "origin/main")
base = update.git(project, "merge-base", old_public, upstream).stdout.strip()

with TemporaryDirectory(prefix="issue-165-replay-") as directory:
    root = Path(directory).resolve()
    home = root / ".hermes-local"
    source = home / "kanban-workflow/source"
    remote = root / "upstream.git"
    candidate = root / "reconciliation"
    update.git(root, "clone", "--bare", "--no-hardlinks", str(project), str(remote))
    update.git(remote, "update-ref", "refs/heads/main", upstream)
    update.git(root, "clone", "-b", "main", str(remote), str(source))
    update.git(source, "fetch", str(project), old_public)
    update.git(source, "switch", "-c", "installation", base)
    update.git(source, "restore", "--source=" + old_public, "--worktree", "--",
               "workflow/coordinator.md", "workflow/copilot_runner.py")
    update.git(source, "add", "workflow/coordinator.md", "workflow/copilot_runner.py")
    update.git(source, *update.MERGE_IDENTITY, "commit", "-m", "Synthetic installed #160 source")
    local = update.revision(source)
    result = update.git(source, "merge-tree", "--write-tree", local, upstream, check=False)
    assert result.returncode == 1, result.stdout
    for name in ("workflow/coordinator.md", "workflow/copilot_runner.py"):
        assert f"CONFLICT (content): Merge conflict in {name}" in result.stdout, result.stdout
    print("Direct Git merge failed on the two recorded paths.")
    update.git(source, "branch", "--set-upstream-to=origin/main")
    update.git(source, "update-ref", update.SOURCE_REF, local)
    update.git(source, "update-ref", update.INSTALLED_REF, local)
    update.git(root, "clone", "-b", "main", str(remote), str(candidate))

    (home / "kanban-workflow/installation-id").write_text("replay\n")
    (home / "kanban-workflow/field-service.yaml").write_text("downstream: true\nupstream: true\n")
    (home / "profiles/field_service").mkdir(parents=True)
    (home / "profiles/field_service/config.yaml").write_text("{}\n")
    selector = home / "kanban-workflow/copilot-policy-root"
    selector.write_text(f"{root / 'synthetic-policy'}\n")
    selector.chmod(0o600)
    verifier = home / field_service_conflicts.VERIFIER
    verifier.write_text("#!/bin/sh\nset -eu\n" +
                        'test "$(git rev-parse HEAD^{tree})" = "$(git rev-parse "$HERMES_FIELD_SERVICE_UPSTREAM^{tree}")"\n' +
                        "PYTHONPATH=workflow:scripts python3 -m unittest discover -s workflow/tests -p test_copilot_runner.py\n")
    verifier.chmod(0o700)

    real_run = subprocess.run
    installed = []
    def installer(command, *args, **kwargs):
        if command[:2] == ["bash", str(source / "install.sh")]:
            installed.append(kwargs["env"][update.UPDATE_ENV])
            assert selector.read_text() == f"{root / 'synthetic-policy'}\n"
            return subprocess.CompletedProcess(command, 0)
        return real_run(command, *args, **kwargs)

    before_remote = update.git(remote, "show-ref").stdout
    with (patch.object(runtime_sources, "capture_runtime", side_effect=lambda *args, **kwargs: args[2]),
          patch.object(update.subprocess, "run", side_effect=installer),
          patch.object(update, "publication_token", side_effect=AssertionError("empty candidate reached publication"))):
        assert field_service.maintain(root) == 1
        incident = field_service_conflicts.current(home)
        assert set(incident["paths"]) == {"workflow/coordinator.md", "workflow/copilot_runner.py"}
        assert update.revision(source, update.SOURCE_REF) == local
        assert update.revision(source, incident["snapshot"] + "/head") == local
        assert field_service.maintain(root, reconcile_from=candidate) == 0
    assert update.revision(source, update.INSTALLED_REF) == upstream
    assert update.tree(source, "HEAD") == update.tree(source, upstream)
    assert update.git(remote, "show-ref").stdout == before_remote
    assert installed == [upstream]
    print(f"Installed the exact upstream tree {update.tree(source, upstream)} via the managed updater.")
    print("Synthetic policy binding survived, the rollback ref resolved, and the empty diff made no remote writes.")
