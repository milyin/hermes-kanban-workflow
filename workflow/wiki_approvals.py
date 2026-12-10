"""Reconcile locally authorized exact Wiki pushes during Field Service updates."""
# Copyright (c) 2026

import json
import re
import subprocess

from command_approvals import (check_native_rules, desired_approvals, read_allowlist,
                               read_owned_approvals, report_approval_prerequisites, save_allowlist)
from github_app import valid_repo
from profile_github import GITHUB, is_preapproved_push
from profile_names import PROFILE_NAME, installed_profile_names
from project import write_runtime_text
from project_policy import read_yaml
from runtime_packages import CODE_ROOT, check_parents
from workprompts import prompt_commit, read_prompt, registered_repository


AUTHORIZATION = "kanban-workflow/wiki-approvals.json"
APPROVE = "--approve-wiki-push"
CHECK = "--check-wiki-reporting"
CONFIGURE = ("Declare the exact GitHub Wiki HTTPS push and its branch under the publishing profile "
             "in the project workflow's command-approvals.yaml using a refs/heads/ destination.")
PROMPT_PUSH = re.compile(r"(?<![\w-])git push -- (https://github\.com/[^\s`]+\.wiki\.git) HEAD:([^\s`]+)")


def add_wiki_options(parser):
    options = parser.add_mutually_exclusive_group()
    options.add_argument(APPROVE, nargs=2, metavar=("HTTPS_WIKI_URL", "BRANCH_REF"),
                         help="authorize a configured Wiki push to a fully qualified refs/heads/ branch")
    options.add_argument(CHECK, action="store_true", help="report Wiki prerequisites even without a declaration")


def wiki_update_args(args):
    if args.approve_wiki_push:
        return (APPROVE, *args.approve_wiki_push)
    return (CHECK,) if args.check_wiki_reporting else ()


def _branch_push(url, ref):
    """Return the branch-qualified command for a supported Wiki destination."""
    if ref.startswith("refs/") and not ref.startswith("refs/heads/"):
        return None
    if not (is_preapproved_push(["push", "--", url, f"HEAD:{ref}"]) and url.endswith(".wiki.git")
            and valid_repo(url[len(GITHUB) + 1:-len(".wiki.git")])):
        return None
    branch_ref = ref if ref.startswith("refs/heads/") else f"refs/heads/{ref}"
    if subprocess.run(["git", "check-ref-format", branch_ref], capture_output=True).returncode == 0:
        return f"git push -- {url} HEAD:{branch_ref}"
    return None


def _declared_wiki_rules(home, reporting, migrations):
    rules = {}
    incomplete = set()
    for profile, commands in desired_approvals(home).items():
        for command in commands:
            match = PROMPT_PUSH.fullmatch(command)
            if match and (rule := _branch_push(*match.groups())):
                if command == rule:
                    rules.setdefault(rule, set()).add(profile)
                else:
                    migrations.setdefault(rule, {}).setdefault(command, set()).add(profile)
                reporting.setdefault(rule, set()).add(profile)
            elif command.startswith("git push") and ".wiki.git" in command:
                incomplete.add(profile)
    return rules, incomplete


def _project_prompts(home, profiles):
    repository = registered_repository(home)
    if repository is None:
        return
    revision = prompt_commit(repository)
    for profile in profiles:
        yield profile, read_prompt(repository, profile, revision=revision, required=False)

    from proxy_cron import effective_jobs

    try:
        jobs = effective_jobs(home / CODE_ROOT, repository)
    except (OSError, ValueError) as error:
        print(f"Could not check scheduled Wiki reporting prerequisites: {error}")
        return
    for job in jobs.values():
        for element in job["elements"].values():
            # The scheduler only resolves prompt text for enabled jobs and elements.
            if "prompt" in element:
                yield element["profile"], element["prompt"]


def _discover_wiki_rules(home, profiles):
    reporting, migrations = {}, {}
    rules, incomplete = _declared_wiki_rules(home, reporting, migrations)
    for profile, prompt in _project_prompts(home, profiles):
        for match in PROMPT_PUSH.finditer(prompt):
            if rule := _branch_push(*match.groups()):
                reporting.setdefault(rule, set()).add(profile)
                if match[0] != rule:
                    migrations.setdefault(rule, {}).setdefault(match[0], set()).add(profile)
            else:
                incomplete.add(profile)
    return rules, reporting, migrations, incomplete


