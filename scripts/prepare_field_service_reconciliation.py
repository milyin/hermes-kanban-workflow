"""Prepare a reviewable Git bundle for a Field Service squash ancestry conflict."""
# Copyright (c) 2026

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote

from project import github_repo
from template_update import MERGE_IDENTITY


CANDIDATE_REF = "refs/heads/field-service-candidate"


def github_json(endpoint, *options):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", *options, endpoint],
                            capture_output=True, text=True, check=True, timeout=90)
    return json.loads(result.stdout)


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def verify_review(repository, branch, pr, review, reviewed, landed):
    endpoint = f"repos/{repository}/pulls/{pr}"
    pull = github_json(endpoint)
    if (pull.get("merged") is not True or pull["base"]["repo"]["full_name"].lower() != repository
            or pull["base"]["ref"] != branch or pull["head"]["sha"] != reviewed
            or pull.get("merge_commit_sha") != landed):
        raise ValueError("GitHub does not attest that this PR head landed at the specified commit and upstream.")

    merged_at = timestamp(pull["merged_at"])
    reviews = [entry for page in github_json(f"{endpoint}/reviews", "--paginate", "--slurp") for entry in page]
    # GitHub lists reviews in chronological order. Ignore comments and pending reviews.
    approval = next((entry for entry in reviews if entry["id"] == review), None)
    if (approval is None or approval["state"] != "APPROVED" or approval["commit_id"] != reviewed
            or approval["user"]["id"] == pull["user"]["id"]
            or timestamp(approval["submitted_at"]) > merged_at):
        raise ValueError("GitHub does not record an independent approval for this exact head before landing.")

    reviewer = approval["user"]
    for entry in reviews[reviews.index(approval) + 1:]:
        if (entry["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"} and entry.get("user")
                and entry["user"]["id"] == reviewer["id"]
                and timestamp(entry["submitted_at"]) <= merged_at):
            raise ValueError("The specified approval was superseded before landing.")

    login = quote(reviewer["login"], safe="")
    access = github_json(f"repos/{repository}/collaborators/{login}/permission")
    # GitHub reports Maintain as Write and Triage as Read in the effective base permission.
    if (access.get("permission") not in {"write", "admin"}
            or (access.get("user") or {}).get("id") != reviewer["id"]):
        raise ValueError("GitHub does not verify Write or higher repository access for the approving account.")
    return approval["html_url"]


def prepare(args):
    repository = github_repo(args.repository)
    review_url = verify_review(repository, args.branch, args.pr, args.review, args.reviewed, args.landed)
    pull_url = f"https://github.com/{repository}/pull/{args.pr}"
    installed, reviewed, landed = args.installed, args.reviewed, args.landed
    snapshot = args.snapshot.resolve(strict=True)
    output = args.output.absolute()

    # Proofs use a fresh object store and the default Git merge behavior.
    fetch_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    fetch_env["GIT_TERMINAL_PROMPT"] = "0"
    proof_env = dict(fetch_env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    with tempfile.TemporaryDirectory(prefix="hermes-reconciliation-") as temporary:
        scratch = Path(temporary)

        def proof(*arguments, check=True, network=False):
            return subprocess.run(["git", "--no-replace-objects", "-C", str(scratch), *arguments],
                                  env=fetch_env if network else proof_env, capture_output=True, text=True,
                                  check=check, timeout=90)

        proof("init", "--bare", "--template=")
        proof("bundle", "verify", str(snapshot))
        proof("fetch", "--no-tags", "--", str(snapshot), "HEAD:refs/hermes/installed")
        if proof("rev-parse", "refs/hermes/installed").stdout.strip() != installed:
            raise ValueError("The snapshot HEAD does not match the recorded installed commit.")

        proof("-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "fetch", "--no-tags",
              "--no-recurse-submodules", "--", f"https://github.com/{repository}.git",
              f"refs/heads/{args.branch}:refs/hermes/upstream", f"refs/pull/{args.pr}/head:refs/hermes/reviewed",
              network=True)
        upstream = proof("rev-parse", "refs/hermes/upstream").stdout.strip()
        if (proof("rev-parse", "refs/hermes/reviewed").stdout.strip() != reviewed
                or proof("merge-base", "--is-ancestor", landed, upstream, check=False).returncode):
            raise ValueError("Fetched Git history does not match the reviewed head and upstream landing.")
        if len(proof("rev-list", "--parents", "-n", "1", landed).stdout.split()) != 2:
            raise ValueError("Expected a landed commit with one parent.")

        tree = proof("rev-parse", f"{landed}^{{tree}}").stdout.strip()
        if proof("rev-parse", f"{reviewed}^{{tree}}").stdout.strip() != tree:
            raise ValueError("The reviewed and landed trees differ.")

        replay = proof("merge-tree", "--write-tree", installed, reviewed, check=False)
        if replay.returncode == 1:
            raise ValueError(f"The installed and reviewed commits still conflict.\n{replay.stdout}{replay.stderr}")
        replay.check_returncode()
        if replay.stdout.strip() != tree:
            paths = proof("diff", "--name-status", tree, replay.stdout.strip(), "--").stdout
            raise ValueError(f"The reviewed tree leaves uncovered local changes.\n{paths}")

        direct = proof("merge-tree", "--write-tree", installed, landed, check=False)
        if direct.returncode != 1:
            direct.check_returncode()
            raise ValueError("Git can merge the installed and landed commits directly.")

        message = ("Reconcile installed Field Service history with upstream\n\n"
                   f"Reviewed head: {reviewed}\nPull request: {pull_url}\nApproval: {review_url}")
        candidate = proof(*MERGE_IDENTITY, "commit-tree", tree, "-p", installed, "-p", landed,
                          "-m", message).stdout.strip()
        updated_tree = proof("merge-tree", "--write-tree", candidate, upstream).stdout.strip()
        if updated_tree != proof("rev-parse", f"{upstream}^{{tree}}").stdout.strip():
            raise ValueError("Merging the candidate with current upstream changes the upstream tree.")

        proof("update-ref", CANDIDATE_REF, candidate)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".hermes-candidate-") as staging:
            bundle = Path(staging) / "candidate.bundle"
            proof("bundle", "create", str(bundle), CANDIDATE_REF, f"^{installed}", f"^{landed}")
            bundle.chmod(0o600)
            os.link(bundle, output)

    return {"candidate": candidate, "parents": [installed, landed], "tree": tree, "upstream_checked": upstream,
            "reviewed": reviewed, "approval": review_url, "direct_conflict": direct.stdout.partition("\n")[2].strip(),
            "bundle": str(output), "ref": CANDIDATE_REF}


def commit_id(value):
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError("expected a full lowercase Git commit ID")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repository", required=True, help="GitHub upstream in owner/repository form")
    parser.add_argument("--branch", required=True, help="upstream branch named on the conflict")
    parser.add_argument("--pr", required=True, type=int, help="merged reconciliation PR number")
    parser.add_argument("--review", required=True, type=int, help="independent GitHub approval ID")
    parser.add_argument("--snapshot", required=True, type=Path, help="full Git bundle whose HEAD is the installed commit")
    parser.add_argument("--output", required=True, type=Path, help="new candidate bundle path")
    for name in ("installed", "reviewed", "landed"):
        parser.add_argument(f"--{name}", required=True, type=commit_id)
    args = parser.parse_args()
    try:
        print(json.dumps(prepare(args), indent=2))
    except subprocess.CalledProcessError as error:
        print(f"Field Service candidate preparation failed. {error}\n{error.stdout or ''}{error.stderr or ''}",
              file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Field Service candidate preparation failed. {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
