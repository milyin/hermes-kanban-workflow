"""Git checkout and runtime file utilities."""
# Copyright (c) 2026

from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile


GITHUB_REPO = re.compile(
    r"(?:(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:))?"
    r"([a-z0-9][a-z0-9-]*/[a-z0-9_.-]+)(?:\.git)?/?", re.IGNORECASE | re.ASCII,
)


def github_repo(remote):
    match = GITHUB_REPO.fullmatch(remote)
    if not match:
        raise ValueError("Expected a GitHub owner/repo or a credential-free GitHub clone URL")
    key = match[1].lower().removesuffix(".git")
    if key.rsplit("/", 1)[-1] in {"", ".", ".."}:
        raise ValueError(f"Invalid GitHub repository: {remote!r}")
    return key


def require_dedicated_install_parent(home):
    parent = Path(home).parent
    if parent.samefile(Path.home()):
        raise ValueError(f"Setup cannot initialize {home} directly in your home directory. "
                         "Choose a dedicated deployment directory, such as ~/hermes-projects.")


def run_git(directory, *args):
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(directory), *args], capture_output=True, text=True,
    )


def validate_git_checkout(workspace):
    workspace = Path(workspace).resolve()
    root = run_git(workspace, "rev-parse", "--show-toplevel")
    if root.returncode or Path(root.stdout.rstrip("\n")).resolve() != workspace:
        raise ValueError(f"{workspace} must be a Git checkout root")


def write_runtime_text(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(value)
            output.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def relative_path(value):
    path = PurePosixPath(value)
    if (str(path) != value or not path.parts or path.is_absolute() or "\\" in value
            or ".." in path.parts or any(part.casefold() == ".git" for part in path.parts)):
        raise ValueError(f"Expected a repository-relative path: {value!r}")
    return path
