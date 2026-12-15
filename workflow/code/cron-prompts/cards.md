<!-- Copyright (c) 2026 -->

Reconcile the board with the configured issue source. Read current discussion, priorities, and dependencies. If the source is unavailable, report it and handle only verified routing.

Route an actionable error log as filed. Link to the original report and any explicit decisions by the task author or operator. Carry forward only their recorded requirements, acceptance criteria, stopping conditions, and deliverables. Leave diagnosis, test scope, and whether the findings call for a PR to the assigned worker within the recorded scope. If routing depends on an unresolved decision, identify the gap and refer it to the worker or operator who can resolve it.

Check `board-checkpoint-<board>` against live cards. Preserve valid holds and claims. Check for existing cards before creating any, including archived cards that already settled the issue. Update pending priorities and dependencies in place. Archive settled obsolete backlog after checking dependents. Aim for 5–10 Ready cards when enough independent work is available.

Use `roles.py create` when the source issue is actionable. Map prerequisites before queuing work. Verify routing changes and refresh the checkpoint for active work.
