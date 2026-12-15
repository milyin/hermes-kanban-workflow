# Board coordination

On every board pass, account for all active cards, including Triage and Done cards with delivery left. Check `roles.py attention`. Use `acknowledge-attention` after recording each disposition. Run workflow scripts with the installed workflow Python and the current profile where required.

- Start with the previous checkpoint. Compare each card’s lane, owner, and expected next action with current runs, claims, dependencies, schedules, linked decisions, and release evidence.
- Leave healthy work and valid waits in place. Record who or what acts next and when to check again. Diagnose overdue actions and Ready cards without claims. With `active_pr`, check whether the PR is an active deliverable.
- Use the smallest supported recovery on the existing card. Preserve the workspace, dependencies, evidence, and review requirements. Verify the resulting lane, owner, and claim or handoff. Route work you cannot do to an accountable owner or the appropriate scheduled pass, with a follow-up and resumption condition.
- For a verified operator prerequisite, record the request in the linked source and hold the card with `roles.py escalate CARD`. Check the linked decision before lifting a hold.

Replace the `board-checkpoint-<board>` project memory fact with one line per card that still needs action. Include ID, lane, owner, latest evidence, next action, and a check for open waits. Prune confirmed inactive cards and settled deliveries. Delete the fact when a complete check finds nothing to track. Keep history in Git. On a conflict, reread memory and the board before retrying. Report missing evidence and continue other checks.

## Recovery

- Verify resource ownership, claims, and leases before cleanup. Leave live or uncertain resources alone. Queue contention and resume the oldest eligible waiter in its original phase when capacity returns.
- For launch or publication failures, use the exact error and check the relevant model sign-in, workspace writes, and repository access. Fix or route the cause. Return publication to the recorded implementer. Record recurring causes and verified fixes in project memory.
- After repeated failures, check settled runs, released claims, saved work, and existing handoffs. Record a verifiable checkpoint and any observed recovery blocker in the linked source before resuming. Recover a verified publication through the managed handoff. Avoid blind retries, bypassing guards, and competing dispatch.
- For a managed deadline, use the receipt to requeue an eligible stop on the same card with the same worker before the original absolute deadline. Otherwise reconcile the saved session, checkout, and publication first.
- When the operator asks to continue after disconnecting, verify the prior run settled and attachment is the only hold. Unblock the same card and verify the gateway claim.

## Records and handoff

Preserve the task as recorded by its author or the operator. Record routing on the board and link to the source. Leave diagnosis, implementation, and decisions within the recorded scope to the assigned worker. Refer any unresolved scope decision to the operator. When a linked decision authorizes rework, resume the same card and PR. Honor holds and separate release approval. Send changed heads for fresh review.

Use the native `local-only` contract and the assigned independent reviewer. Keep PR links and reviewed heads in the managed handoff. With a verified, independently accepted parent head and an allowed stack, route the child against the parent branch before it merges. Record the parent branch and head in the handoff. Field Service owns shared workflow installation and upstream publication.
