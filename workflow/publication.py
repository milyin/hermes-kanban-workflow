"""Publish launcher-verified candidates from the host."""
# Copyright (c) 2026

from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from typing import Optional
from urllib.parse import quote, urlencode

from codex_session import WorkflowError
import github_app
from project import github_repo


PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([1-9][0-9]*)/?")
CARD_ID = re.compile(r"t_[0-9a-f]+")
EVIDENCE_MARKER = "<!-- hermes-kanban:evidence:"
ISSUE_REFERENCE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/issues/[1-9][0-9]*|"
                             r"(?<![\w/])(?:[\w.-]+/[\w.-]+)?#[1-9][0-9]*\b")
LEGACY_HEAD = re.compile(r"^(?:Verified commit|Developer-verified head): (`[0-9a-f]{40}`\.)$", re.MULTILINE)


@dataclass(frozen=True)
class Predecessor:
    number: str
    branch: str
    sha: str
    merge_sha: str = ""


@dataclass(frozen=True)
class Candidate:
    name: str
    repository: str
    card: str
    checkout: Path
    sha: str
    base_sha: str
    base: str
    branch: str
    number: str
    title: str
    body: str
    verification: str
    permissions: tuple
    predecessor: Optional[Predecessor]


@dataclass(frozen=True)
class Publication:
    candidate: Candidate
    token: str = field(repr=False)
    bot: str


