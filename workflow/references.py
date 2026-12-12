"""Write verified pull request links to a single Hermes card."""
# Copyright (c) 2026

from contextlib import closing
import json
import re
import sqlite3
import time

from codex_session import WorkflowError
from repository import PR_PATTERN


HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
MANAGED_PR_ENTRY = re.compile(rf"- <({PR_PATTERN.pattern})>[ \t]*", re.IGNORECASE)


def markdown_lines(body):
    offset = 0
    fence = None
    fence_offset = None
    visible = []
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        if marker := FENCE.fullmatch(text):
            token = marker[1]
            if fence is None:
                fence = token
                fence_offset = offset
            elif token[0] == fence[0] and len(token) >= len(fence) and not marker[2].strip():
                fence = None
                fence_offset = None
        elif fence is None:
            visible.append((offset, offset + len(line), text))
        offset += len(line)
    return visible, fence_offset


def reference_url(url):
    match = PR_PATTERN.fullmatch(url)
    if not match:
        raise WorkflowError("The saved handoff does not contain a valid GitHub pull request URL")
    return f"https://github.com/{match[1].lower()}/pull/{match[2]}"


def has_link(section, url):
    target = re.escape(url) + "/?"
    # Match Markdown link destinations, autolinks, and bare URLs without
    # treating a URL embedded in another address or inline code as a link.
    lines, _ = markdown_lines(section)
    for _, _, line in lines:
        if re.match(r" {0,3}\[[^\]]+\]:", line):
            continue
        line = re.sub(r"(`+).*?\1", "", line)
        if re.search(rf"(?:\]\(<?{target}(?:>|\)|[ \t])|<{target}>|(?<!\S){target}(?=$|[\s.,;!]))",
                     line, re.IGNORECASE):
            return True
    return False


def add_references(body, urls):
    """Keep the original body byte-for-byte except for inserting missing links."""
    newline = "\r\n" if "\r\n" in body else "\n"
    lines, unclosed_fence = markdown_lines(body)
    sections = [(start, end, len(heading[1]), heading[2].strip().casefold())
                for start, end, line in lines if (heading := HEADING.fullmatch(line))]
    for index, (_, end, level, title) in enumerate(sections):
        if title != "references":
            continue
        limit = next((start for start, _, depth, _ in sections[index + 1:] if depth <= level), len(body))
        missing = [url for url in urls if not has_link(body[end:limit], url)]
        if not missing:
            return body
        links = "".join(f"- <{url}>{newline}" for url in missing)
        if not body[:end].endswith(("\n", "\r")):
            links = newline + links
        return body[:end] + newline + links + body[end:]
    prefix = body[:unclosed_fence]
    separator = newline * 2 if prefix and not prefix.endswith(("\n", "\r")) else newline if prefix else ""
    links = "".join(f"- <{url}>{newline}" for url in urls)
    suffix = newline + body[unclosed_fence:] if unclosed_fence is not None else ""
    return prefix + separator + f"## References{newline}{newline}" + links + suffix


def remove_legacy_pr_entries(body, urls):
    """Remove standalone autolink bullets written by the legacy References writer."""
    if not urls:
        return body
    kept = []
    cursor = 0
    in_references = False
    lines, _ = markdown_lines(body)
    for start, end, line in lines:
        if heading := HEADING.fullmatch(line):
            in_references = heading[2].strip().casefold() == "references"
        elif in_references and (entry := MANAGED_PR_ENTRY.fullmatch(line)):
            if reference_url(entry[1]) in urls:
                kept.append(body[cursor:start])
                cursor = end
    kept.append(body[cursor:])
    return "".join(kept)


def write_references(db_path, card_id, urls, *, running_run_id=None):
    """Serialize with Hermes writers and refresh the body inside the transaction."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT body, status, assignee, current_run_id FROM tasks WHERE id = ?", (card_id,),
        ).fetchone()
        if row is None:
            raise WorkflowError("The card is missing from the selected board")
        body, status, assignee, current_run = row
        if running_run_id is not None:
            runs = db.execute(
                "SELECT id FROM task_runs WHERE task_id = ? AND status = 'running' AND profile = ?",
                (card_id, assignee),
            ).fetchall()
            if (status != "running" or not assignee or current_run not in (None, running_run_id)
                    or runs != [(running_run_id,)]):
                raise WorkflowError("The card now belongs to a different Kanban run")
            claim = db.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'claimed'",
                (card_id, running_run_id),
            ).fetchone()
            if claim and json.loads(claim[0] or "{}").get("source_status") == "review":
                raise WorkflowError("The active card run is a review")
        updated = add_references(body or "", urls)
        if updated == body:
            return
        db.execute("UPDATE tasks SET body = ? WHERE id = ?", (updated, card_id))
        db.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            (card_id, "edited", json.dumps({"fields": ["body"]}), int(time.time())),
        )
