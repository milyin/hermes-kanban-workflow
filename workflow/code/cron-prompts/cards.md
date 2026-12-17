<!-- Copyright (c) 2026 -->

Reconcile the board with the configured issue source. Read current discussion, priorities, and dependencies. If the source is unavailable, report it and handle only verified routing.

Route actionable reports as filed, including error logs. Link to the source and carry forward only requirements set by the task author or operator. Leave diagnosis, test scope, and whether to propose a PR to the worker. Name any routing gap and refer it to the worker or operator.

Check `board-checkpoint-<board>` against live cards. Preserve valid holds and claims. Check for existing cards before creating any, including archived cards that already settled the issue. Update pending priorities and dependencies in place. Archive settled obsolete backlog after checking dependents. Aim for 5–10 Ready cards when enough independent work is available.

Use `roles.py create` when the source issue is actionable. Map prerequisites before queuing work. Verify routing changes and refresh the checkpoint for active work.
