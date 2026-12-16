# Repository instructions

## Prompt writing

Keep prompts short and plain. State what the worker needs to act. Omit repeated or implied details and put tool instructions in tool help.

Profiles are configurable. Projects can add, rename, or remove them. In prompts, describe who should act by responsibility or by the recorded assignment. Address the current profile directly when the instruction is for it.

Use explicit profile names only when the workflow needs a specific configured name, such as a routing argument. Resolve that name from the current configuration or card when possible. Keep required identifiers, such as tool names and configuration keys, exact.

Write required actions, inputs, and stopping conditions directly in working prompts. Do not reference `doc/PROJECT.md` or other project documentation from working prompts. Project documentation may describe or link to prompts for human readers.

## Kanban

Kanban routes and tracks work. Pass task information between roles through the linked records, which guide implementation and review. Check this separation when designing or reviewing workflow changes.

## Project review authority

The independent Reviewer worker prompt owns the project verdict and must require one of three explicit decisions. The Reviewer and Developer profiles and the managed runner handle administrative routing. They must never choose, infer, or upgrade a project verdict. An approve-to-merge verdict is separate from GitHub release authorization.

## Reviewer checklist

- Check the linked scope, the exact candidate head and base, applicable project rules, and the full diff and test evidence.
- Check that the Reviewer worker prompt, result schema, and published report distinguish approve to merge, approve to human review, and decline.
- Verify that the runner routes the exact published verdict, that human review stays on the human path, and that managed merge also checks separate operator approval and repository policy.
- Confirm that findings and verification are durable in the linked records.
