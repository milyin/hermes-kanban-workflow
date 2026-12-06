#!/usr/bin/env bash
# Copyright (c) 2026

set -euo pipefail

usage() {
    printf 'Usage: ./quota.sh\n'
    printf 'Show Codex quota, reset times, and catch-up times for this deployment.\n'
}

deployment_root=
if [[ ${1:-} == --deployment-root ]]; then
    if [[ -z ${2:-} || $2 == -* ]]; then
        usage >&2
        exit 2
    fi
    deployment_root=$2
    shift 2
fi
if [[ $# -eq 1 && ( $1 == -h || $1 == --help ) ]]; then
    usage
    exit 0
fi
if [[ $# -ne 0 ]]; then
    usage >&2
    exit 2
fi

if [[ -n "$deployment_root" ]]; then
    deployment_root=$(CDPATH= cd -- "$deployment_root" && pwd -P)
    home="$deployment_root/.hermes-local"
else
    template=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
    workspace=$(python3 -B "$template/scripts/project.py" --default-workspace "$template")
    home=$(python3 -B "$template/scripts/project.py" --home "$workspace")
fi
python="$home/workflow-venv/bin/python"
proxy="$home/kanban-workflow/code/proxy_cron.py"
if [[ -L "$home" || ! -x "$python" || ! -r "$proxy" ]]; then
    printf 'Hermes Kanban workflow runtime is unavailable at %s. Run ./install.sh init from the workflow checkout.\n' \
        "$home" >&2
    exit 1
fi

exec "$python" -B "$proxy" --quota-text
