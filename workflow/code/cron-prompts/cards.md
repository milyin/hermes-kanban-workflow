<!-- Copyright (c) 2026 -->

Reconcile the board with the configured issue source. Read current discussion, priorities, and dependencies. If the source is unavailable, report it and handle only verified routing.

Check `board-checkpoint-<board>` against live cards. Preserve valid holds and claims. Check for existing cards before creating any, including archived cards that already settled the issue. Update pending priorities and dependencies in place. Archive settled obsolete backlog after checking dependents. Aim for 5–10 Ready cards when enough independent work is available.

Use `roles.py create` for actionable issues with scope, acceptance checks, and any target branch recorded in the source issue. Use a short title and a body containing only typed Worker links. Use the lowercase canonical source key and typed Worker links. Map each prerequisite before queuing its dependent. Read back the lane, priority, dependencies, and holds after changes. Refresh the checkpoint with active rows, recording stalls, owners, and follow-ups for recovery that needs the operational pass.
