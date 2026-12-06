#!/usr/bin/env bash
# Copyright (c) 2026

set -euo pipefail

fail() {
    printf 'Update failed: %s\n' "$*" >&2
    exit 1
}

argument_error() {
    fail "$1"$'\nRun ./update.sh --help for supported options.'
}

template_git() {
    git --no-replace-objects -C "$template" "$@"
}

require_clean_template() {
    local changes
    changes=$(template_git -c core.fsmonitor=false status --porcelain=v1 \
        --untracked-files=all --ignore-submodules=none) || fail "Could not check the template worktree."
    [[ -z $changes ]] || fail "The template checkout has local changes. Keep them before updating: $template"
}

main() {
    local root= template create_pr=false show_help=false
    while (( $# )); do
        case $1 in
            --deployment-root)
                [[ -z $root ]] || argument_error "Duplicate option: --deployment-root"
                [[ $# -ge 2 && -n $2 && $2 != -* ]] ||
                    argument_error "--deployment-root requires a directory."
                root=$2
                shift 2 ;;
            --create-pr) create_pr=true; shift ;;
            -h|--help) show_help=true; shift ;;
            *) argument_error "Unknown option: $1" ;;
        esac
    done
    if [[ $show_help == true ]]; then
        printf 'Usage: update.sh [--deployment-root DIRECTORY] [--create-pr] [--help]\n'
        printf 'Merge the template and project workflow upstreams, then refresh Hermes.\n'
        printf 'Use --create-pr to publish local changes in either repository for review.\n'
        return
    fi
    command -v git >/dev/null || fail "Install Git first."
    command -v python3 >/dev/null || fail "Install Python 3 first."
    template=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
    [[ $(template_git rev-parse --show-toplevel) == "$template" ]] ||
        fail "The template directory must be a Git checkout root: $template"
    if [[ -f $(template_git rev-parse --path-format=absolute --git-path MERGE_HEAD) ]]; then
        fail "A template merge is unresolved. Resolve and commit it, or run git merge --abort in $template. Then rerun the update."
    fi
    require_clean_template
    root=$(CDPATH= cd -- "${root:-$template/..}" && pwd -P)
    [[ $root == "${template%/*}" ]] || fail "The installation directory must contain the workflow checkout."
    [[ -d $root/.hermes-local && ! -L $root/.hermes-local ]] ||
        fail "There is no Hermes deployment at $root/.hermes-local. Run install.sh first."
    set --
    if [[ $create_pr == true ]]; then
        set -- --create-pr
    fi
    exec python3 -B "$template/scripts/template_update.py" "$template" "$root" "$@"
}

main "$@"
