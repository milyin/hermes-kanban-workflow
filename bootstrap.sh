#!/usr/bin/env bash
# Copyright (c) 2026

set -euo pipefail

repository=https://github.com/milyin/hermes-kanban-workflow.git
default_ref=main
staging=
reserved=

fail() {
    printf 'Bootstrap failed: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [[ -n $reserved ]]; then
        rmdir -- "$reserved" 2>/dev/null || true
    fi
    if [[ -n $staging ]]; then
        rm -rf -- "$staging"
    fi
}

clone_template() {
    local parent=$1 template=$2 ref=$3
    local GIT_TERMINAL_PROMPT=0
    export GIT_TERMINAL_PROMPT
    staging=$(mktemp -d "$parent/.hermes-template.XXXXXXXX")
    git -c core.hooksPath=/dev/null clone --no-tags --single-branch --branch "$ref" -- \
        "$repository" "$staging/checkout" </dev/null
    mkdir -- "$template" || fail "The template path appeared during download: $template"
    reserved=$template
    python3 -c 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$staging/checkout" "$template"
    reserved=
}

owned_workflow_origin() {
    local origin=$1
    case $(printf '%s' "${origin%/}" | LC_ALL=C tr '[:upper:]' '[:lower:]' | sed 's/\.git$//') in
        https://github.com/milyin/hermes-kanban-workflow|git@github.com:milyin/hermes-kanban-workflow|\
        ssh://git@github.com/milyin/hermes-kanban-workflow|https://github.com/milyin/hermes_kanban_template|\
        git@github.com:milyin/hermes_kanban_template|ssh://git@github.com/milyin/hermes_kanban_template) return 0 ;;
        *) return 1 ;;
    esac
}

completed_deployment() {
    local settings=$1/.hermes-local/kanban-workflow
    [[ -f $settings/workprompts-root && -f $settings/kanban.py &&
        ! -e $settings/fresh-install-pending && ! -L $settings/fresh-install-pending ]]
}

