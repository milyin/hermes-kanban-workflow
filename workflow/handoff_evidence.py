"""Read back published handoff reports without putting their contents on the board."""

from hashlib import sha256
import json
import re
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from codex_session import WorkflowError
from repository import command
from worker_contract import APPROVE_TO_MERGE, DECLINE, REVIEW_APPROVALS, REVIEW_VERDICTS


INTEGRATION_HOLD = {
    "integration_material": "Release integration needs fresh review",
    "integration_inconclusive": "Release integration needs investigation",
}
INTEGRATION_RESOLVED = "release_integration_resolved"
STACK_REVIEW_ACCEPTED = "Stack accepted for final-base retargeting"
REPORT_PENDING = "Linked evidence pending. Inspect the saved worker result and retry the same handoff."
FIXTURE_BUSY = "fixture_busy: shared Hermes test fixture unavailable"


class EvidencePending(WorkflowError):
    """Publication could not be verified and routing must wait."""


def marker(report, status, candidate=None):
    binding = "" if candidate is None else " " + json.dumps(candidate, sort_keys=True, ensure_ascii=True)
    return f"<!-- hermes-handoff {report} {status}{binding} -->"


def integration_context(card):
    reopened = next((event.get("payload") or {} for event in reversed(card.get("events", []))
                     if event["kind"] == "review_reopened" and (event.get("payload") or {}).get("review_run_id")), {})
    return reopened.get("integration")


def integration_instructions(report, candidates, integration):
    url = integration["url"]
    prior = integration["prior"]
    candidate = {**candidates[url], "prior": prior}
    mechanical = {**candidate, "review_verdict": "<verdict>"}
    return (
        f"For release integration on {url}, the previous review used head {prior['head']} "
        f"and base {prior['base_sha'] or '(unavailable)'}. "
        + (f"Read the previous review at {prior['report']}. " if prior.get("report") else "")
        + "Compare the previous PR changes, "
        "changes brought in by the new base, and the resulting candidate. Check the effect of base "
        "changes and any conflict resolution on reviewed assumptions. Record the SHAs, what changed, "
        "what you verified, and why the prior review does or does not apply. "
        "For a mechanical comparison that passes review, use `approve_to_merge` only if a human already accepted "
        "the prior candidate. Without that record, use `approve_to_human_review`. Put your verdict in this stamp.\n"
        f"{marker(report, 'integration_mechanical', mechanical)}\n"
        "If there is material or risky rework, or the comparison is inconclusive, return "
        "`blocked` with the corresponding reason below and use its stamp on the integration PR. "
        "Use inconclusive if prior exact-base evidence is missing.\n" +
        "\n".join(f"{reason}\n{marker(report, verdict, candidate)}"
                  for verdict, reason in INTEGRATION_HOLD.items())
        + "\nFor changes needed only on another PR, use the normal decline report and result."
    )


