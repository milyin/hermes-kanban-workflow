"""Reconcile locally authorized exact Wiki pushes during Field Service updates."""
# Copyright (c) 2026

import json
import re
import subprocess

from command_approvals import (check_native_rules, desired_approvals, read_allowlist,
                               report_approval_prerequisites, save_allowlist)
from github_app import valid_repo
from profile_github import GITHUB, is_preapproved_push
from profile_names import PROFILE_NAME, installed_profile_names
from project import write_runtime_text
from project_policy import read_yaml
from runtime_packages import check_parents
from workprompts import prompt_commit, read_prompt, registered_repository


AUTHORIZATION = "kanban-workflow/wiki-approvals.json"
APPROVE = "--approve-wiki-push"
CHECK = "--check-wiki-reporting"
CONFIGURE = ("Declare the exact GitHub Wiki HTTPS push and its branch under the publishing profile "
             "in the project workflow's command-approvals.yaml.")
PROMPT_PUSH = re.compile(r"(?<![\w-])git push -- (https://github\.com/[^\s`]+\.wiki\.git) HEAD:([^\s`]+)")


def add_wiki_options(parser):
    options = parser.add_mutually_exclusive_group()
    options.add_argument(APPROVE, nargs=2, metavar=("HTTPS_WIKI_URL", "BRANCH"),
                         help="authorize the exact configured Wiki push on this deployment")
    options.add_argument(CHECK, action="store_true", help="report Wiki prerequisites even without a declaration")


def wiki_update_args(args):
    if args.approve_wiki_push:
        return (APPROVE, *args.approve_wiki_push)
    return (CHECK,) if args.check_wiki_reporting else ()


def _wiki_push(url, branch):
    if branch.startswith("refs/") and not branch.startswith("refs/heads/"):
        return False
    args = ["push", "--", url, f"HEAD:{branch}"]
    if not (is_preapproved_push(args) and url.endswith(".wiki.git")
            and valid_repo(url[len(GITHUB) + 1:-len(".wiki.git")])):
        return False
    return subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{branch.removeprefix('refs/heads/')}"],
        capture_output=True, check=False,
    ).returncode == 0


def _wiki_rules(home):
    rules = {}
    incomplete = set()
    for profile, commands in desired_approvals(home).items():
        for command in commands:
            words = command.split(" ")
            if words[:3] == ["git", "push", "--"] and len(words) == 5 and words[4].startswith("HEAD:"):
                if _wiki_push(words[3], words[4][5:]):
                    rules.setdefault(command, []).append(profile)
                    continue
            if command.startswith("git push") and ".wiki.git" in command:
                incomplete.add(profile)
    return rules, incomplete


def _legacy_prompt_rules(home, profiles, declared):
    """Discover literal pushes for diagnostics without granting prompt commands."""
    repository = registered_repository(home)
    if repository is None:
        return {}
    revision = prompt_commit(repository)
    legacy = {}
    for profile in profiles:
        prompt = read_prompt(repository, profile, revision=revision, required=False)
        for match in PROMPT_PUSH.finditer(prompt):
            rule = match[0]
            if profile not in declared.get(rule, ()) and _wiki_push(*match.groups()):
                legacy.setdefault(rule, set()).add(profile)
    return legacy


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
    rules, incomplete = _wiki_rules(home)
    explicit = None
    if options and options[0] == APPROVE:
        _, url, branch = options
        if not _wiki_push(url, branch):
            raise ValueError("Provide a literal GitHub HTTPS Wiki URL and a valid branch for --approve-wiki-push")
        explicit = f"git push -- {url} HEAD:{branch}"
        if explicit not in rules:
            raise ValueError(CONFIGURE + f" Expected declaration: {explicit}")
    installed = installed_profile_names(home)
    legacy = _legacy_prompt_rules(home, installed, rules)
    reporting = {rule: sorted(set(rules.get(rule, ())) | legacy.get(rule, set()))
                 for rule in dict.fromkeys((*rules, *legacy))}
    if not reporting and not incomplete and not options:
        return

    if incomplete or not reporting:
        profiles = f" ({', '.join(sorted(incomplete))})" if incomplete else ""
        print(f"Unattended Wiki reporting needs configuration{profiles}. {CONFIGURE}")
    if not reporting:
        return

    path, previous = _authorization(home)
    publishing = {profile for profiles in reporting.values() for profile in profiles}
    current = {profile: read_allowlist(home, profile) for profile in installed if profile in publishing}
    authorized = dict(previous)
    additions = {}
    for rule, profiles in rules.items():
        seen = set(previous.get(rule, ()))
        if rule != explicit and rule not in previous:
            continue
        for profile in profiles:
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
        for profile in profiles:
            publication.setdefault(profile, []).append(rule)
        url, ref = rule.split(" ")[3:]
        missing = [profile for profile in profiles if profile in current and rule not in current[profile]]
        uninstalled = [profile for profile in profiles if profile not in installed]
        approved = [profile for profile in profiles if profile in current and rule in current[profile]]
        if uninstalled:
            print(f"Wiki reporting profile prerequisite for {url} {ref}: install {', '.join(uninstalled)}.")
        if missing:
            print(f"Local Wiki push approval missing for {', '.join(missing)}.")
            undeclared = [profile for profile in missing if profile in legacy.get(rule, ())]
            if undeclared:
                print(f"  Add `{rule}` under {', '.join(undeclared)} in command-approvals.yaml before opting in.")
        if missing or (uninstalled and rule not in authorized):
            print(f"  ./update.sh {APPROVE} {url} {ref[5:]}")
        if approved:
            print(f"Verified local Wiki push approval for {', '.join(approved)}: {rule}")
    report_approval_prerequisites(home, publication)
    print("Remote Wiki write access is unverified.")