def clean_checkout(candidate):
    checkout = candidate.checkout
    if not checkout.is_absolute() or checkout.resolve() != checkout or not checkout.is_dir():
        raise WorkflowError("The verified component checkout is unavailable")
    if Path(github_app.git_read(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
        raise WorkflowError("The verified component checkout must be a Git root")
    if github_repo(github_app.git_read(checkout, "config", "--local", "--get", "remote.origin.url")) != candidate.repository:
        raise WorkflowError("The component checkout no longer matches its publication repository")
    if (github_app.git_read(checkout, "rev-parse", "--verify", "HEAD^{commit}") != candidate.sha
            or github_app.host_git_status(checkout)):
        raise WorkflowError("The component must remain clean at the launcher-verified commit")
    require_ancestor(checkout, candidate.base_sha, candidate.sha, "The tested head does not include the verified base")


def require_ancestor(checkout, before, after, message):
    try:
        github_app.git_read(checkout, "merge-base", "--is-ancestor", before, after)
    except ValueError as error:
        raise WorkflowError(message) from error


def parse_candidate(policy, component, card_id, title, *, body=None, verification=None, stack_verifier=None):
    if not CARD_ID.fullmatch(card_id) or component.get("mode") != "pr":
        raise WorkflowError("Publication requires a PR component and a valid Kanban card")
    github_app.host_only()
    repository = github_repo(component["repository"])
    if github_repo(component["target"]) != repository:
        raise WorkflowError("The verified component has a different publication target")
    entry = next((repo for repo in policy["repositories"]
                  if github_repo(repo["url"]) == repository), None)
    if entry is None:
        raise WorkflowError("The component repository is outside the approved project")
    base = component["base_branch"]
    sha, base_sha = component["head_sha"], component["base_sha"]
    if not github_app.COMMIT.fullmatch(sha) or not github_app.COMMIT.fullmatch(base_sha) or sha == base_sha:
        raise WorkflowError("Provide the complete, distinct launcher-verified head and base commits")
    branch = f"kanban/{card_id}"
    if component["push_branch"] != branch or base == branch:
        raise WorkflowError("Publication must use the card's stable Kanban branch")
    url = component.get("pr_url")
    number = ""
    if url:
        match = PR_URL.fullmatch(url)
        if not match or match[1].casefold() != repository:
            raise WorkflowError("The saved pull request belongs to a different repository")
        number = match[2]

    parent = component.get("stack_parent")
    stack = component.get("stack_base")
    retargeted = component.get("stack_retargeted", False)
    predecessor = None
    if parent is not None or stack is not None or retargeted:
        if (not callable(stack_verifier) or not isinstance(parent, str) or not CARD_ID.fullmatch(parent)
                or parent == card_id or not isinstance(stack, dict) or type(retargeted) is not bool):
            raise WorkflowError("A stacked candidate requires current authorization from its predecessor card")
        match = PR_URL.fullmatch(stack.get("pr_url") or "")
        predecessor_branch = f"kanban/{parent}"
        predecessor_sha = stack.get("head_sha") or ""
        if (not match or match[1].casefold() != repository or stack.get("card") != parent
                or stack.get("branch") != predecessor_branch or not github_app.COMMIT.fullmatch(predecessor_sha)):
            raise WorkflowError("The stacked candidate does not match the authorized predecessor PR and commit")
        merge_sha = stack.get("merge_sha") or ""
        if retargeted:
            final = entry.get("final_branch") or entry.get("base_branch")
            if not number or not final or base != final or not github_app.COMMIT.fullmatch(merge_sha):
                raise WorkflowError("Retargeting requires the same draft, approved final branch and verified predecessor merge")
        elif base != predecessor_branch or base_sha != predecessor_sha or merge_sha:
            raise WorkflowError("The stacked candidate does not include the exact verified predecessor head")
        predecessor = Predecessor(match[2], predecessor_branch, predecessor_sha, merge_sha)
    elif not base or base != entry.get("base_branch"):
        raise WorkflowError("The verified component does not target its approved base branch")

    title = component.get("title") if title is None else title
    if (not isinstance(title, str) or not title.strip() or len(title) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in title)):
        raise WorkflowError("Supply the validated card title as a single line of up to 256 characters")
    checkout = Path(component["checkout"])
    summary = (body or "").strip()
    tests = (verification or body or "").strip()
    if EVIDENCE_MARKER in summary or EVIDENCE_MARKER in tests:
        raise WorkflowError("Supply the summary and test evidence without managed PR markers")
    description = f"Candidate for Hermes Kanban card `{card_id}`."
    if verification and summary:
        description += "\n\n" + summary
    candidate = Candidate(component["name"], repository, card_id, checkout, sha, base_sha, base, branch, number,
                          title.strip(), description, tests, ("contents", "pull_requests"), predecessor)
    clean_checkout(candidate)
    if predecessor:
        stack_verifier(component)
        if predecessor.merge_sha:
            require_ancestor(checkout, predecessor.merge_sha, base_sha,
                             "The verified final base does not contain the predecessor merge commit")
    workflow_changes = github_app.git_read(checkout, "diff", "--no-ext-diff", "--no-textconv",
                                           "--name-only", base_sha, sha, "--", ".github/workflows/")
    if workflow_changes:
        return replace(candidate, permissions=(*candidate.permissions, "workflows"))
    return candidate


def branch_sha(repository, branch, token, *, missing=False):
    path = f"/repos/{repository}/git/ref/heads/{quote(branch, safe='/')}"
    try:
        data = github_app.api(path, token)
    except github_app.GitHubError as error:
        if missing and error.status == 404:
            return None
        raise
    obj = data.get("object") or {}
    sha = obj.get("sha", "")
    if data.get("ref") != f"refs/heads/{branch}" or obj.get("type") != "commit" or not github_app.COMMIT.fullmatch(sha):
        raise WorkflowError("GitHub did not return the exact requested branch")
    return sha


def pull_request(publication):
    candidate = publication.candidate
    path = f"/repos/{candidate.repository}/pulls"
    owner = candidate.repository.split("/", 1)[0]
    query = urlencode({"state": "all", "head": f"{owner}:{candidate.branch}", "per_page": 100})
    matches = github_app.api(f"{path}?{query}", publication.token)
    if not isinstance(matches, list) or len(matches) > 1:
        raise WorkflowError("The card branch does not identify a unique GitHub pull request")
    if not matches:
        if candidate.number:
            raise WorkflowError("The saved pull request no longer uses the card branch")
        return None
    number = str(matches[0].get("number"))
    if not re.fullmatch(r"[1-9][0-9]*", number) or candidate.number and candidate.number != number:
        raise WorkflowError("GitHub returned a different pull request from the saved handoff")
    pr = github_app.api(f"{path}/{number}", publication.token)
    if not isinstance(pr, dict) or str(pr.get("number")) != number:
        raise WorkflowError("GitHub returned an unexpected pull request")
    base, head, author = (pr.get(key) or {} for key in ("base", "head", "user"))
    for ref, branch in ((base, candidate.base), (head, candidate.branch)):
        repo = ref.get("repo") or {}
        if str(repo.get("full_name") or "").casefold() != candidate.repository or ref.get("ref") != branch:
            raise WorkflowError("The pull request head repository or base branch conflicts with the handoff")
    if pr.get("state") != "open" or pr.get("draft") is not True:
        raise WorkflowError("The card branch already has a closed or ready pull request")
    if (str(author.get("login") or "").casefold() != publication.bot
            or str(author.get("type") or "").casefold() != "bot"):
        raise WorkflowError("The existing draft was not authored by the configured GitHub App")
    url = PR_URL.fullmatch(pr.get("html_url") or "")
    if not url or url[1].casefold() != candidate.repository or url[2] != number:
        raise WorkflowError("GitHub did not return the expected pull request URL")
    return pr


def verify_predecessor(publication):
    candidate = publication.candidate
    predecessor = candidate.predecessor
    if not predecessor:
        return
    number = predecessor.number
    path = f"/repos/{candidate.repository}/pulls/{number}"
    pr = github_app.api(path, publication.token)
    source, target = (pr.get(key) or {} for key in ("head", "base"))
    if (str(pr.get("number")) != number
            or source.get("sha") != predecessor.sha or source.get("ref") != predecessor.branch
            or (pr.get("html_url") or "").casefold().rstrip("/") != f"https://github.com/{candidate.repository}/pull/{number}"
            or any(str((ref.get("repo") or {}).get("full_name") or "").casefold() != candidate.repository
                   for ref in (source, target))):
        raise WorkflowError("The predecessor PR no longer matches its reviewed repository, branch and commit")
    if predecessor.merge_sha:
        if pr.get("state") != "closed" or pr.get("merged") is not True or pr.get("merge_commit_sha") != predecessor.merge_sha:
            raise WorkflowError("GitHub did not confirm the reviewed predecessor merge")
    elif pr.get("state") != "open":
        raise WorkflowError("The predecessor PR no longer remains open at the verified commit")


def remote_state(publication, *, require_exact_head=False):
    candidate, token = publication.candidate, publication.token
    target_base = branch_sha(candidate.repository, candidate.base, token)
    if target_base != candidate.base_sha:
        raise WorkflowError(f"The approved base moved in {candidate.repository}; verify the component against the new base")
    verify_predecessor(publication)
    remote = branch_sha(candidate.repository, candidate.branch, token, missing=True)
    pr = pull_request(publication)
    if require_exact_head and (not pr or remote != candidate.sha):
        raise WorkflowError("GitHub did not confirm the same draft at the exact launcher-verified commit")
    if pr:
        if pr["base"].get("sha") != target_base or pr["head"].get("sha") != remote or not remote:
            raise WorkflowError("GitHub branch and pull request commits disagree with the handoff")
        if remote != candidate.sha and not candidate.number:
            raise WorkflowError("The card branch already has a draft at a different commit")
    elif remote and remote != candidate.sha:
        raise WorkflowError("The card branch already exists at a different commit")
    if remote and remote != candidate.sha:
        require_ancestor(candidate.checkout, remote, candidate.sha, "The draft would require a non-fast-forward push")
    return remote, pr


def evidence_body(candidate, existing):
    start = f"{EVIDENCE_MARKER}start {candidate.card} -->"
    end = f"{EVIDENCE_MARKER}end {candidate.card} -->"
    before, _, previous = existing.partition(start)
    prior, _, after = previous.partition(end)
    markers = existing.count(EVIDENCE_MARKER)
    if markers and (markers != 2 or existing.count(start) != 1 or existing.count(end) != 1 or end not in previous):
        raise WorkflowError("The draft has ambiguous or conflicting managed evidence markers")
    if not markers:
        banner = f"Candidate for Hermes Kanban card `{candidate.card}`."
        if banner in before.splitlines() and len(LEGACY_HEAD.findall(before)) == 1:
            before = LEGACY_HEAD.sub(r"Earlier verification for commit: \1", before)
        if before and not before.endswith("\n\n"):
            before += "\n" if before.endswith("\n") else "\n\n"
    evidence = f"## Hermes verification\n\nVerified commit: `{candidate.sha}`."
    if candidate.verification:
        evidence += "\n\n" + candidate.verification
    current_links = set(ISSUE_REFERENCE.findall(before + after + evidence))
    retained = [ref for ref in dict.fromkeys(ISSUE_REFERENCE.findall(prior)) if ref not in current_links]
    if retained:
        evidence += "\n\nReferences from earlier revisions: " + ", ".join(retained)
    return before + f"{start}\n{evidence}\n{end}" + after


def verified_draft(publication):
    _, pr = remote_state(publication, require_exact_head=True)
    return pr


def refresh_evidence(publication, pr):
    candidate = publication.candidate
    existing = pr.get("body") or ""
    expected = evidence_body(candidate, existing)
    if expected == existing:
        return
    endpoint = f"/repos/{candidate.repository}/pulls/{candidate.number}"
    try:
        github_app.api(endpoint, publication.token, {"body": expected}, method="PATCH")
    except github_app.GitHubError as error:
        if error.status is not None:
            raise
    if verified_draft(publication).get("body") != expected:
        raise WorkflowError("GitHub did not confirm the requested test evidence on the verified draft")


def publish_prepared(publication, component, stack_verifier, *, update_only=False):
    candidate, token = publication.candidate, publication.token
    clean_checkout(candidate)
    if candidate.predecessor:
        stack_verifier(component)
    if update_only and not candidate.number:
        raise WorkflowError("Evidence repair requires a previously verified draft URL")
    remote, pr = remote_state(publication, require_exact_head=update_only)
    if remote != candidate.sha:
        # The explicit SHA refspec leaves the checkout branch and its tracking refs alone.
        github_app.push_candidate(candidate.checkout, candidate.repository, candidate.sha, candidate.branch, token)
        if branch_sha(candidate.repository, candidate.branch, token) != candidate.sha:
            raise WorkflowError("GitHub did not confirm the pushed commit on the card branch")
    if not pr:
        if branch_sha(candidate.repository, candidate.base, token) != candidate.base_sha:
            raise WorkflowError("The approved base moved before draft creation")
        verify_predecessor(publication)
        pr = pull_request(publication)
        if not pr:
            path = f"/repos/{candidate.repository}/pulls"
            try:
                github_app.api(path, token, {
                    "title": candidate.title, "head": candidate.branch, "base": candidate.base, "draft": True,
                    "body": evidence_body(candidate, candidate.body),
                })
            except github_app.GitHubError as error:
                if error.status not in {None, 409, 422}:
                    raise
                if not pull_request(publication):
                    raise

    pr = verified_draft(publication)
    publication = replace(publication, candidate=replace(candidate, number=str(pr["number"])))
    refresh_evidence(publication, pr)
    return {
        "name": candidate.name, "repository": candidate.repository, "pr_url": pr["html_url"],
        "head_sha": candidate.sha, "published_head_sha": candidate.sha, "base_branch": candidate.base,
        "base_sha": candidate.base_sha, "push_branch": candidate.branch,
    }


def publish_candidates(policy, components, card_id, title=None, *, body=None, verification=None, stack_verifier=None,
                       update_only=False):
    components = tuple(components)
    candidates = [parse_candidate(policy, component, card_id, title, body=body, verification=verification,
                                  stack_verifier=stack_verifier)
                  for component in components]
    if len(candidates) != len({candidate.repository for candidate in candidates}):
        raise WorkflowError("Publish at most one candidate per repository for each card")
    config = github_app.load_config()
    publications = []
    for candidate in candidates:
        token = github_app.installation_token(config, candidate.repository, required_permissions=candidate.permissions)
        publication = Publication(candidate, token, f"{config['slug']}[bot]")
        if update_only:
            if not candidate.number:
                raise WorkflowError("Evidence repair requires a previously verified draft URL")
            pr = verified_draft(publication)
        else:
            _, pr = remote_state(publication)
        evidence_body(candidate, (pr.get("body") or "") if pr else candidate.body)
        publications.append(publication)
    return [publish_prepared(publication, component, stack_verifier, update_only=update_only)
            for publication, component in zip(publications, components)]


def publish_candidate(policy, component, card_id, title=None, *, stack_verifier=None):
    return publish_candidates(policy, [component], card_id, title, stack_verifier=stack_verifier)[0]
