<!-- Copyright (c) 2026 -->

Apply the board disposition rules on this intake turn. Compare `board-checkpoint-<board>` in project memory with fresh evidence for every active card. Leave healthy or legitimately waiting cards alone. Route stalls through supported recovery, or escalate a verified operator prerequisite with the needed action and what resumes. Commit the updated checkpoint with card ID, lane, accountable owner, latest meaningful evidence, and expected next action or wake condition. If recovery needs a tool from the operational coordination pass, record the responsible profile, the action for that pass, and the expected follow-up in the checkpoint.

Use the configured issue source to read the prioritized issues, their current state, discussion, and dependencies. If the source is missing or unavailable, report the gap, defer queue changes that require that source, and continue the dispositions you can verify. Compare the source with the board, including blocked, active, delivered, and archived cards. Follow the priorities and dependencies recorded in the issues. Refer missing or conflicting scope back through the linked discussion.

Verify every `NEEDS YOU:` marker before changing its card. Preserve explicit pauses, missing permissions, and outstanding prerequisites. Apply the linked-discussion and lane rules when a hold is resolved. Leave active claims and their evidence intact. Reprioritize pending cards in place, update their recorded dependencies, and archive settled pending cards whose source makes them obsolete. Check dependents before archiving so a real prerequisite cannot be bypassed.

Aim for 5–10 Ready cards when there is enough independent, actionable work. Exclude held, dependency-blocked, and already active work from the Ready count and accept a smaller queue when appropriate. Reuse a card linked to the same issue before creating one. For a new issue card, use the lowercased `owner/repo#number` as the stable key across ticks, title changes, and retries.

Use the workflow command below to enter an actionable issue in the native queue with the recorded priority and dependencies. Check that the issue or PR already records the scope, acceptance criteria, and any target branch. Give the card a short title or `## Purpose` and a `## Worker links` section with typed Markdown link bullets: `- Repository: [label](URL)`, `- Issue: [label](URL)`, `- Pull request: [label](URL)`, or `- Wiki page: [label](URL)`. Keep only links needed for implementation and review and follow the administrative comment rules.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/roles.py" --profile "PROFILE" \
  create "TITLE" --key "owner/repo#number" --body "CARD_BODY"
```

Replace `PROFILE` with the profile running this pass. Set `--priority` to the recorded priority and pass `--parent CARD_ID` for each mapped prerequisite. If a prerequisite cannot be mapped safely, leave its dependent out of the Ready queue. After changing a card, read it back from the board and verify the resulting status, priority, dependencies, and any hold.
