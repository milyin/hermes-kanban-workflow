"""Validate the named links and administrative result exchanged with a worker."""

from hashlib import sha256
import json
import os
import re
import time

from websockets.exceptions import WebSocketException

from codex_session import Cancelled, WorkflowError
from host_admission import HostResourcePressure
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
APPROVE_TO_MERGE = "approve_to_merge"
APPROVE_TO_HUMAN_REVIEW = "approve_to_human_review"
DECLINE = "decline"
REVIEW_APPROVALS = (APPROVE_TO_MERGE, APPROVE_TO_HUMAN_REVIEW)
REVIEW_VERDICTS = (*REVIEW_APPROVALS, DECLINE)
STATUSES = {"developer": ("ready", "blocked"), "reviewer": (*REVIEW_VERDICTS, "blocked")}
RESULT_CORRECTIONS = 2
LINK_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": list(LINK_NAMES),
    "properties": {name: {"type": "array", "items": {"type": "string"}} for name in LINK_NAMES},
}


class InvalidResult(WorkflowError):
    """A safe diagnostic about the response format."""


class ResultFormatFailure(WorkflowError):
    """The worker finished its task turn without producing a usable result."""


class WorkerDeadline(WorkflowError):
    def __init__(self, kind, detail=None):
        self.kind = kind
        reason = f"Managed worker reached its {kind} deadline."
        super().__init__(f"{reason} {detail}" if detail else reason)


def worker_seconds(kind, default, minimum, maximum):
    key = f"HERMES_KANBAN_WORKER_{kind}_SECONDS"
    value = os.environ.get(key, str(default))
    if not re.fullmatch(r"[0-9]{1,6}", value) or not minimum <= int(value) <= maximum:
        raise WorkflowError(f"{key} must be an integer from {minimum} to {maximum} seconds")
    return int(value)


def worker_limits():
    return (worker_seconds("STARTUP", 120, 10, 300),
            worker_seconds("IDLE", 600, 30, 1800))


def long_running_threshold():
    return worker_seconds("LONG_RUNNING", 2400, 0, 86400)


PROGRESS_KINDS = frozenset({"provider_started", "assistant_message", "command_completed", "file_change",
                            "tool_completed", "command_active", "result_received"})


class WorkerBudget:
    def __init__(self, startup, idle, *, report=None, check_stop=None):
        self.startup = startup
        self.idle = idle
        self.phase = ("startup", time.monotonic() + startup)
        self.report = report
        self.check_stop = check_stop
        self.seen = set()

    def starting(self):
        self.phase = ("startup", time.monotonic() + self.startup)
        self.remaining()

    def started(self):
        self.remaining()
        self._progress("provider_started")

    def progress(self, kind, evidence):
        self.remaining()
        if self.phase[0] != "idle":
            return False
        key = self.progress_key(kind, evidence)
        if key in self.seen:
            return False
        self.seen.add(key)
        self._progress(kind)
        return True

    @staticmethod
    def progress_key(kind, evidence):
        return kind, sha256(json.dumps(evidence, sort_keys=True).encode()).digest()

    def active_command(self):
        self.remaining()
        if self.phase[0] == "idle":
            self._progress("command_active")

    def _progress(self, kind):
        self.phase = ("idle", time.monotonic() + self.idle)
        if self.report:
            self.report(kind)

    def remaining(self, maximum=float("inf")):
        if self.check_stop:
            self.check_stop()
        kind, end = self.phase
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise WorkerDeadline(kind)
        return min(maximum, remaining)


def result_schema(role):
    outcome = {
        "developer": "Use ready for a verified deliverable, including an unchanged draft.",
        "reviewer": "Choose approve_to_merge, approve_to_human_review, or decline and publish the same verdict.",
    }[role]
    return {"type": "object", "additionalProperties": False, "required": ["status", "links", "reason"],
            "properties": {"status": {"type": "string", "enum": list(STATUSES[role]),
                                      "description": f"{outcome} Use blocked for a concrete task or execution obstacle. "
                                                     "The managed runner routes the result."},
                           "links": {"anyOf": [LINK_SCHEMA, {"type": "null"}]},
                           "reason": {"type": ["string", "null"]}}}


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidResult("Duplicate JSON field")
        result[key] = value
    return result


