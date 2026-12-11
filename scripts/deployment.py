"""Locate the local Hermes runtime and prepare its scratch board."""
# Copyright (c) 2026

from contextlib import contextmanager, closing
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile


HOME_NAME = ".hermes-local"
UNINSTALLED = Path("kanban-workflow/uninstalled")
BOARD_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
KANBAN_PINS = (
    "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID",
    "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT",
)


def deployment_home(root):
    home = Path(root).resolve() / HOME_NAME
    if home.is_symlink() or home.exists() and not home.is_dir():
        raise ValueError(f"{home} must be a regular Hermes runtime directory")
    return home


def source_checkout(home):
    return home / "kanban-workflow" / "source"


def installation_root(template):
    if (template.name == "source" and template.parent.name == "kanban-workflow"
            and template.parent.parent.name == HOME_NAME):
        return template.parents[2]
    return template.parent


def environment(root, *, home=None):
    home = deployment_home(root) if home is None else Path(home)
    env = os.environ.copy()
    for key in KANBAN_PINS:
        env.pop(key, None)
    previous = Path(env.get("HERMES_KANBAN_HOME") or home) / "bin"
    path = [entry for entry in env.get("PATH", os.defpath).split(os.pathsep) if Path(entry) != previous]
    if (home / "bin").is_dir():
        path.insert(0, str(home / "bin"))
    env.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home), CODEX_HOME=str(home / "codex"),
               HERMES_DASHBOARD_AUTOSTART="0", PATH=os.pathsep.join(path))
    return env


@contextmanager
def installation_lock(root):
    home = deployment_home(root)
    home.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(home / "deployment.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        details = os.fstat(lock.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise ValueError(f"Expected a single-link regular lock file in {home}")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield home


def hermes(root, *args, profile="default", capture=False):
    result = subprocess.run(
        ["hermes", "-p", profile, *map(str, args)], cwd=root, env=environment(root),
        stdin=subprocess.DEVNULL, capture_output=capture, text=True, check=True,
    )
    return result.stdout


def configured_board(home):
    from project_policy import read_project_setting

    settings = read_project_setting(home, "board.yaml") or {}
    board = settings.get("board", "default")
    if not isinstance(board, str) or not BOARD_SLUG.fullmatch(board):
        raise ValueError("board.yaml board must be a valid Hermes board slug")
    return board


def read_board(root, board):
    boards = json.loads(hermes(root, "kanban", "boards", "list", "--all", "--json", capture=True))
    return next((entry for entry in boards if entry["slug"] == board), None)


def board_database(home, board):
    return home / "kanban.db" if board == "default" else home / "kanban" / "boards" / board / "kanban.db"


def convert_pending_cards(database):
    """Move cards with no materialized work to scratch before removing the board binding."""
    if not database.is_file():
        return
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        claimed = db.execute("SELECT id FROM tasks WHERE claim_lock IS NOT NULL OR status = 'running'").fetchall()
        if claimed:
            raise ValueError("Wait for active Kanban runs to finish before switching to scratch directories")
        cards = db.execute(
            "SELECT id, workspace_path FROM tasks WHERE workspace_kind = 'worktree' "
            "AND status NOT IN ('done', 'archived')"
        ).fetchall()
        occupied = [card for card, path in cards if path and Path(path).expanduser().exists()]
        if occupied:
            raise ValueError("Finish or save the existing worktrees and archive their cards before updating: "
                             + ", ".join(occupied))
        db.executemany(
            "UPDATE tasks SET workspace_kind = 'scratch', workspace_path = NULL, project_id = NULL, "
            "branch_name = NULL WHERE id = ?", [(card,) for card, _ in cards],
        )


def prepare_board(root):
    home = deployment_home(root)
    board = configured_board(home)
    info = read_board(root, board)
    if info is None and board != "default":
        hermes(root, "kanban", "boards", "create", board)
        info = read_board(root, board)
    if info and info["archived"]:
        raise ValueError(f"Kanban board {board!r} is archived")
    if info and (info.get("project_id") or info.get("default_workdir")):
        path = home / "kanban" / "boards" / board / "board.json"
        if path.resolve() != path:
            raise ValueError(f"Board metadata must be inside the deployment: {path}")
        metadata = json.loads(path.read_text(encoding="utf-8-sig"))
        convert_pending_cards(board_database(home, board))
        metadata.pop("project_id", None)
        metadata.pop("default_workdir", None)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            staged = Path(output.name)
            try:
                json.dump(metadata, output, indent=2, ensure_ascii=False)
                output.write("\n")
                output.close()
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)
    return board


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--board":
        print(f"Usage: {sys.argv[0]} --board HERMES_HOME", file=sys.stderr)
        return 2
    try:
        print(configured_board(Path(sys.argv[2])))
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
