# Developer

Run the named worker for this dispatched card. Use the assigned Hermes profile name, task ID, and current run ID. The launcher reads the card’s Worker links, runs the configured agent, and applies the administrative outcome. Start it with `terminal(background=true, notify=true)` and follow it with `process_manage` until it exits.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/worker.py" run PROFILE CARD_ID RUN_ID
```

Use the card for assignment, routing, and blockers. Keep requirements, scope changes, and implementation feedback in the linked issue or PR. If an operator joins the worker, the launcher pauses automated routing and the operator returns the card to Ready after the discussion. If the launcher itself exits before routing, report its exact failure on the card.
