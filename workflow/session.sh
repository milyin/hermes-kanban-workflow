#!/usr/bin/env bash
set -euo pipefail

usage() {
    if [[ -n "$deployment_root" ]]; then
        printf 'Usage: ./session.sh <worker> <card-id> [--board <board>] [--take [--force] | --forget-copilot]\n'
    else
        printf 'Usage: %s [--deployment-root DIRECTORY] <worker> <card-id> [--board <board>] [--take [--force] | --forget-copilot]\n' "$0"
    fi
    printf 'View the live or saved transcript by default. Use --take for exclusive interactive control.\n'
    printf 'Use --take --force to skip startup cooldown and memory pressure checks when resuming.\n'
    printf 'Use --forget-copilot to delete a saved Copilot conversation.\n'
}

deployment_root=
if [[ ${1:-} == --deployment-root ]]; then
    if [[ -z ${2:-} || $2 == -h || $2 == --help ]]; then
        usage >&2
        exit 2
    fi
    deployment_root=$2
    shift 2
fi
case ${1:-} in
    -h|--help)
        usage
        exit 0
        ;;
    '')
        usage >&2
        exit 2
        ;;
esac

template=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
if [[ -n "$deployment_root" ]]; then
    deployment_root=$(CDPATH= cd -- "$deployment_root" && pwd -P)
    workflow_home="$deployment_root/.hermes-local"
else
    workflow_home=${HERMES_KANBAN_HOME:-${HERMES_HOME:-${template%/*}/.hermes-local}}
fi
workflow_python="$workflow_home/workflow-venv/bin/python"
if [[ -e "$workflow_home/kanban-workflow/uninstalled" || -L "$workflow_home/kanban-workflow/uninstalled" ]]; then
    printf 'Workflow is uninstalled. Run ./install.sh init from the retained checkout.\n' >&2
    exit 1
fi
if [[ -L "$workflow_home" || ! -x "$workflow_python" || ! -f "$workflow_home/kanban-workflow/workprompts-root" ]]; then
    printf 'Initialize a Hermes Kanban deployment at %s first.\n' "$workflow_home" >&2
    exit 1
fi
if [[ -n "$deployment_root" ]]; then
    workflow_path=":$PATH:"
    for previous_home in "${HERMES_KANBAN_HOME:-}" "${HERMES_HOME:-}"; do
        if [[ -n "$previous_home" && "$previous_home" != "$workflow_home" ]]; then
            while [[ "$workflow_path" == *":$previous_home/bin:"* ]]; do
                workflow_path=${workflow_path//":$previous_home/bin:"/:}
            done
        fi
    done
    workflow_path=${workflow_path#:}
    PATH=${workflow_path%:}
    if [[ -d "$workflow_home/bin" && ${PATH%%:*} != "$workflow_home/bin" ]]; then
        export PATH="$workflow_home/bin:$PATH"
    fi
    unset HERMES_KANBAN_DB HERMES_KANBAN_BOARD HERMES_KANBAN_TASK HERMES_KANBAN_RUN_ID \
          HERMES_KANBAN_WORKSPACES_ROOT HERMES_KANBAN_ATTACHMENTS_ROOT
    export HERMES_HOME="$workflow_home" HERMES_KANBAN_HOME="$workflow_home" CODEX_HOME="$workflow_home/codex"
fi
if [[ -z ${HERMES_KANBAN_BOARD-} ]]; then
    deployment="$workflow_home/kanban-workflow/code/deployment.py"
    [[ -r "$deployment" ]] || deployment="$template/scripts/deployment.py"
    HERMES_KANBAN_BOARD=$("$workflow_python" "$deployment" --board "$workflow_home")
    export HERMES_KANBAN_BOARD
fi
python="${HERMES_WORKFLOW_PYTHON:-$workflow_python}"
runtime="$workflow_home/kanban-workflow/worker.py"
if [[ ! -x "$python" || ! -r "$runtime" ]]; then
    printf 'Install or update the Hermes Kanban workflow using INSTALLATION.md.\n' >&2
    exit 1
fi

exec "$python" "$runtime" connect "$@"
