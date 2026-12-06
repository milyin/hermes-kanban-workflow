# Shared settings for the project shell, direnv, and installer.
if [[ -n ${ZSH_VERSION-} ]]; then
    hermes_env_file=${(%):-%x}
else
    hermes_env_file=${BASH_SOURCE[0]}
fi

hermes_template=$(CDPATH= cd -- "$(dirname -- "$hermes_env_file")" && pwd -P) || return 1
unset hermes_env_file
hermes_workspace=${HERMES_KANBAN_SHELL_WORKSPACE:-${HERMES_KANBAN_SHELL_ROOT:-}}
if [[ -z "$hermes_workspace" ]]; then
    hermes_workspace=$(python3 "$hermes_template/scripts/project.py" --default-workspace "$hermes_template") || return 1
fi
hermes_home=$(python3 "$hermes_template/scripts/project.py" --home "$hermes_workspace") || return 1
hermes_python="$hermes_home/workflow-venv/bin/python"
if [[ ! -f "$hermes_python" || ! -x "$hermes_python" ]]; then
    if [[ -f "$hermes_home/kanban-workflow/project-ref" ||
          -f "$hermes_home/kanban-workflow/plain-repository.json" ||
          -f "$hermes_home/kanban-workflow/codex_runner.py" ]]; then
        printf 'Workflow Python is missing or not executable at %s. Run ./install.sh init from the workflow checkout.\n' \
            "$hermes_python" >&2
        unset hermes_template hermes_workspace hermes_home hermes_python
        return 1
    fi
    hermes_python=python3
fi
hermes_dashboard_exports=
if [[ ${HERMES_DASHBOARD_PORT+x} && -f "$hermes_home/dashboard.env" ]]; then
    hermes_dashboard_exports=$("$hermes_python" "$hermes_template/scripts/hermes_dashboard.py" \
        --export-settings "$hermes_home/dashboard.env" 2>/dev/null) || hermes_dashboard_exports=
fi

if ! hermes_project_board=$("$hermes_python" "$hermes_template/scripts/project.py" --board "$hermes_workspace"); then
    unset hermes_template hermes_workspace hermes_dashboard_exports hermes_home hermes_python hermes_project_board
    return 1
fi

if [[ -n ${HERMES_KANBAN_HOME-} && "$HERMES_KANBAN_HOME" != "$hermes_home" ]]; then
    hermes_previous_bin="$HERMES_KANBAN_HOME/bin"
    hermes_path=":$PATH:"
    while [[ "$hermes_path" == *":$hermes_previous_bin:"* ]]; do
        hermes_path=${hermes_path//":$hermes_previous_bin:"/:}
    done
    hermes_path=${hermes_path#:}
    export PATH="${hermes_path%:}"
    unset hermes_previous_bin hermes_path
    unset HERMES_DASHBOARD_ACCESS HERMES_DASHBOARD_SSH_HOST \
          HERMES_DASHBOARD_SSH_USER HERMES_DASHBOARD_SSH_PORT HERMES_DASHBOARD_FORWARD_PORT
fi
export HERMES_HOME="$hermes_home"
export HERMES_KANBAN_HOME="$HERMES_HOME"
export HERMES_KANBAN_WORKSPACE="$hermes_workspace"
export HERMES_DASHBOARD_FILES_ROOT="$hermes_workspace"
export CODEX_HOME="$HERMES_HOME/codex"
export HERMES_KANBAN_PROMPT='(hermes) '

if [[ $- == *i* && ${PS1-} != "$HERMES_KANBAN_PROMPT"* && ${PS1-} != *'${HERMES_KANBAN_PROMPT-}'* ]]; then
    PS1="$HERMES_KANBAN_PROMPT${PS1-}"
fi

unset HERMES_KANBAN_DB HERMES_KANBAN_BOARD HERMES_KANBAN_TASK HERMES_KANBAN_RUN_ID \
      HERMES_KANBAN_WORKSPACES_ROOT HERMES_KANBAN_ATTACHMENTS_ROOT

if [[ -n "$hermes_project_board" ]]; then
    export HERMES_KANBAN_BOARD="$hermes_project_board"
fi
unset hermes_project_board

if [[ -d "$HERMES_HOME/bin" && ${PATH%%:*} != "$HERMES_HOME/bin" ]]; then
    export PATH="$HERMES_HOME/bin:$PATH"
fi

eval "$hermes_dashboard_exports"
if [[ ( ${HERMES_DASHBOARD_PORT+x} || -f "$hermes_home/dashboard.env" ) &&
      ( ${HERMES_DASHBOARD_AUTOSTART:-1} != 0 || $- == *i* || ${DIRENV_IN_ENVRC:-0} == 1 ) ]]; then
    "$hermes_python" "$hermes_template/scripts/hermes_dashboard.py" --workspace "$hermes_workspace" || true
fi
unset hermes_template hermes_workspace hermes_dashboard_exports hermes_home hermes_python
