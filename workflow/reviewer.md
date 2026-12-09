# Reviewer

Run the named worker for this dispatched review. Use the assigned Hermes profile name, task ID, and current run ID. The launcher passes the card’s Worker links to the review session and applies its administrative verdict. Start it with `terminal(background=true, notify=true)` and follow it with `process_manage` until it exits.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/worker.py" run PROFILE CARD_ID RUN_ID
```

Keep review findings and scope decisions in the linked issue or PR. Use the card for routing and blockers. The launcher returns requested changes to the recorded Developer and restores that assignment when review reaches Done. If an operator joins the worker, the operator returns the card to Ready after the discussion.
