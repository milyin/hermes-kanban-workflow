# Repository instructions

## Prompt writing

Keep prompts short and plain. State what the worker needs to act. Omit repeated or implied details and put tool instructions in tool help.

Profiles are configurable. Projects can add, rename, or remove them. In prompts, describe who should act by responsibility or by the recorded assignment. Address the current profile directly when the instruction is for it.

Use explicit profile names only when the workflow needs a specific configured name, such as a routing argument. Resolve that name from the current configuration or card when possible. Keep required identifiers, such as tool names and configuration keys, exact.

Write required actions, inputs, and stopping conditions directly in working prompts. Do not reference `doc/PROJECT.md` or other project documentation from working prompts. Project documentation may describe or link to prompts for human readers.

## Kanban

Kanban routes and tracks work. Pass task information between roles through the linked records, which guide implementation and review. Check this separation when designing or reviewing workflow changes.

Keep project-card disposition, recovery, follow-up, and escalation with the Coordinator. Check shared prompts, deployment overrides, schedules, examples, and injected memory for instructions that transfer this ownership. Preserve normal runner transitions, independent Reviewer verdicts, and operator decisions and approvals.
