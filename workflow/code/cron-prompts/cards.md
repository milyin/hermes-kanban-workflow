<!-- Copyright (c) 2026 -->

Keep enough actionable cards to cover the next steps in the project plans you memorised. Check what already exists and create only the GitHub issues and cards needed to fill the gaps. Reprioritize or correct existing backlog cards, archive obsolete ones, and update dependencies.

Create unassigned cards in Triage with the workflow command below. Hermes gives each card its own scratch directory. State the target repository and branch for each change when the project defaults do not make them clear. Give each task a stable key so a retry uses the same card.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/roles.py" create "TITLE" --key "TASK_KEY" --body "CARD_BODY"
```
