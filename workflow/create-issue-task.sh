#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf 'Usage: %s [--assignee PROFILE] <GitHub issue URL or path>\n' "$0"
}

if [[ $# -eq 1 && ( $1 == --help || $1 == -h ) ]]; then
    usage
    exit 0
fi
assignee=
if [[ ${1:-} == --assignee && ${2:-} ]]; then
    assignee=$2
    shift 2
fi
if [[ $# -ne 1 || -z ${1:-} || $1 == -* ]]; then
    usage >&2
    exit 2
fi

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
case $here in
    */.hermes-local/kanban-workflow/code) default_home=${here%/kanban-workflow/code} ;;
    */.hermes-local/kanban-workflow) default_home=${here%/kanban-workflow} ;;
    */.hermes-local/kanban-workflow/source/workflow) default_home=${here%/kanban-workflow/source/workflow} ;;
    *) default_home=${here%/*/*}/.hermes-local ;;
esac
runtime_home=${HERMES_KANBAN_HOME:-${HERMES_HOME:-$default_home}}
export HERMES_HOME="$runtime_home"
export HERMES_KANBAN_HOME="$runtime_home"
if [[ -d "$HERMES_HOME/bin" ]]; then
    export PATH="$HERMES_HOME/bin:$PATH"
fi

issue_path=$1
printf -v body 'Work on this issue and prepare a pull request.\n\nIssue: %s' "$issue_path"
if [[ -z $assignee && -f "$HERMES_HOME/kanban-workflow/workprompts-root" ]]; then
    if [[ ! $issue_path =~ ^(https://github\.com/)?([[:alnum:]_.-]+/[[:alnum:]_.-]+)/issues/([1-9][0-9]*)/?$ ]]; then
        printf 'Expected a GitHub issue URL or owner/repository/issues/number.\n' >&2
        exit 2
    fi
    repository=${BASH_REMATCH[2]}
    issue=${BASH_REMATCH[3]}
    command=("$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/roles.py"
        create "Work on $repository issue #$issue" --body "https://github.com/$repository/issues/$issue"
        --key "github-issue:$(printf '%s' "$repository" | tr '[:upper:]' '[:lower:]'):$issue")
else
    board=${HERMES_KANBAN_BOARD:-$("$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/code/deployment.py" --board "$HERMES_HOME")}
    command=(hermes kanban --board "$board" create "Work on issue $issue_path"
        --workspace scratch --body "$body")
    if [[ -n $assignee ]]; then
        command+=(--assignee "$assignee")
    fi
fi

printf '%q' "${command[0]}"
printf ' %q' "${command[@]:1}"
printf '\n'
exec "${command[@]}"
