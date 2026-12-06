# Copyright (c) 2026
"""Keep deployed template sources read-only between operator updates."""

import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys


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


def fast_forward(root, revision):
    # Serialize maintenance on this checkout. Only directories need to become
    # writable for Git to replace tracked files during a fast-forward.
    descriptor = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        guarded = not root.stat().st_mode & 0o222
        try:
            if guarded:
                directories, _ = tracked_paths(root)
                for directory in directories:
                    directory.chmod(stat.S_IMODE(directory.stat().st_mode) | stat.S_IWUSR)
            subprocess.run(["git", "-C", root, "-c", "core.hooksPath=/dev/null", "merge",
                            "--ff-only", "--no-overwrite-ignore", revision], check=True)
        finally:
            if guarded:
                protect(root)
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    try:
        fast_forward(Path(sys.argv[1]).resolve(), sys.argv[2])
    except subprocess.CalledProcessError:
        sys.exit("Git could not fast-forward the template while preserving local files.")
    except (OSError, ValueError) as error:
        sys.exit(str(error))
