#!/usr/bin/env bash

if [[ -z ${BASH_VERSION-} || ${BASH_SOURCE[0]} != "$0" ]]; then
    printf 'Run ./env.sh to open the project shell. Type exit to return.\n' >&2
    return 1
fi

set -euo pipefail

usage() {
    printf 'Usage: %s [--deployment-root DIRECTORY]\n' "$0"
}

template=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
if [[ ${1:-} == --deployment-root ]]; then
    [[ $# -ge 2 ]] || { usage >&2; exit 2; }
    shell_root=$2
    shift 2
else
    shell_root="$template/.."
fi
if [[ $# -eq 1 && ( $1 == --help || $1 == -h ) ]]; then
    usage
    exit 0
fi
[[ $# -eq 0 ]] || { usage >&2; exit 2; }
shell_root=$(CDPATH= cd -- "$shell_root" && pwd -P)
if [[ -L "$shell_root/.hermes-local" || ! -f "$shell_root/.hermes-local/kanban-workflow/workprompts-root" ]]; then
    printf 'Initialize a Hermes Kanban deployment in %s first.\n' "$shell_root" >&2
    exit 1
fi
cd -- "$shell_root"
export HERMES_KANBAN_WORKFLOW_ROOT="$template"
export HERMES_KANBAN_SHELL_ROOT="$shell_root"
unset DIRENV_DIR DIRENV_FILE DIRENV_DIFF DIRENV_WATCHES DIRENV_DUMP_FILE_PATH

startup=$(mktemp -d "${TMPDIR:-/tmp}/hermes-shell.XXXXXXXX")
trap 'rm -rf -- "$startup"' EXIT

user_shell=${SHELL:-bash}
if [[ ${user_shell##*/} == zsh ]]; then
    if [[ -n ${ZDOTDIR+x} ]]; then
        export HERMES_KANBAN_ZDOTDIR="$ZDOTDIR"
    else
        unset HERMES_KANBAN_ZDOTDIR
    fi
    cat > "$startup/.zshenv" <<'ZSHENV'
hermes_startup_zdotdir=$ZDOTDIR
if [[ -n ${HERMES_KANBAN_ZDOTDIR+x} ]]; then
    export ZDOTDIR=$HERMES_KANBAN_ZDOTDIR
else
    unset ZDOTDIR
fi
unset HERMES_KANBAN_ZDOTDIR
if [[ -r "${ZDOTDIR-$HOME}/.zshenv" ]]; then
    source "${ZDOTDIR-$HOME}/.zshenv"
fi
if [[ -n ${ZDOTDIR+x} ]]; then
    hermes_user_zdotdir=$ZDOTDIR
else
    unset hermes_user_zdotdir
fi
ZDOTDIR=$hermes_startup_zdotdir
unset hermes_startup_zdotdir
ZSHENV
    cat > "$startup/.zshrc" <<'ZSHRC'
if [[ -n ${hermes_user_zdotdir+x} ]]; then
    export ZDOTDIR=$hermes_user_zdotdir
else
    unset ZDOTDIR
fi
unset hermes_user_zdotdir
if [[ -r "${ZDOTDIR-$HOME}/.zshrc" ]]; then
    source "${ZDOTDIR-$HOME}/.zshrc"
fi
cd -- "$HERMES_KANBAN_SHELL_ROOT" && source "$HERMES_KANBAN_WORKFLOW_ROOT/.hermes-env.sh" || exit 1
ZSHRC
    ZDOTDIR="$startup" "$user_shell" -i
else
    cat > "$startup/bashrc" <<'BASHRC'
if [[ -r "$HOME/.bashrc" ]]; then
    source "$HOME/.bashrc"
fi
cd -- "$HERMES_KANBAN_SHELL_ROOT" && source "$HERMES_KANBAN_WORKFLOW_ROOT/.hermes-env.sh" || exit 1
BASHRC
    bash --rcfile "$startup/bashrc" -i
fi
