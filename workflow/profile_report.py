"""Read back project reports and bind publication evidence to a Workflow turn."""

from hashlib import sha256
import os
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from github_app import api, configured
from profile_github import command_path, mint
from references import HEADING, markdown_lines

REPORT = re.compile(
    r"https://github\.com/(?P<repo>[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)/"
    r"(?:wiki/(?P<page>[a-zA-Z0-9_-]+)(?:#(?P<section>[a-zA-Z0-9_-]+))?|"
    r"(?P<kind>issues|pull)/(?P<number>[1-9][0-9]*)"
    r"(?:#(?P<comment>issuecomment|pullrequestreview)-(?P<comment_id>[1-9][0-9]*))?)"
)
MAX_REPORT_BYTES = 1024 * 1024


def wiki_snapshot(home, repository, page):
    """Fetch the Wiki default tip and read just the named Markdown blob."""
    url = f"https://github.com/{repository}.wiki.git"
    env = command_path({
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https",
    }, home)
    deadline = time.monotonic() + 20
    with TemporaryDirectory(prefix="workflow-report-") as directory:
        def git(*args):
            result = subprocess.run(
                ["git", "-c", "http.followRedirects=false", *args], cwd=directory, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=max(0.01, deadline - time.monotonic()), check=True,
            )
            return result.stdout

        git("clone", "--bare", "--depth=1", "--no-tags", "--filter=blob:none", "--", url, "wiki.git")
        revision = git("-C", "wiki.git", "rev-parse", "HEAD").decode().strip()
        blob = f"{revision}:{page}.md"
        if int(git("-C", "wiki.git", "cat-file", "-s", blob)) > MAX_REPORT_BYTES:
            raise ValueError("Wiki report exceeds the readback limit")
        return git("-C", "wiki.git", "cat-file", "blob", blob).decode("utf-8"), revision


def report_section(body, turn):
    """Require one unambiguous heading and substantive text in its section."""
    lines, _ = markdown_lines(re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.DOTALL))
    title = f"Workflow turn {turn}"
    headings = [(index, heading) for index, (_, _, line) in enumerate(lines)
                if (heading := HEADING.fullmatch(line))]
    matching = [(index, heading) for index, heading in headings if turn in heading[2].lower()]
    if len(matching) != 1 or matching[0][1][2].strip() != title:
        return False
    start, heading = matching[0]
    end = next((index for index, other in headings if index > start and len(other[1]) <= len(heading[1])), len(lines))
    return any(line.strip() and not HEADING.fullmatch(line) for _, _, line in lines[start + 1:end])


def readback(home, url, turn):
    """Return a canonical link and a revision only when the exact report is readable."""
    target = REPORT.fullmatch(url)
    if not target:
        return None
    repo = target["repo"]
    if page := target["page"]:
        anchor = f"workflow-turn-{turn}"
        if target["section"] not in (None, anchor):
            return None
        body, revision = wiki_snapshot(home, repo, page)
        url = f"https://github.com/{repo}/wiki/{page}#{anchor}"
    else:
        number, comment = target["number"], target["comment"]
        if comment == "issuecomment":
            path = f"issues/comments/{target['comment_id']}"
        elif comment == "pullrequestreview" and target["kind"] == "pull":
            path = f"pulls/{number}/reviews/{target['comment_id']}"
        elif comment is None:
            collection = "pulls" if target["kind"] == "pull" else "issues"
            path = f"{collection}/{number}"
        else:
            return None
        bearer = mint(home, repo) if configured(home) else None
        payload = api(f"/repos/{repo}/{path}", bearer)
        if not isinstance(payload, dict) or payload.get("html_url", "").lower() != url.lower():
            return None
        body = payload.get("body")
        if not isinstance(body, str) or len(body) > MAX_REPORT_BYTES:
            return None
        revision = sha256(body.encode()).hexdigest()
    return (url, revision) if report_section(body, turn) else None
