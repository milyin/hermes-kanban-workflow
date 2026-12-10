<!-- Copyright (c) 2026 -->

Keep enough actionable cards to cover the next steps in the project plans you memorised. Check the board and use `gh` to check GitHub issues before creating issues or cards. Reprioritize or correct existing backlog cards, archive obsolete ones, and update dependencies.

File actionable issue cards with the workflow command below. It assigns the Developer and enters the card in the native queue with its dependencies. Publish the task scope, acceptance criteria, and any target branch in the linked issue or PR first. Start the card body with `## Purpose` and one or two sentences explaining the outcome and why it matters. Follow with `## Worker links` and at least one typed Markdown link bullet: `- Repository: [label](URL)`, `- Issue: [label](URL)`, `- Pull request: [label](URL)`, or `- Wiki page: [label](URL)`. Use specific labels, include only links needed to run and review the task, and do not duplicate them as JSON. Give each task a stable key so a retry uses the same card.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/roles.py" create "TITLE" --key "TASK_KEY" --body "CARD_BODY"
```
