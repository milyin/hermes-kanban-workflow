#!/usr/bin/env bash
# Copyright (c) 2026

set -euo pipefail

root=
if [[ ${1:-} == --deployment-root ]]; then
    if [[ $# -lt 2 || -z $2 || $2 == -* ]]; then
        printf 'Update failed: --deployment-root requires a directory.\n' >&2
        exit 2
    fi
    root=$2
    shift 2
fi
if [[ $# -eq 1 && ( $1 == -h || $1 == --help ) ]]; then
    printf 'Usage: ./update.sh\nRun enabled Field Service operations and synchronize the project workflow branch.\n'
    exit 0
fi
if [[ $# -ne 0 ]]; then
    printf 'Update failed: Unexpected argument %s. Run ./update.sh --help.\n' "$1" >&2
    exit 2
fi
root=$(CDPATH= cd -- "${root:-.}" && pwd -P)
home="$root/.hermes-local"
python="$home/workflow-venv/bin/python"
service="$home/kanban-workflow/code/field_service.py"
if [[ -L "$home" || ! -x "$python" || ! -r "$service" ]]; then
    printf 'Run the Hermes Kanban bootstrap to prepare this installation.\n' >&2
    exit 1
fi
exec "$python" -B "$service" --root "$root"
