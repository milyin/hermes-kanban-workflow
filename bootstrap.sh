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
    local parent=$1 template=$2 ref=$3 report cause status
    local GIT_TERMINAL_PROMPT=0
    export GIT_TERMINAL_PROMPT
    printf 'Cloning the shared workflow template into %s.\n' "$template" >&2
    staging=$(mktemp -d "$parent/.hermes-template.XXXXXXXX")
    # This script runs before the installer is available. Report only fixed
    # diagnostics from Git output, which can include credential-bearing URLs.
    if report=$(LC_ALL=C git -c core.hooksPath=/dev/null clone --no-tags --single-branch --branch "$ref" -- \
        "$repository" "$staging/checkout" </dev/null 2>&1 | LC_ALL=C awk '
        {
            line = tolower($0)
            if (line ~ /remote branch .* not found|could not find remote branch/) branch = 1
            if (line ~ /authentication failed|permission denied \(publickey|could not read (username|password)|repository not found|access denied|returned error: (401|403)/) access = 1
            if (line ~ /could not resolve|failed to connect|connection (reset|timed out|refused)/) network = 1
            if (line ~ /ssl certificate|certificate verification/) tls = 1
            if (line ~ /no space left on device|disk quota exceeded/) space = 1
            if (line ~ /permission denied|read-only file system/) permission = 1
        }
        END {
            if (branch) cause = "The selected branch was not found. Check --ref."
            else if (access) cause = "Check access to the shared workflow repository."
            else if (tls) cause = "Check Git TLS certificates and proxy settings."
            else if (network) cause = "Check the network connection and Git proxy settings."
            else if (space) cause = "Free space in the installation directory."
            else if (permission) cause = "Check write permissions in the installation directory."
            else cause = "Check Git access and write permissions in the installation directory."
            print cause
            printf "%d output records withheld", NR
        }'); then
        status=0
    else
        status=$?
    fi
    if [[ ${HERMES_INSTALL_VERBOSE:-0} == 1 ]]; then
        printf '  Shared template git clone exited with status %s (%s).\n' "$status" "${report#*$'\n'}" >&2
    fi
    if (( status != 0 )); then
        cause=${report%%$'\n'*}
        printf 'Bootstrap failed: shared workflow template clone exited with status %s. %s\n' \
            "$status" "${cause:-Check Git access and the installation directory.}" >&2
        return "$status"
    fi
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
import unicodedata

value = sys.argv[1]
try:
    value.encode("utf-8")
    if any(unicodedata.category(char) == "Cc" for char in value):
        print("Remove control characters from the installation directory and try again.", file=sys.stderr)
        sys.exit(2)
    home = Path.home().resolve()
    if value == "~" or value.startswith("~/"):
        candidate = (home / value[2:].lstrip("/")).resolve()
    elif value.startswith("~"):
        print("Use ~/ for your home directory or give the full path.", file=sys.stderr)
        sys.exit(2)
    else:
        candidate = Path(value).resolve()
    if candidate == home or (candidate.exists() and home.exists() and candidate.samefile(home)):
        print("Choose a subdirectory or another location. The installation directory cannot be your home directory.",
              file=sys.stderr)
        sys.exit(2)
    print(candidate)
except UnicodeError:
    print("Could not read the installation directory. Retype it using a UTF-8 terminal.", file=sys.stderr)
    sys.exit(2)
except (OSError, RuntimeError) as error:
    print(f"Could not resolve the installation directory: {error}", file=sys.stderr)
    sys.exit(2)
' "$1"
}

prepare_parent() {
    local directory=$1 runtime=$1/.hermes-local
    if [[ -L $runtime || -L $runtime/kanban-workflow ]]; then
        printf 'The Hermes runtime must use regular directories.\n' >&2
        return 1
    fi
    if ! mkdir -p -- "$directory" 2>/dev/null || [[ ! -w $directory || ! -x $directory ]]; then
        printf 'Could not prepare the installation directory. Choose a writable directory.\n' >&2
        return 1
    fi
    if ! mkdir -p -- "$runtime/kanban-workflow" 2>/dev/null ||
        [[ ! -w $runtime || ! -x $runtime || ! -w $runtime/kanban-workflow || ! -x $runtime/kanban-workflow ]]; then
        printf 'Could not prepare the Hermes runtime. Choose a directory with a writable .hermes-local path.\n' >&2
        return 1
    fi
}

main() {
    local parent= ref=$default_ref template legacy input candidate status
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
            --worker-model|--worker-effort)
                [[ $# -ge 3 && -n $2 ]] || fail "$1 requires a profile and a value"
                installer_args+=("$1" "$2" "$3")
                shift 3 ;;
            --enable-field-service-upstream|--enable-field-service-downstream)
                installer_args+=("$1")
                shift ;;
            --non-interactive)
                non_interactive=true
                installer_args+=("$1")
                shift ;;
            --verbose)
                export HERMES_INSTALL_VERBOSE=1
                shift ;;
            --parent|--ref)
                [[ $# -ge 2 && -n $2 ]] || fail "$1 requires a value"
                if [[ $1 == --parent ]]; then parent=$2; else ref=$2; fi
                shift 2 ;;
            -h|--help)
                printf '%s\n' \
                    "Usage: ${HERMES_KANBAN_BOOTSTRAP_PROG:-bootstrap.sh} [--non-interactive] [--parent DIRECTORY] [--ref BRANCH] [--workflow-repo OWNER/REPO] [--workflow-branch BRANCH] [--enable-field-service-upstream] [--enable-field-service-downstream] [--copilot-worker PROFILE] [--worker-model PROFILE MODEL] [--worker-effort PROFILE EFFORT] [--verbose]" \
                    "Use --parent with --non-interactive. For a fresh project, pass --workflow-repo '' for local Git." \
                    "Use --verbose for sanitized transfer and installation diagnostics."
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
        printf '\n%s\n\n' 'Hermes Kanban Workflow setup' >&2
        printf '%s\n' \
            'The directory you choose will be the root of this local Hermes instance.' \
            '  The .hermes-local/ directory stores the runtime and state.' \
            '  The shared workflow is installed inside .hermes-local/.' \
            '  Hermes creates a scratch directory for each card to clone the repositories it needs.' \
            '  The project workflow supplies repository settings, role prompts, and memory in .hermes-kanban-project-workflow/' \
            '  Setup shows the policy branch and asks before publishing it to GitHub.' \
            '  At the repository prompt, press Enter to start with local Git.' \
            '  The workflow starting branch defaults to main. Setup creates a branch for this installation.' >&2
    fi
    if [[ -n $parent ]]; then
        prepare_parent "$parent" || exit 1
    else
        printf '\nChoose a dedicated installation directory, for example ~/HERMES_DEV/HERMES_KANBAN_PREBINDGEN.\n' >&2
        printf 'Enter an absolute path or a path relative to %s.\n' "$(pwd -P)" >&2
        while [[ -z $parent ]]; do
            printf 'Installation directory > ' >&2
            IFS= read -r input <&3 || fail "Installation cancelled."
            if [[ -z $input ]]; then
                printf 'Enter an installation directory.\n' >&2
                continue
            fi
            if candidate=$(resolve_parent "$input"); then
                if prepare_parent "$candidate"; then
                    parent=$candidate
                fi
            else
                status=$?
                [[ $status == 2 ]] || exit "$status"
            fi
        done
    fi
    printf 'Using %s as the local Hermes instance root.\n' "$parent" >&2
    template=$parent/.hermes-local/kanban-workflow/source
    legacy=$parent/.hermes-kanban-workflow
    trap cleanup EXIT
    if [[ -e $template || -L $template ]]; then
        validate_checkout "$template"
        printf 'Using the existing shared workflow template at %s.\n' "$template" >&2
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