def _authorization(home):
    path = home / AUTHORIZATION
    check_parents(home, path)
    stored = read_yaml(path) or {}
    if any(not isinstance(rule, str) or not isinstance(profiles, list)
           or any(not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile) for profile in profiles)
           for rule, profiles in stored.items()):
        raise ValueError(f"Repair local Wiki approval authorization in {path}")
    return path, stored


def reconcile_wiki_approvals(root, home, *, options=()):
    """Run after profiles are installed, with the deployment installation lock held."""
    installed = installed_profile_names(home)
    rules, reporting, migrations, incomplete = _discover_wiki_rules(home, installed)
    explicit = None
    if options and options[0] == APPROVE:
        _, url, ref = options
        explicit = _branch_push(url, ref)
        if not explicit:
            raise ValueError("Provide a literal GitHub HTTPS Wiki URL and a valid branch for --approve-wiki-push")
        if not ref.startswith("refs/heads/"):
            raise ValueError(f"Use a fully qualified branch ref. {CONFIGURE}\n"
                             f"Expected declaration: {explicit}\n"
                             f"  ./update.sh {APPROVE} {url} refs/heads/{ref}")
        if explicit not in rules:
            raise ValueError(CONFIGURE + f" Expected declaration: {explicit}")
    if not reporting and not incomplete and not options:
        return

    if incomplete or not reporting:
        profiles = f" ({', '.join(sorted(incomplete))})" if incomplete else ""
        print(f"Unattended Wiki reporting needs configuration{profiles}. {CONFIGURE}")
    if not reporting:
        return

    path, previous = _authorization(home)
    setup_owned = read_owned_approvals(home)
    publishing = {profile for profiles in reporting.values() for profile in profiles}
    current = {profile: read_allowlist(home, profile) for profile in installed if profile in publishing}
    authorized = dict(previous)
    additions = {}
    for rule, profiles in rules.items():
        if rule != explicit and rule not in previous:
            continue
        seen = set(previous.get(rule, ()))
        seen.update(profile for profile, entries in setup_owned.items() if rule in entries)
        for profile in sorted(profiles):
            if profile in current and rule not in current[profile] and (rule == explicit or profile not in seen):
                additions.setdefault(profile, []).append(rule)
        authorized[rule] = sorted(seen.union(installed))

    check_native_rules(root, additions)
    # Record profiles before writing allowlists. A missing entry after an interrupted
    # write is treated like a revocation and requires a fresh explicit opt-in.
    if authorized != previous:
        write_runtime_text(path, json.dumps(authorized, indent=2) + "\n")
    for profile, added in additions.items():
        entries = [*current[profile], *added]
        save_allowlist(root, home, profile, entries)
        current[profile] = entries

    publication = {}
    for rule, profiles in reporting.items():
        url, ref = rule.split(" ")[3:]
        for profile in sorted(profiles):
            publication.setdefault(profile, []).append(rule)
        for previous_rule, affected in migrations.get(rule, {}).items():
            print(f"Wiki reporting needs a branch-qualified command for {', '.join(sorted(affected))}.")
            print(f"  Replace `{previous_rule}` with `{rule}` in the publishing prompt and any matching declaration.")
        missing = sorted(profile for profile in profiles if profile in current and rule not in current[profile])
        uninstalled = sorted(profiles.difference(installed))
        approved = sorted(profile for profile in profiles if profile in current and rule in current[profile])
        if uninstalled:
            print(f"Wiki reporting profile prerequisite for {url} {ref}: install {', '.join(uninstalled)}.")
        if missing:
            print(f"Local Wiki push approval missing for {', '.join(missing)}.")
        if missing or (uninstalled and rule not in authorized):
            undeclared = sorted(set(missing + uninstalled) - rules.get(rule, set()))
            if undeclared:
                print(f"  Add `{rule}` under {', '.join(undeclared)} in command-approvals.yaml before opting in.")
            print(f"  ./update.sh {APPROVE} {url} {ref[5:]}")
        if approved:
            print(f"Verified local Wiki push approval for {', '.join(approved)}: {rule}")
    report_approval_prerequisites(home, publication)
    print("Remote Wiki write access is unverified.")
