<!-- Copyright (c) 2026 -->

Keep enough actionable cards to cover the next steps in the project plans you memorised. Check the board and use `gh` to check GitHub issues before creating issues or cards. Reprioritize or correct existing backlog cards, archive obsolete ones, and update dependencies.

Create unassigned cards in Triage with the workflow command below. Publish the task scope, acceptance criteria, and any target branch in the linked issue or PR first. Use a `## Worker links` heading and one fenced JSON object in the card body. Use the keys `repositories`, `issues`, `pull_requests`, and `wiki_pages` with lists of GitHub URLs. Include at least one URL and keep only the links needed to run and review the task. Give each task a stable key so a retry uses the same card.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/roles.py" create "TITLE" --key "TASK_KEY" --body "CARD_BODY"
```