def normalize_links(value):
    if not isinstance(value, dict) or value.keys() != LINK_PATTERNS.keys():
        raise WorkflowError(f"Worker links must contain exactly these arrays: {', '.join(LINK_NAMES)}")
    links = {}
    for name, pattern in LINK_PATTERNS.items():
        entries = value[name]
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
    keys = {label: key for key, label in LABELS.items()}
    parsed = {key: [] for key in LINK_NAMES}
    for line in body[end:limit].splitlines():
        if not line.strip():
            continue
        if not (row := LINK_ROW.fullmatch(line.strip())):
            raise WorkflowError("Worker links must be typed Markdown link bullets")
        parsed[keys[row[1]]].append(row[2] or row[3])
    return start, limit, normalize_links(parsed)


def card_links(body):
    return card_link_section(body or "")[2]


def replace_card_links(body, expected, links, *, canonical=False):
    start, end, current = card_link_section(body)
    if current != expected:
        raise WorkflowError("Worker links changed while this run was active")
    if current == links and not canonical:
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
    if raw is None:
        raise InvalidResult("Missing final JSON response")
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        result = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=reject_non_json_constant)
    except json.JSONDecodeError as error:
        # JSONDecodeError.msg is a parser diagnostic. Never include .doc or raw text.
        raise InvalidResult(f"Invalid JSON at line {error.lineno}, column {error.colno} ({error.msg})") from None
    except (TypeError, ValueError, RecursionError):
        raise InvalidResult("Invalid JSON encoding or unsupported JSON value") from None
    if not isinstance(result, dict) or set(result) != {"status", "links", "reason"}:
        raise InvalidResult("The worker result requires exactly status, links, and reason")
    status, reason = result["status"], result["reason"]
    if status not in STATUSES[role]:
        raise InvalidResult(f"Invalid {role} worker status")
    if status == "blocked":
        if not isinstance(reason, str) or not reason.strip() or result["links"] is not None:
            raise InvalidResult("A blocked worker result requires a nonempty string reason and null links")
        try:
            reason.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidResult("The worker reason contains invalid Unicode") from None
    elif reason is not None:
        raise InvalidResult("A worker reason is only valid for a blocked result")
    if result["links"] is not None:
        try:
            result["links"] = normalize_links(result["links"])
        except WorkflowError as error:
            raise InvalidResult(str(error)) from None
    return result


def reject_non_json_constant(_value):
    raise InvalidResult("Non-JSON numeric constant")


def correct_result(raw, role, retry, *, pending=None, on_deferred=None, on_corrected=None):
    start = pending["attempt"] if pending is not None else 0
    for attempt in range(start, RESULT_CORRECTIONS + 1):
        if pending is not None:
            diagnostic = pending["diagnostic"]
            pending = None
        else:
            try:
                result = parse_result(raw, role)
            except InvalidResult as error:
                diagnostic = str(error)
            else:
                if attempt and on_corrected is not None:
                    on_corrected(raw)
                return result, raw

        if attempt == RESULT_CORRECTIONS:
            raise ResultFormatFailure(
                f"Worker result format failure after {attempt} correction attempts. {diagnostic}. "
                "Inspect the worker logs before requeuing."
            )
        prompt = (
            "Return only the corrected JSON object. Preserve the outcome and reason. "
            "Do not use tools or repeat the work. For blocked, use null links and a nonempty reason. "
            "Otherwise use null reason. Link replacements need at least one typed GitHub URL.\n\n"
            f"Validation diagnostic: {diagnostic}\nExpected schema:\n{json.dumps(result_schema(role))}"
        )
        try:
            raw = retry(prompt)
        except (HostResourcePressure, WorkerDeadline):
            if on_deferred is not None:
                on_deferred({"attempt": attempt, "diagnostic": diagnostic})
            raise
        except Cancelled:
            raise
        except (WorkflowError, OSError, WebSocketException):
            raise ResultFormatFailure(
                f"Worker result format failure. Correction attempt {attempt + 1} could not complete within "
                f"the dispatch. Last validation diagnostic: {diagnostic}. Inspect the worker logs before requeuing."
            ) from None
