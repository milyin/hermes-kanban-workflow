#!/usr/bin/env bash
# Copyright (c) 2026

set -euo pipefail

root=$PWD
if [[ ${1-} == --deployment-root ]]; then
    root=${2:?--deployment-root requires a directory}
    shift 2
fi
runtime="$root/.hermes-local"
if [[ -e "$runtime/kanban-workflow/uninstalled" || -L "$runtime/kanban-workflow/uninstalled" ]]; then
    printf 'Workflow is uninstalled. Run ./install.sh init from the retained checkout.\n' >&2
    exit 1
fi
python="$runtime/workflow-venv/bin/python"
service="$runtime/kanban-workflow/code/field_service.py"
if [[ -L $runtime || ! -x $python || ! -r $service ]]; then
    printf 'Run the Hermes Kanban bootstrap to prepare this installation.\n' >&2
    exit 1
fi
exec "$python" -B "$service" --deployment-root "$root" "$@"
