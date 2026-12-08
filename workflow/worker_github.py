"""Supply the deployment App token to a managed Codex run."""
# Copyright (c) 2026

from contextlib import contextmanager
from pathlib import Path
import shlex
import shutil
import sys

import github_app
import profile_github
from profile_github import command_path, gh_environment, git_settings, git_transport_environment, mint


@contextmanager
def developer_environment(environment, repositories, *, home=None):
    if home is None:
        home = github_app.default_config().parent.parent
    # The host launchers read the PEM. Codex receives only the short-lived token.
    environment = command_path(environment, home, enabled=False)
    if not repositories and not github_app.configured(home):
        yield environment
        return

    with gh_environment(environment, mint(home)) as env:
        directory = Path(env["GH_CONFIG_DIR"])
        module = directory / "profile_github.py"
        shutil.copyfile(profile_github.__file__, module)
        helper = directory / "git-remote-https"
        command = shlex.join([sys.executable, "-Es", str(module), "worker-git-remote-https"])
        helper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        helper.chmod(0o700)
        env = git_transport_environment(env, directory, "git")
        # Managed component checkouts may use SSH GitHub remotes.
        yield git_settings(env, (
            ("url.https://github.com/.insteadOf", "git@github.com:"),
            ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
        ))
