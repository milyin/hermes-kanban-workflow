# Repository instructions

## Prompt writing

Profiles are configurable. Projects can add, rename, or remove them. In prompts, describe who should act by responsibility or by the recorded assignment. Address the current profile directly when the instruction is for it.

Use explicit profile names only when the workflow needs a specific configured name, such as a routing argument. Resolve that name from the current configuration or card when possible. Keep required identifiers, such as tool names and configuration keys, exact.

Write required actions, inputs, and stopping conditions directly in working prompts. Do not reference `doc/PROJECT.md` or other project documentation from working prompts. Project documentation may describe or link to prompts for human readers.

## Kanban design guardrail

Kanban is the administrative routing record. Use short titles, typed Worker links, assignment, state, dependencies, routing codes, and structured evidence receipts. Put scope, implementation instructions, technical evidence, findings, rationale, and project decisions in the linked issue, PR, Wiki page, or other designated source. Publish and verify the evidence before routing. A board summary or recovery action cannot substitute for an independent review report.

When designing or reviewing a workflow change, trace every write and recovery path. Check that project overrides follow this rule, that review evidence binds to the candidate, and that failures leave details in protected logs or the linked source. Document and test enforcement boundaries.