require_update_upstream() {
    local template=$1 branch=$2 ref=$3 record values remote source tracking local_branch url
    if record=$(git -C "$template" config --local --get hermes.templateUpstream); then
        values=$(python3 -c '
import json, sys

try:
    record = json.loads(sys.argv[1])
    fields = [record[key] for key in ("remote", "source", "tracking", "branch")]
    if any(not isinstance(value, str) or not value or any(ord(char) < 33 for char in value)
           for value in fields):
        raise ValueError()
    print("\t".join(fields))
except (TypeError, ValueError, KeyError):
    sys.exit(1)
' "$record") || fail "The existing template has invalid managed upstream settings: $template"
        IFS=$'\t' read -r remote source tracking local_branch <<< "$values"
        [[ $local_branch == "$branch" ]] || fail "The existing template is not on its managed branch: $local_branch"
    else
        remote=$(git -C "$template" config --local --get "branch.$branch.remote") ||
            fail "The existing template branch $branch has no tracking remote."
        source=$(git -C "$template" config --local --get "branch.$branch.merge") ||
            fail "The existing template branch $branch has no tracking branch."
        tracking=$(git -C "$template" for-each-ref --format='%(upstream)' -- "refs/heads/$branch")
    fi
    [[ $source == "refs/heads/$ref" && $tracking == "refs/remotes/$remote/$ref" ]] ||
        fail "The existing template follows ${source#refs/heads/}. Choose the matching --ref or another installation parent."
    url=$(git -C "$template" config --local --get "remote.$remote.url") ||
        fail "The existing template has no URL for tracking remote $remote."
    owned_workflow_origin "$url" || fail "The template tracking remote has a different origin: $remote"
}

update_template() {
    local template=$1 ref=$2 parent=$3 root origin branch changes revision
    local GIT_TERMINAL_PROMPT=0
    export GIT_TERMINAL_PROMPT
    [[ -d $template && ! -L $template ]] || fail "The template path is not a regular directory: $template"
    root=$(git -C "$template" rev-parse --show-toplevel 2>/dev/null) ||
        fail "The existing path is not a template checkout: $template"
    [[ $root == "$template" ]] || fail "The existing path is not a checkout root: $template"
    origin=$(git -C "$template" config --local --get remote.origin.url) ||
        fail "The existing template has no origin: $template"
    owned_workflow_origin "$origin" || fail "The existing workflow checkout has a different origin: $template"
    branch=$(git -C "$template" symbolic-ref --quiet --short HEAD) ||
        fail "The existing template has a detached HEAD: $template"
    if completed_deployment "$parent"; then
        require_update_upstream "$template" "$branch" "$ref"
        [[ -f $template/update.sh && ! -L $template/update.sh ]] ||
            fail "The existing template has no updater: $template"
        if [[ -f "$template/scripts/field_service.py" ]]; then
            # The old updater may already have merged the new layout before setup was interrupted.
            revision=$(git -C "$template" rev-parse HEAD)
            if [[ $(git -C "$template" rev-parse --verify --quiet refs/hermes/runtime-update-pending) == "$revision" ]]; then
                HERMES_TEMPLATE_UPDATE_COMMIT=$revision bash "$template/install.sh" update </dev/null
                git -C "$template" update-ref --stdin <<EOF
update refs/hermes/runtime-source $revision
delete refs/hermes/runtime-update-pending $revision
EOF
            elif [[ ! -r "$parent/.hermes-local/kanban-workflow/code/field_service.py" ]]; then
                fail "The previous update has no recovery checkpoint. Restore its workflow source commit before retrying."
            fi
        else
            bash "$template/update.sh" --deployment-root "$parent" </dev/null
        fi
        return
    fi
    [[ $branch == "$ref" ]] ||
        fail "The existing template uses branch $branch. Switch it to $ref or choose another installation parent."
    changes=$(git -C "$template" -c core.fsmonitor=false status --porcelain=v1 \
        --untracked-files=all --ignore-submodules=none)
    [[ -z $changes ]] || fail "The existing template has local changes: $template"
    git -C "$template" fetch --no-tags --no-recurse-submodules -- "$repository" \
        "refs/heads/$ref:refs/remotes/origin/$ref" </dev/null
    revision=$(git -C "$template" rev-parse --verify "refs/remotes/origin/$ref^{commit}")
    git -C "$template" merge-base --is-ancestor HEAD "$revision" ||
        fail "The existing template has local commits absent from $ref: $template"
    if [[ -f $template/scripts/template_guard.py ]]; then
        python3 -B "$template/scripts/template_guard.py" "$template" "$revision"
    else
        git -C "$template" -c core.hooksPath=/dev/null merge --ff-only --no-overwrite-ignore "$revision"
    fi
    [[ $(git -C "$template" rev-parse HEAD) == "$revision" ]] ||
        fail "The template changed during the update: $template"
}

resolve_parent() {
    python3 -c '
from pathlib import Path
import sys

value = sys.argv[1]
try:
    home = Path.home().resolve()
    if value == "~" or value.startswith("~/"):
        candidate = (home / value[2:].lstrip("/")).resolve()
    elif value.startswith("~"):
        sys.exit("Use ~/ for your home directory or give the full path.")
    else:
        candidate = Path(value).resolve()
    if candidate == home or (candidate.exists() and home.exists() and candidate.samefile(home)):
        print("Choose a subdirectory or another location. The installation directory cannot be your home directory.",
              file=sys.stderr)
        sys.exit(2)
    print(candidate)
except (OSError, RuntimeError) as error:
    sys.exit(f"Could not resolve the installation directory: {error}")
' "$1"
}

main() {
    local parent= ref=$default_ref template legacy input status
    local installer_args=()
    while (( $# )); do
        case $1 in
            --workflow-repo)
                [[ $# -ge 2 ]] || fail "$1 requires a value"
                installer_args+=("$1" "$2")
                shift 2 ;;
            --workflow-branch)
                [[ $# -ge 2 && -n $2 ]] || fail "$1 requires a value"
                installer_args+=("$1" "$2")
                shift 2 ;;
            --enable-field-service-upstream|--enable-field-service-downstream)
                installer_args+=("$1")
                shift ;;
            --parent|--ref)
                [[ $# -ge 2 && -n $2 ]] || fail "$1 requires a value"
                if [[ $1 == --parent ]]; then parent=$2; else ref=$2; fi
                shift 2 ;;
            -h|--help)
                printf 'Usage: bootstrap.sh [--parent DIRECTORY] [--ref BRANCH] [--workflow-repo OWNER/REPO] [--workflow-branch BRANCH] [--enable-field-service-upstream] [--enable-field-service-downstream]\n'
                return ;;
            *) fail "Unknown option: $1" ;;
        esac
    done
    command -v git >/dev/null || fail "Install Git first."
    command -v python3 >/dev/null || fail "Install Python 3 first."
    [[ $ref != -* ]] && git check-ref-format "refs/heads/$ref" ||
        fail "Choose a valid Git branch with --ref."
    if [[ -n $parent ]]; then
        parent=$(resolve_parent "$parent") || exit "$?"
    fi
    if ! { exec 3</dev/tty; } 2>/dev/null; then
        fail "Run setup from an interactive terminal."
    fi
    printf '%s\n' \
        'Hermes Kanban Workflow setup' \
        'The directory you choose will be the root of this local Hermes instance.' \
        '  The .hermes-local/ directory stores the runtime and state.' \
        '  The shared workflow is installed inside .hermes-local/.' \
        '  Hermes creates a scratch directory for each card to clone the repositories it needs.' \
        '  The project workflow supplies repository settings, role prompts, and memory in .hermes-kanban-project-workflow/' \
        '    Setup commits missing workflow files and pushes them if you choose a GitHub workflow repository.' \
        '  At the repository prompt, press Enter to start with local Git.' \
        '  The workflow starting branch defaults to main. Setup creates a branch for this installation.' >&2
    while [[ -z $parent ]]; do
        printf 'Choose a dedicated installation directory, for example ~/HERMES_DEV/HERMES_KANBAN_PREBINDGEN.\n' >&2
        printf 'Enter an absolute path or a path relative to %s.\n' "$(pwd -P)" >&2
        printf 'Installation directory > ' >&2
        IFS= read -r input <&3 || fail "Installation cancelled."
        [[ -n $input ]] || continue
        if parent=$(resolve_parent "$input"); then
            break
        else
            status=$?
            [[ $status == 2 ]] || exit "$status"
        fi
    done
    mkdir -p -- "$parent"
    parent=$(resolve_parent "$parent") || exit "$?"
    printf 'Using %s as the local Hermes instance root.\n' "$parent" >&2
    [[ ! -L "$parent/.hermes-local" && ! -L "$parent/.hermes-local/kanban-workflow" ]] ||
        fail "The Hermes runtime must use regular directories."
    template=$parent/.hermes-local/kanban-workflow/source
    legacy=$parent/.hermes-kanban-workflow
    trap cleanup EXIT
    mkdir -p -- "${template%/*}"
    if [[ -e $template || -L $template ]]; then
        [[ -d $template && ! -L $template ]] || fail "The workflow source path is occupied: $template"
        if completed_deployment "$parent"; then
            require_update_upstream "$template" "$(git -C "$template" branch --show-current)" "$ref"
        else
            update_template "$template" "$ref" "$parent"
        fi
    elif [[ -e $legacy || -L $legacy ]]; then
        [[ -d $legacy/.git && ! -L $legacy/.git ]] ||
            fail "The external workflow must be an independent checkout to move it into Hermes."
        update_template "$legacy" "$ref" "$parent"
        if [[ -w $legacy ]]; then
            mv -- "$legacy" "$template"
        else
            # macOS requires write access on a directory when changing its parent.
            chmod u+w "$legacy"
            if ! mv -- "$legacy" "$template"; then
                chmod u-w "$legacy"
                fail "Could not move the existing workflow source into the Hermes runtime."
            fi
            chmod u-w "$template"
        fi
    else
        if completed_deployment "$parent"; then
            fail "This Hermes installation is already bound to another workflow checkout. Preserve it and choose a different installation directory."
        fi
        clone_template "$parent" "$template" "$ref"
    fi
    [[ -f $template/install.sh && ! -L $template/install.sh ]] ||
        fail "The selected template branch has no installer: $ref"
    cleanup
    trap - EXIT
    cd -- "$parent"
    HERMES_INSTALL_PARENT=$parent exec bash "$template/install.sh" ${installer_args[@]+"${installer_args[@]}"} <&3 3<&-
}

main "$@"