def report_instructions(report, role, candidates, *, stacked=False):
    heading = f"## Hermes handoff {report}"
    if role == "reviewer":
        destinations = candidates or {"one linked issue or Wiki page": None}
        choices = ", ".join(f"`{verdict}`" for verdict in REVIEW_VERDICTS)
        requirement = ("Post a signed report with your findings for the exact candidate as a comment on each PR, "
                       "or on one linked issue or Wiki page for work without a PR. "
                       f"Replace `<verdict>` in the stamp with the verdict from your result ({choices}). "
                       "Return `blocked` with the concrete obstacle if review cannot proceed.")
        if candidates:
            requirement += " Review each PR using the exact base and head commits in its stamp."
        if stacked:
            requirement += (
                f" For an accepted interim stack, use `stack_accepted` and return `blocked` with reason "
                f"`{STACK_REVIEW_ACCEPTED}`."
            )
        stamps = "\n".join(f"{url}\n{marker(report, '<verdict>', candidate)}" for url, candidate in destinations.items())
    else:
        requirement = "For work without a PR, publish a signed report on one linked issue or Wiki page."
        stamps = marker(report, "ready")
    return (
        f"{requirement}\nUse the report heading `{heading}` with the stamp on the next line. Include your result or rationale and test evidence. "
        "Use level-three headings for subsections. Reuse an existing report under that heading. Read it back before "
        "returning the result. If publication or readback fails, save the draft privately and return `blocked` with the error.\n"
        f"{stamps}"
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


def comments(url, env):
    repository, _kind, number = url.removeprefix("https://github.com/").rsplit("/", 2)
    result = command(["gh", "api", "--paginate", "--slurp",
                      f"repos/{repository}/issues/{number}/comments"], env=env)
    for page in json.loads(result):
        yield from page


def comment_reference(url, comment, digest):
    expected = f"{url}#issuecomment-{comment['id']}"
    if comment["html_url"].casefold() != expected.casefold():
        raise EvidencePending("GitHub returned a comment on a different linked source")
    return {"url": expected, "sha256": digest}


def comment_reports(url, report, stamp, env):
    for comment in comments(url, env):
        if digest := section(comment.get("body") or "", report, stamp):
            yield {**comment_reference(url, comment, digest),
                   "published_at": comment.get("updated_at") or comment.get("created_at")}


def wiki_page(url, env):
    repository, _, slug = url.removeprefix("https://github.com/").partition("/wiki")
    page = unquote(slug.removeprefix("/")) or "Home"
    if "/" in page or "\\" in page or any(ord(char) < 32 for char in page) or page in {".", ".."}:
        raise EvidencePending("The linked Wiki page name cannot be resolved")
    with TemporaryDirectory(prefix="hermes-handoff-wiki-") as directory:
        command(["git", "clone", "--depth=1", "--no-checkout", "--",
                 f"https://github.com/{repository}.wiki.git", directory], env=env)
        revision = command(["git", "rev-parse", "HEAD"], cwd=directory, env=env)
        text = command(["git", "show", f"{revision}:{page}.md"], cwd=directory, env=env)
    return text, revision


def wiki_reference(url, report, revision, digest):
    return {"url": f"{url}#hermes-handoff-{report}", "sha256": digest, "revision": revision}


def wiki_reports(url, report, stamp, env):
    text, revision = wiki_page(url, env)
    if digest := section(text, report, stamp):
        yield wiki_reference(url, report, revision, digest)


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
            if not status.startswith("integration_"):
                matches[0].pop("published_at", None)
            receipts.append({"source": url, **matches[0], **({"candidate": candidate} if candidate else {})})
        elif candidate:
            raise EvidencePending(f"No report for {status} matches the reviewed head and base on {url}")
    if not receipts:
        raise EvidencePending("\n".join(errors) or "No published handoff report was verified on a linked issue or Wiki page")
    return receipts


def verify_integration_report(report, verdict, integration, candidate, env, *, review_verdict=None):
    url = integration["url"]
    prior = integration["prior"]
    decision = {"review_verdict": review_verdict} if review_verdict else {}
    bound = {**candidate, "prior": prior, **decision}
    ref, = verify_reports(report, verdict, {"wiki_pages": []}, {url: bound}, env)
    if not ref.get("published_at"):
        raise EvidencePending("GitHub did not return the integration report publication time")
    return {"report": report, "verdict": verdict, "prior": prior, **decision,
            "reference": {**ref, "candidate": candidate}}


def published_review(report, links, candidates, env, *, stacked, integration=None):
    """Recover a complete, unambiguous verdict published before a worker result."""
    destinations = candidates or dict.fromkeys([*links["issues"], *links["wiki_pages"]])
    verdicts = (*REVIEW_VERDICTS, "stack_accepted") if stacked else REVIEW_VERDICTS
    found = {}
    for url, candidate in destinations.items():
        stamps = {verdict: marker(report, verdict, candidate) for verdict in verdicts
                  if verdict != APPROVE_TO_MERGE or candidate}
        if integration and url == integration["url"]:
            bound = {**candidate, "prior": integration["prior"]}
            stamps.update({verdict: marker(report, "integration_mechanical", {**bound, "review_verdict": verdict})
                           for verdict in REVIEW_APPROVALS})
            stamps.update({verdict: marker(report, verdict, bound) for verdict in INTEGRATION_HOLD})
            if len(candidates) == 1:
                stamps.pop(DECLINE, None)
        matches = []
        try:
            if url in links["wiki_pages"]:
                text, revision = wiki_page(url, env)
                for verdict, stamp in stamps.items():
                    if digest := section(text, report, stamp):
                        matches.append((verdict, wiki_reference(url, report, revision, digest)))
            else:
                for comment in comments(url, env):
                    for verdict, stamp in stamps.items():
                        if digest := section(comment.get("body") or "", report, stamp):
                            matches.append((verdict, comment_reference(url, comment, digest)))
        except EvidencePending:
            raise
        except (WorkflowError, OSError, ValueError, KeyError) as error:
            if candidate:
                raise EvidencePending(f"Could not read back the report on {url}. {error}") from error
            continue
        if len(matches) > 1:
            raise EvidencePending(f"Multiple published review verdicts on {url} match this handoff")
        if matches:
            verdict, reference = matches[0]
            found.setdefault(verdict, []).append({
                "source": url, **reference, **({"candidate": candidate} if candidate else {}),
            })
    if len(found) > 1:
        raise EvidencePending("Published verdicts disagree across the reviewed candidates")
    if found:
        verdict, references = next(iter(found.items()))
        if verdict in INTEGRATION_HOLD or not candidates or len(references) == len(candidates):
            return verdict, references
    return None
