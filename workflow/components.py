"""Prepare and verify the component checkouts owned by one Kanban card."""
# Copyright (c) 2026

from pathlib import Path
import re
import tempfile

from codex_session import WorkflowError
from repository import (
    PR_PATTERN, git, git_evidence, git_root, github_repo, head_repository, read_pr,
    remote_identity, remote_url, verify_pr_checkout,
)


NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
COMMIT = re.compile(r"[0-9a-f]{40}")
CARD = re.compile(r"t_[0-9a-f]+")
COMPONENT_FIELDS = {"name", "repository", "branch", "pr", "mode", "revision"}


def intake_components(items, deliverable=None):
    if not isinstance(items, list):
        raise WorkflowError("components must be a list of repository specifications")
    names = set()
    repositories = set()
    specs = []
    for spec in items:
        if not isinstance(spec, dict) or set(spec) - COMPONENT_FIELDS - {"stack_parent"}:
            raise WorkflowError("Use component entries with a GitHub repository and checkout mode")
        if not all(value is None or isinstance(value, str) for value in spec.values()):
            raise WorkflowError("Component fields must contain strings or null")
        stack_parent = (spec.get("stack_parent") or "").strip()
        spec = {key: (spec.get(key) or "").strip() or None for key in COMPONENT_FIELDS}
        url = spec["repository"]
        if not url:
            raise WorkflowError("Each component needs a GitHub repository")
        repo = github_repo(url)
        name = spec["name"] or repo
        spec["name"] = name
        mode = spec["mode"]
        if not mode:
            if spec["revision"]:
                mode = "read_only"
            elif spec["pr"]:
                mode = "pr"
        spec["mode"] = mode
        if repo in repositories:
            raise WorkflowError(f"Repository {repo} appears more than once")
        if name in names or (name != repo and not NAME.fullmatch(name)):
            raise WorkflowError(f"Invalid or duplicate component identifier {name}")
        if mode == "pr":
            if spec["revision"]:
                raise WorkflowError(f"PR component {name} cannot have a read-only revision")
        elif mode == "read_only":
            if spec["branch"] or spec["pr"]:
                raise WorkflowError(f"Read-only component {name} uses the default checkout or a pinned commit")
            if spec["revision"] and not COMMIT.fullmatch(spec["revision"]):
                raise WorkflowError(f"Read-only component {name} has an invalid commit SHA")
        else:
            raise WorkflowError(f"Component {name} needs mode pr, mode read_only, or an existing PR")
        if stack_parent:
            if mode != "pr" or not CARD.fullmatch(stack_parent):
                raise WorkflowError(f"Component {name}: stack_parent requires a valid Kanban card and PR mode")
            spec["stack_parent"] = stack_parent
        names.add(name)
        repositories.add(repo)
        specs.append({**spec, "repository": remote_url(url)})
    if deliverable is not None and (deliverable == "pr") != any(spec["mode"] == "pr" for spec in specs):
        raise WorkflowError("PR deliverables require at least one PR component; other deliverables may use read-only components")
    return specs


def component_plans(specs, manifest):
    approved = {}
    if manifest:
        for entry in manifest["repositories"]:
            approved[github_repo(entry["url"])] = entry
    plans = []
    for spec in specs:
        name, repo = spec["name"], github_repo(spec["repository"])
        entry = approved.get(repo, {})
        if manifest and not entry:
            raise WorkflowError(f"Component {name} is outside the approved project repositories")
        plan = dict(spec, repository=remote_url(entry.get("url", spec["repository"])),
                    path=entry.get("path", f"components/{name}"),
                    approved_base=entry.get("base_branch"),
                    source=remote_url(entry["source_url"]) if entry.get("source_url") else None)
        if manifest and spec["mode"] == "pr" and not plan["approved_base"]:
            raise WorkflowError(f"Project repository {repo} needs an approved base_branch")
        if stack_parent := spec.get("stack_parent"):
            if not manifest:
                raise WorkflowError("A stack parent requires an approved workspace project")
            base = f"kanban/{stack_parent}"
        else:
            base = plan["approved_base"]
        if spec["mode"] == "pr" and not spec["pr"]:
            plan["branch"] = spec["branch"] or base
            if manifest and plan["branch"] != base:
                raise WorkflowError(f"Component {name} must target approved base {base}")
        plans.append(plan)
    paths = [Path(plan["path"]) for plan in plans]
    for index, path in enumerate(paths):
        if any(prior == path or prior in path.parents or path in prior.parents for prior in paths[:index]):
            raise WorkflowError("Component checkout paths overlap")
    return plans


