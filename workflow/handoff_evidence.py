"""Read back published handoff reports without putting their contents on the board."""

from hashlib import sha256
import json
import re
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from codex_session import WorkflowError
from repository import command


STACK_REVIEW_ACCEPTED = "Stack accepted for final-base retargeting"
REPORT_PENDING = "Linked evidence pending. Inspect the saved worker result and retry the same handoff."
FIXTURE_BUSY = "fixture_busy: shared Hermes test fixture unavailable"


class EvidencePending(WorkflowError):
    """Publication could not be verified and routing must wait."""


def marker(report, status, candidate=None):
    binding = "" if candidate is None else " " + json.dumps(candidate, sort_keys=True, ensure_ascii=True)
    return f"<!-- hermes-handoff {report} {status}{binding} -->"


def report_instructions(report, role, candidates):
    heading = f"## Hermes handoff {report}"
    if role == "reviewer":
        destinations = candidates or {"one linked issue or Wiki page": None}
        stamps = {
            url: {status: marker(report, status, candidate)
                  for status in ("approved", "changes_requested", "stack_accepted")}
            for url, candidate in destinations.items()
        }
        requirement = ("Publish your signed review report as a conversation comment on each candidate PR. "
                       "For work without a PR, publish on one linked issue or Wiki page. "
                       "Use the stamp for your verdict and destination from this map:\n"
                       + json.dumps(stamps, indent=2))
    else:
        requirement = ("When handing off without a PR, publish your signed report on one linked issue or Wiki page "
                       f"with this exact line:\n{marker(report, 'ready')}")
    return (
        f"{requirement}\nStart the report with the heading `{heading}` and put the stamp on the next line. "
        "Include the result or review rationale and verification underneath. Use level-three headings for "
        "subsections of the report. Before creating a report, search "
        "the destination for this heading and reuse the report if it exists. Read the report back before "
        "returning the verdict. If publication or readback fails, keep the draft in your private session "
        "and return blocked with the error. Never paste the report into the card."
    )


def section(text, report, stamp):
    pattern = (rf"^## Hermes handoff {re.escape(report)}[ \t]*\r?\n{re.escape(stamp)}[ \t]*\r?\n"
               r"(.*?)(?=^#{1,2}[ \t]|\Z)")
    sections = re.findall(pattern, text, re.M | re.S)
    if len(sections) > 1:
        raise EvidencePending("Multiple published reports match the handoff")
    if not sections:
        return None
    content = sections[0].strip()
    if any(line.strip() and not line.startswith("— Hermes") for line in content.splitlines()):
        return sha256(content.encode()).hexdigest()
    return None


def comment_reports(url, report, stamp, env):
    repository, _kind, number = url.removeprefix("https://github.com/").rsplit("/", 2)
    result = command(["gh", "api", "--paginate", "--slurp",
                      f"repos/{repository}/issues/{number}/comments"], env=env)
    for page in json.loads(result):
        for comment in page:
            if digest := section(comment.get("body") or "", report, stamp):
                expected = f"{url}#issuecomment-{comment['id']}"
                if comment["html_url"].casefold() != expected.casefold():
                    raise EvidencePending("GitHub returned a comment on a different linked source")
                yield {"url": expected, "sha256": digest}


def wiki_reports(url, report, stamp, env):
    repository, _, slug = url.removeprefix("https://github.com/").partition("/wiki")
    page = unquote(slug.removeprefix("/")) or "Home"
    if "/" in page or "\\" in page or any(ord(char) < 32 for char in page) or page in {".", ".."}:
        raise EvidencePending("The linked Wiki page name cannot be resolved")
    with TemporaryDirectory(prefix="hermes-handoff-wiki-") as directory:
        command(["git", "clone", "--depth=1", "--no-checkout", "--",
                 f"https://github.com/{repository}.wiki.git", directory], env=env)
        revision = command(["git", "rev-parse", "HEAD"], cwd=directory, env=env)
        text = command(["git", "show", f"{revision}:{page}.md"], cwd=directory, env=env)
    if digest := section(text, report, stamp):
        yield {"url": f"{url}#hermes-handoff-{report}", "sha256": digest, "revision": revision}


def verify_reports(report, status, links, candidates, env):
    receipts = []
    errors = []
    destinations = candidates or dict.fromkeys([*links["issues"], *links["wiki_pages"]])
    for url, candidate in destinations.items():
        reader = wiki_reports if url in links["wiki_pages"] else comment_reports
        try:
            matches = list(reader(url, report, marker(report, status, candidate), env))
        except (WorkflowError, OSError, ValueError, KeyError) as error:
            diagnostic = f"Could not read back the report on {url}. {error}"
            if candidate:
                raise EvidencePending(diagnostic) from error
            errors.append(diagnostic)
            continue
        if len(matches) > 1:
            raise EvidencePending(f"Multiple published reports on {url} match this handoff")
        if matches:
            receipts.append({"source": url, **matches[0], **({"candidate": candidate} if candidate else {})})
        elif candidate:
            raise EvidencePending(f"No report for {status} matches the reviewed head and base on {url}")
    if not receipts:
        raise EvidencePending("\n".join(errors) or "No published handoff report was verified on a linked issue or Wiki page")
    return receipts
