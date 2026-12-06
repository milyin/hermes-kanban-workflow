# Copyright (c) 2026
"""Keep deployed template sources read-only between operator updates."""

import os
from pathlib import Path
import stat
import subprocess


def tracked_paths(root):
    listing = subprocess.check_output(["git", "-C", root, "ls-files", "-z"])
    directories = {root}
    files = []
    for name in listing.split(b"\0"):
        if not name:
            continue
        path = root / os.fsdecode(name)
        directory = path.parent
        while directory not in directories:
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError(f"Expected a template directory at {directory}")
            directories.add(directory)
            directory = directory.parent
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Expected a regular template file at {path}")
        files.append(path)
    return directories, files


def protect(root):
    directories, files = tracked_paths(root)
    for path in [*files, *directories]:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o222:
            path.chmod(mode & ~0o222)


def protect_if_deployed(template, workspace, home):
    root, source, runtime = map(Path, (template, workspace, home))
    if (root != source and root in (runtime / "kanban-workflow" / "source", runtime.parent / root.name)
            and runtime.name == ".hermes-local"
            and not (root / ".hermes-local").exists() and (root / ".git").is_dir()):
        protect(root)
