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

validate_checkout() {
    local source=$1
    [[ -d $source && ! -L $source && -d $source/.git && ! -L $source/.git ]] ||
        fail "The workflow source path is occupied: $source"
    local origin changes
    origin=$(git -C "$source" config --local --get remote.origin.url) &&
        owned_workflow_origin "$origin" || fail "The workflow source has a different origin: $source"
    git -C "$source" symbolic-ref --quiet HEAD >/dev/null ||
        fail "Check out a workflow branch before running setup: $source"
    changes=$(git -C "$source" status --porcelain --untracked-files=all)
    [[ -z $changes ]] ||
        fail "The workflow source has local changes. Preserve them before running setup: $source"
}

migrate_checkout() {
    local legacy=$1 source=$2 parent=$3 head
    validate_checkout "$legacy"
    if [[ -f $parent/.hermes-local/kanban-workflow/kanban.py ]]; then
        if [[ ! -f $legacy/scripts/field_service.py ]]; then
            GIT_TERMINAL_PROMPT=0 bash "$legacy/update.sh" --deployment-root "$parent" </dev/null
        else
            head=$(git -C "$legacy" rev-parse HEAD)
            if [[ $(git -C "$legacy" rev-parse --verify --quiet refs/hermes/runtime-update-pending) == "$head" ]]; then
                HERMES_TEMPLATE_UPDATE_COMMIT=$head bash "$legacy/install.sh" update </dev/null
                git -C "$legacy" update-ref --stdin <<EOF
update refs/hermes/runtime-source $head
delete refs/hermes/runtime-update-pending $head
EOF
            fi
        fi
    fi
    # macOS requires write access on a directory when changing its parent.
    chmod u+w "$legacy"
    mv -- "$legacy" "$source"
    chmod u-w "$source"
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
    local non_interactive=false
    local installer_args=()
    while (( $# )); do
        case $1 in
            --workflow-repo)
                [[ $# -ge 2 ]] || fail "$1 requires a value"
                installer_args+=("$1" "$2")
                shift 2 ;;
            --workflow-branch|--copilot-worker)
                [[ $# -ge 2 && -n $2 ]] || fail "$1 requires a value"
                installer_args+=("$1" "$2")
                shift 2 ;;
            --enable-field-service-upstream|--enable-field-service-downstream)
                installer_args+=("$1")
                shift ;;
            --non-interactive)
                non_interactive=true
                installer_args+=("$1")
                shift ;;
            --parent|--ref)
                [[ $# -ge 2 && -n $2 ]] || fail "$1 requires a value"
                if [[ $1 == --parent ]]; then parent=$2; else ref=$2; fi
                shift 2 ;;
            -h|--help)
                printf '%s\n' \
                    "Usage: bootstrap.sh [--non-interactive] [--parent DIRECTORY] [--ref BRANCH] [--workflow-repo OWNER/REPO] [--workflow-branch BRANCH] [--enable-field-service-upstream] [--enable-field-service-downstream] [--copilot-worker PROFILE]" \
                    "Use --parent with --non-interactive. For a fresh project, pass --workflow-repo '' for local Git."
                return ;;
            *) fail "Unknown option: $1" ;;
        esac
    done
    if "$non_interactive" && [[ -z $parent ]]; then
        fail "Use --parent DIRECTORY to choose a project destination with --non-interactive."
    fi
    command -v git >/dev/null || fail "Install Git first."
    command -v python3 >/dev/null || fail "Install Python 3 first."
    [[ $ref != -* ]] && git check-ref-format "refs/heads/$ref" ||
        fail "Choose a valid Git branch with --ref."
    if [[ -n $parent ]]; then
        parent=$(resolve_parent "$parent") || exit "$?"
    fi
    if "$non_interactive"; then
        export GIT_TERMINAL_PROMPT=0
        exec 3</dev/null
    else
        if ! { exec 3</dev/tty; } 2>/dev/null; then
            fail "Run setup from an interactive terminal or use --non-interactive with --parent DIRECTORY."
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
    fi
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
        validate_checkout "$template"
    elif [[ -e $legacy || -L $legacy ]]; then
        migrate_checkout "$legacy" "$template" "$parent"
    elif [[ -f "${template%/*}/workprompts-root" ]]; then
        fail "This Hermes installation is already bound to another workflow checkout. Preserve it and choose a different installation directory."
    else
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