def component_checkout(workspace, path):
    checkout = workspace / path
    if checkout.resolve() != checkout or checkout == workspace or not checkout.is_relative_to(workspace):
        raise WorkflowError(f"Component checkout must remain inside the card workspace: {checkout}")
    return checkout


def verify_component_origin(checkout, repository):
    if git_root(checkout) != checkout:
        raise WorkflowError(f"The component Git checkout is unavailable: {checkout}")
    origin = git(checkout, "config", "--local", "--get", "remote.origin.url")
    if remote_identity(origin) != remote_identity(repository):
        raise WorkflowError(f"The component checkout at {checkout} belongs to a different repository")


def prepare_component(workspace, plan, card_id, *, project, record, stack_base=None, saved_head=None):
    name = plan["name"]
    repository = plan["repository"]
    target = github_repo(repository)
    checkout = component_checkout(workspace, plan["path"])
    if checkout.exists():
        raise WorkflowError(f"Component {name} already has an unmanaged checkout at {checkout}")
    branch = plan["branch"]
    if branch:
        git(workspace, "check-ref-format", f"refs/heads/{branch}")
    published = read_pr(plan["pr"], target) if plan["pr"] else None
    push_branch = f"kanban/{card_id}"
    if published:
        if (published["state"] not in ({"OPEN", "MERGED"} if saved_head else {"OPEN"})
                or head_repository(published).lower() != target):
            raise WorkflowError(f"Component {name} requires an open PR from its own repository")
        if saved_head and published["headRefOid"] != saved_head:
            raise WorkflowError(f"The published head changed for component {name} before workspace restoration")
        if branch and published["headRefName"] != branch:
            raise WorkflowError(f"Component {name}: the existing PR has a different head branch")
        if project and published["headRefName"] != push_branch:
            raise WorkflowError(f"Component {name}: the existing PR must use head branch {push_branch}")
        push_branch = published["headRefName"]
    base = published["baseRefName"] if published else branch
    authorized_base = stack_base["branch"] if stack_base else plan["approved_base"]
    if plan["mode"] == "pr" and authorized_base and base != authorized_base:
        raise WorkflowError(f"Component {name} must target approved base {authorized_base}")

    checkout.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hermes-component-", dir=checkout.parent) as temp:
        staged = Path(temp) / "repository"
        git(workspace, "clone", "--no-local", "--no-checkout", "--", plan["source"] or repository, str(staged),
            timeout=300)
        if plan["source"]:
            git(staged, "remote", "set-url", "origin", repository)
        if plan["mode"] == "pr":
            if not base:
                branch = base = git(staged, "symbolic-ref", "HEAD").removeprefix("refs/heads/")
            refs = [f"+refs/heads/{base}:refs/remotes/origin/{base}"]
            if published and push_branch != base:
                source_ref = f"refs/heads/{push_branch}"
                if saved_head and published["state"] == "MERGED":
                    source_ref = f"refs/pull/{PR_PATTERN.fullmatch(plan['pr'])[2]}/head"
                refs.append(f"+{source_ref}:refs/remotes/origin/{push_branch}")
            git(staged, "fetch", "--no-tags", "--", "origin", *refs)
            base_sha = git(staged, "rev-parse", "--verify", f"refs/remotes/origin/{base}^{{commit}}")
            if stack_base and base_sha != stack_base["head_sha"]:
                raise WorkflowError(f"The predecessor branch for {name} moved during checkout setup")
            start = published["headRefOid"] if published else base_sha
            if published and git(staged, "rev-parse", "--verify", f"refs/remotes/origin/{push_branch}") != start:
                raise WorkflowError(f"Component {name}: the existing PR head changed during setup")
            git(staged, "switch", "--create", push_branch, start)
        else:
            base_sha = None
            start = plan["revision"]
            if start:
                try:
                    revision = git(staged, "rev-parse", "--verify", f"{start}^{{commit}}")
                except WorkflowError:
                    try:
                        git(staged, "fetch", "--no-tags", "--", "origin", start)
                    except WorkflowError:
                        if not plan["source"]:
                            raise
                        git(staged, "fetch", "--no-tags", "--", plan["source"], start)
                    revision = git(staged, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
                if revision != start:
                    raise WorkflowError(f"Component {name} cannot resolve read-only revision {start}")
            else:
                start = git(staged, "rev-parse", "--verify", "HEAD^{commit}")
            git(staged, "switch", "--detach", start)
        if checkout.exists() or checkout.resolve() != checkout:
            raise WorkflowError(f"Component checkout appeared during setup: {checkout}")
        component = dict(name=name, mode=plan["mode"], cwd=str(checkout), repository=repository, target=target,
                         branch=branch, initial_pr=published["url"] if published else None,
                         push_branch=push_branch if plan["mode"] == "pr" else None, push_repository=None,
                         base_branch=base, base_sha=base_sha, start_sha=start, revision=plan["revision"])
        if stack_base:
            component.update(stack_parent=plan["stack_parent"], stack_base=stack_base)
        record(component)
        staged.rename(checkout)
    return component


def project_final(manifest, repository):
    repo = github_repo(repository)
    entry = next(item for item in manifest["repositories"]
                 if github_repo(item["url"]) == repo)
    return entry.get("final_branch") or entry["base_branch"]


def fetch_base(checkout, branch):
    git(checkout, "fetch", "--no-tags", "--", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    return git(checkout, "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}")


def verify_merge_in_base(checkout, branch, base, merged_stack):
    try:
        git(checkout, "merge-base", "--is-ancestor", merged_stack["merge_sha"], base)
    except WorkflowError as error:
        raise WorkflowError(f"The predecessor merge commit {merged_stack['merge_sha']} is absent from {branch}") from error


def retarget_component(checkout, plan, component, manifest, merged_stack):
    previous_stack = component["stack_base"]
    if {key: merged_stack.get(key) for key in previous_stack} != previous_stack:
        raise WorkflowError(f"The merged predecessor no longer matches the original stack for {component['name']}")
    target = component["target"]
    final = project_final(manifest, target)
    url = plan["pr"]
    if plan["branch"] not in (None, component["push_branch"]):
        raise WorkflowError("The retargeted intake must name the existing child PR and preserve its head branch")
    if previous_url := component.get("verified_pr") or component["initial_pr"]:
        if url.rstrip("/").lower() != previous_url.rstrip("/").lower():
            raise WorkflowError("Retargeting must use the existing child pull request")
    pr = read_pr(url, target)
    if not PR_PATTERN.fullmatch(pr["url"]) or pr["url"].rstrip("/").lower() != url.rstrip("/").lower():
        raise WorkflowError("GitHub did not return the same child pull request")
    known_heads = {component.get("verified_head_sha"), component.get("candidate_head_sha")} - {None}
    if (pr["state"] != "OPEN" or pr.get("isDraft") is not True
            or pr["baseRefName"] not in {previous_stack["branch"], final}
            or pr["headRefName"] != component["push_branch"] or head_repository(pr).lower() != target
            or pr["headRefOid"] not in known_heads):
        raise WorkflowError(f"Retargeting to {final} requires the same child draft at its saved head")
    base = fetch_base(checkout, final)
    verify_merge_in_base(checkout, final, base, merged_stack)
    return {**component, "base_branch": final, "base_sha": base, "initial_pr": pr["url"],
            "stack_base": merged_stack, "stack_retargeted": True}


def continued_components(workspace, work, plans, manifest, check_stack):
    old_plans = work["component_plans"]
    if not manifest or len(old_plans) != len(plans) or len(work["components"]) != len(plans):
        raise WorkflowError("The saved session uses a different component plan")
    components = []
    for previous, plan, component in zip(old_plans, plans, work["components"]):
        if previous != plan:
            difference = {key for key in previous.keys() | plan.keys() if previous.get(key) != plan.get(key)}
            if ("stack_parent" not in previous or plan.get("stack_parent") or not plan["pr"]
                    or not difference <= {"stack_parent", "branch", "pr"}):
                raise WorkflowError("Only a verified stack retarget can change the saved component plan")
            checkout = component_checkout(workspace, plan["path"])
            verify_component_origin(checkout, component["repository"])
            stack = check_stack(previous["stack_parent"], component["target"], merged=True)
            component = retarget_component(checkout, plan, component, manifest, stack)
        components.append(component)
    return {**work, "component_plans": plans, "components": components}


def check_component_stack(component, check_stack):
    if stack := component.get("stack_base"):
        fresh = check_stack(component["stack_parent"], component["target"],
                            merged=component.get("stack_retargeted", False))
        if stack != fresh:
            raise WorkflowError(f"The reviewed predecessor for {component['name']} changed; reconcile the stack")


def prepare_components(workspace, card_id, specs, previous, manifest, save_progress, check_stack=None):
    plans = component_plans(specs, manifest)
    retargeted = set()
    if previous:
        if ("component_plans" not in previous or previous["cwd"] != str(workspace)
                or previous.get("host_publication") != bool(manifest)):
            raise WorkflowError("The saved session uses a different workspace or component plan")
        work = previous
        if previous["component_plans"] != plans:
            work = continued_components(workspace, work, plans, manifest, check_stack)
            retargeted = {new["name"] for old, new in zip(previous["component_plans"], plans) if old != new}
            save_progress(work)
    else:
        work = dict(cwd=str(workspace), repository=None, target=None, components=[], component_plans=plans,
                    host_publication=bool(manifest))
        save_progress(work)
    existing = {component["name"]: component for component in work["components"]}
    for plan in plans:
        checkout = component_checkout(workspace, plan["path"])
        if component := existing.get(plan["name"]):
            if str(checkout) != component["cwd"]:
                raise WorkflowError(f"The saved checkout path changed for {plan['name']}")
            check_component_stack(component, check_stack)
            known_pr = component.get("verified_pr")
            was_merged = component.get("merged_pr")
            can_restore = plan["mode"] == "read_only" or (known_pr and component.get("verified_head_sha"))
            if not checkout.exists() and manifest and can_restore:
                base = component["base_branch"]
                saved_head = component.get("verified_head_sha")
                restored = {**plan, "pr": known_pr, "branch": None, "approved_base": base}
                if plan["mode"] == "read_only":
                    restored["revision"] = component["revision"] or saved_head or component["start_sha"]
                prepare_component(workspace, restored, card_id, project=True, record=lambda _: None, saved_head=saved_head)
            verify_component_origin(checkout, component["repository"])
            if known_pr and manifest:
                live = read_pr(known_pr, component["target"])
                if live["state"] == "MERGED":
                    if (live["headRefOid"] != component["verified_head_sha"]
                            or live["baseRefName"] != component["base_branch"]
                            or live["headRefName"] != component["push_branch"]
                            or live["url"].rstrip("/").lower() != known_pr.rstrip("/").lower()
                            or head_repository(live).lower() != component["target"]):
                        raise WorkflowError("The merged component differs from the previously verified PR")
                    if not was_merged:
                        component = {**component, "merged_pr": True}
                        work = {**work, "components": [component if item["name"] == component["name"] else item
                                                        for item in work["components"]]}
                        save_progress(work)
                    continue
                if was_merged or live["state"] != "OPEN":
                    raise WorkflowError("The previously verified component PR is no longer available")
            if component.get("stack_retargeted") and component["name"] not in retargeted:
                final = project_final(manifest, component["repository"])
                if component["base_branch"] != final:
                    raise WorkflowError(f"The approved final branch changed for {component['name']}")
                base = fetch_base(checkout, final)
                verify_merge_in_base(checkout, final, base, component["stack_base"])
                if base != component["base_sha"]:
                    component = {**component, "base_sha": base}
                    work = {**work, "components": [component if item["name"] == component["name"] else item
                                                    for item in work["components"]]}
                    save_progress(work)
            elif known_pr and manifest and not component.get("stack_parent"):
                base = fetch_base(checkout, component["base_branch"])
                if base != component["base_sha"]:
                    component = {**component, "base_sha": base}
                    work = {**work, "components": [component if item["name"] == component["name"] else item
                                                    for item in work["components"]]}
                    save_progress(work)
        else:
            stack = check_stack(plan["stack_parent"], plan["repository"]) if plan.get("stack_parent") else None
            pending = work.get("component_setup_pending")
            if pending and pending["name"] != plan["name"]:
                raise WorkflowError("Incomplete component setup does not match the saved plan")
            if pending and checkout.exists():
                verify_component_origin(checkout, pending["repository"])
                if git(checkout, "rev-parse", "HEAD") != pending["start_sha"] or pending.get("stack_base") != stack:
                    raise WorkflowError(f"Interrupted component setup changed at {checkout}")
                component = pending
            else:
                def record(candidate):
                    save_progress({**work, "component_setup_pending": candidate})

                component = prepare_component(workspace, plan, card_id, project=bool(manifest), record=record,
                                              stack_base=stack)
            work = {**work, "components": [*work["components"], component]}
            work.pop("component_setup_pending", None)
            save_progress(work)
    return work


def checked_component(workspace, component, declaration, *, host_publication, expected=None):
    name = component["name"]
    primary = Path(component["cwd"])
    if component_checkout(workspace, primary.relative_to(workspace)) != primary:
        raise WorkflowError(f"Invalid primary checkout for component {name}")
    verify_component_origin(primary, component["repository"])
    local = git_evidence(primary)
    evidence = dict(name=name, mode=component["mode"], repository=component["repository"],
                    target=component["target"], checkout=str(primary), **local)
    if component["mode"] == "read_only":
        if local["local_changes"]:
            raise WorkflowError(f"Read-only component {name} at {primary} must remain clean")
        evidence_head = expected["head_sha"] if expected is not None else None
        for required_head in (component["revision"], evidence_head):
            if required_head and local["head_sha"] != required_head:
                raise WorkflowError(f"Read-only component {name} at {primary} must be at {required_head}; "
                                    f"found {local['head_sha']}")
        return evidence

    declared = declaration.get("verification_checkout", component.get("verification_checkout"))
    proposed = declaration.get("pr_url")
    known_pr = component.get("verified_pr") or component["initial_pr"]
    evidence.update(base_branch=component["base_branch"], base_sha=component["base_sha"],
                    push_branch=component["push_branch"], pr_url=known_pr)
    if component.get("stack_parent"):
        for key in ("stack_parent", "stack_base", "stack_retargeted"):
            if key in component:
                evidence[key] = component[key]
    if expected is not None:
        declared = Path(expected["checkout"]).relative_to(primary).as_posix()
        proposed = expected.get("pr_url")
    if component.get("merged_pr"):
        if proposed is not None and (not known_pr or proposed.rstrip("/") != known_pr.rstrip("/")):
            raise WorkflowError(f"Component {name} reports a different PR from the merged deliverable")
        verify_pr_checkout(component, evidence, known_pr, declared, merged=True)
        if (evidence["head_sha"] != component["verified_head_sha"]
                or evidence["pr_url"].rstrip("/") != known_pr.rstrip("/")):
            raise WorkflowError(f"The merged component {name} must remain at its verified head")
        return {**evidence, "checkout": evidence["verification_checkout"], "already_merged": True}
    if host_publication and expected is None:
        checkout = component_checkout(workspace, (primary / (declared or ".")).relative_to(workspace))
        if declared and (Path(declared).is_absolute() or not checkout.is_relative_to(primary)):
            raise WorkflowError(f"Verification checkout for component {name} must be relative to {primary}")
        verify_component_origin(checkout, component["repository"])
        tested = git_evidence(checkout) if checkout != primary else local
        if local["local_changes"] or tested["local_changes"]:
            raise WorkflowError(f"Component {name} must be clean at both {primary} and {checkout}")
        for ancestor in {component["start_sha"], component["base_sha"], local["head_sha"]}:
            try:
                git(checkout, "merge-base", "--is-ancestor", ancestor, tested["head_sha"])
            except WorkflowError as error:
                raise WorkflowError(f"Component {name} tested commit {tested['head_sha']} does not include {ancestor}") from error
        if tested["head_sha"] == component["base_sha"]:
            raise WorkflowError(f"Component {name} has no commit to publish relative to its approved base")
        if proposed is not None and (not known_pr or proposed.rstrip("/") != known_pr.rstrip("/")):
            raise WorkflowError(f"Component {name} reports an unexpected PR; use the host publisher")
        evidence.update(tested, checkout=str(checkout), verification_checkout=str(checkout))
    else:
        verify_pr_checkout(component, evidence, proposed, declared)
        evidence["checkout"] = evidence["verification_checkout"]
        if expected and evidence["head_sha"] != expected["head_sha"]:
            raise WorkflowError(f"Component {name} changed after verification: expected {expected['head_sha']}, "
                                f"published {evidence['head_sha']}")
    return evidence


def check_components(work, declarations, *, expected=None):
    workspace = Path(work["cwd"])
    components = work["components"]
    names = {component["name"] for component in components if component["mode"] == "pr"}
    if set(declarations) - names:
        raise WorkflowError("Codex reported a PR for an unknown or read-only component")
    expected_by_name = {item["name"]: item for item in expected} if expected is not None else None
    evidence = []
    for component in components:
        name = component["name"]
        tested = expected_by_name[name] if expected_by_name is not None else None
        evidence.append(checked_component(workspace, component, declarations.get(name, {}),
                                          host_publication=work["host_publication"], expected=tested))
    return evidence


def save_verified_components(work, evidence):
    by_name = {entry["name"]: entry for entry in evidence}
    components = []
    for component in work["components"]:
        entry = by_name[component["name"]]
        if component["mode"] == "read_only":
            component = {**component, "verified_head_sha": entry["head_sha"]}
        elif entry.get("published_head_sha") == entry["head_sha"] and entry.get("pr_url"):
            relative = Path(entry["checkout"]).relative_to(component["cwd"])
            component = {**component, "verified_pr": entry["pr_url"],
                         "verified_head_sha": entry["head_sha"],
                         "verification_checkout": str(relative) if relative.parts else None}
        elif work.get("host_publication") and component["mode"] == "pr":
            component = {**component, "candidate_head_sha": entry["head_sha"]}
        components.append(component)
    return {**work, "components": components}
