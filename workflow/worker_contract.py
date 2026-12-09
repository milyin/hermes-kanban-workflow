"""Validate the named links and administrative result exchanged with a worker."""

import json
import re

from codex_session import WorkflowError
from references import HEADING, markdown_lines
from repository import GITHUB_REPO


LINK_NAMES = ("repositories", "issues", "pull_requests", "wiki_pages")
LINK_PATTERNS = dict(zip(LINK_NAMES, (
    rf"{GITHUB_REPO}(?:\.git)?",
    rf"{GITHUB_REPO}/issues/[1-9][0-9]*",
    rf"{GITHUB_REPO}/pull/[1-9][0-9]*",
    rf"{GITHUB_REPO}/wiki(?:/[^\s/?#<>]+)?",
)))
LABELS = dict(zip(LINK_NAMES, ("Repository", "Issue", "Pull request", "Wiki page")))
LINK_ROW = re.compile(r"- (Repository|Issue|Pull request|Wiki page): \[[^\]\n]+\]\((?:<([^<>\s]+)>|([^()<>\s]+))\)")
STATUSES = {"developer": ("ready", "blocked"), "reviewer": ("approved", "changes_requested", "blocked")}
LINK_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": list(LINK_NAMES),
    "properties": {name: {"type": "array", "items": {"type": "string"}} for name in LINK_NAMES},
}


def result_schema(role):
    return {"type": "object", "additionalProperties": False, "required": ["status", "links", "reason"],
            "properties": {"status": {"type": "string", "enum": list(STATUSES[role])},
                           "links": {"anyOf": [LINK_SCHEMA, {"type": "null"}]},
                           "reason": {"type": ["string", "null"]}}}


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WorkflowError(f"Duplicate JSON field {key!r}")
        result[key] = value
    return result


def normalize_links(value):
    if not isinstance(value, dict) or set(value) - LINK_PATTERNS.keys():
        raise WorkflowError("Worker links must use repositories, issues, pull_requests, and wiki_pages")
    links = {}
    for name, pattern in LINK_PATTERNS.items():
        entries = value.get(name, [])
        if not isinstance(entries, list):
            raise WorkflowError(f"Worker links {name} must be a list of URLs")
        urls = []
        for url in entries:
            if not isinstance(url, str):
                raise WorkflowError(f"Invalid GitHub URL in worker links {name}")
            matched = re.fullmatch(rf"https://github\.com/({pattern})/?", url, re.IGNORECASE | re.ASCII)
            if not matched:
                raise WorkflowError(f"Invalid GitHub URL in worker links {name}")
            owner, repo, *rest = matched[1].split("/")
            if name == "repositories":
                repo = repo.removesuffix(".git")
            if owner in (".", "..") or repo in ("", ".", ".."):
                raise WorkflowError(f"Invalid GitHub repository in worker links {name}")
            urls.append("https://github.com/" + "/".join([owner.lower(), repo.lower(), *rest]))
        links[name] = list(dict.fromkeys(urls))
    if not any(links.values()):
        raise WorkflowError("Worker links must contain at least one external URL")
    return links


def card_link_section(body):
    lines, _ = markdown_lines(body)
    headings = [(start, end, len(match[1]), match[2].strip().casefold()) for start, end, line in lines
                if (match := HEADING.fullmatch(line))]
    sections = [(index, section) for index, section in enumerate(headings) if section[3] == "worker links"]
    if len(sections) != 1:
        raise WorkflowError("Supply exactly one Worker links section in the card description")
    index, (start, end, level, _) = sections[0]
    limit = next((pos for pos, _, depth, _ in headings[index + 1:] if depth <= level), len(body))
    block = re.fullmatch(r"\s*```json[ \t]*\r?\n(.*?)\r?\n```[ \t]*\s*", body[end:limit], re.S)
    if block:
        try:
            links = normalize_links(json.loads(block[1], object_pairs_hook=unique_fields))
        except json.JSONDecodeError as error:
            raise WorkflowError(f"Invalid Worker links JSON: {error.msg} at line {error.lineno}") from error
    else:
        keys = {label: key for key, label in LABELS.items()}
        parsed = {key: [] for key in LINK_NAMES}
        for line in body[end:limit].splitlines():
            if not line.strip():
                continue
            if not (row := LINK_ROW.fullmatch(line.strip())):
                raise WorkflowError("Worker links must be typed Markdown link bullets or a legacy fenced JSON object")
            parsed[keys[row[1]]].append(row[2] or row[3])
        links = normalize_links(parsed)
    return start, limit, links


def card_links(body):
    return card_link_section(body or "")[2]


def replace_card_links(body, expected, links):
    start, end, current = card_link_section(body)
    if current != expected:
        raise WorkflowError("Worker links changed while this run was active")
    if current == links and not re.search(r"(?m)^\s*```json[ \t]*$", body[start:end]):
        return body
    rows = []
    for key, urls in normalize_links(links).items():
        for url in urls:
            owner, name, *path = url.removeprefix("https://github.com/").split("/")
            label = f"{owner}/{name}"
            if key in {"issues", "pull_requests"}:
                label += f"#{path[-1]}"
            elif key == "wiki_pages":
                label += " Wiki" + (f": {path[-1]}" if len(path) > 1 else "")
            label = re.sub(r"[^A-Za-z0-9._/#: -]", " ", label)
            rows.append(f"- {LABELS[key]}: [{label}](<{url}>)")
    return body[:start] + "## Worker links\n\n" + "\n".join(rows) + ("\n\n" if body[end:] else "\n") + body[end:]


def parse_result(raw, role):
    try:
        result = json.loads(raw, object_pairs_hook=unique_fields)
    except (TypeError, json.JSONDecodeError) as error:
        raise WorkflowError("The worker did not return valid result JSON") from error
    if not isinstance(result, dict) or set(result) != {"status", "links", "reason"}:
        raise WorkflowError("The worker result requires status, links, and reason")
    status, reason = result["status"], result["reason"]
    if status not in STATUSES[role]:
        raise WorkflowError(f"Invalid {role} worker status")
    if status == "blocked":
        if not isinstance(reason, str) or not reason.strip() or result["links"] is not None:
            raise WorkflowError("A blocked worker result requires a reason and null links")
    elif reason is not None:
        raise WorkflowError("A worker reason is only valid for a blocked result")
    if result["links"] is not None:
        result["links"] = normalize_links(result["links"])
    return result
