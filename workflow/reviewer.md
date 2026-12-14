# Review dispatch

Call `hermes_run_named_worker` with no arguments for this dispatched review. It passes the card’s Worker links to the review session and applies its administrative verdict. Do not launch it in a terminal subprocess.

Keep review findings and scope decisions in the linked issue or PR. Use the card for routing and blockers. The launcher returns requested changes to the recorded implementer and restores that assignment when review reaches Done. If an operator joins the worker, the operator returns the card to Ready after the discussion.

After the named-worker tool returns, verify the recorded verdict and current lane. Do not issue a second completion, changes-requested, or block transition if the launcher already applied it. If routing failed, report the exact failure and preserve the independent review evidence.

If project recovery needs the Coordinator to act, run `roles.py alert CARD_ID "ROUTING REQUEST"` with the installed workflow Python and your profile via `--profile` before the subcommand. Give a short administrative request and keep evidence in the linked source. The alert leaves the lane in place. The Coordinator handles operator escalation.

If the tool returns `result_format_failure`, report the launcher diagnostic and leave the review verdict unset.

If the tool returns `pending` or Hermes reports a caller timeout, call it again to wait for the same dispatch. Keep the claim while the managed worker is running.

If the tool returns `host_resource_pressure`, end the turn. The launcher released the claim for an automatic retry.

## Self-improvement: follow every review to its outcome

Track every finalized review verdict in your project memory. Use the `hermes-kanban-role:project-memory` skill and a compact record keyed by board, card, and review run. Record the verdict, date, linked deliverable, and exact reviewed head and base when applicable. Update the record after verifying the verdict if the memory tool is available. During a memory pass, do not launch a named worker. When Kanban and terminal are available, reconcile against durable board runs and linked review records, including completed and archived cards, and recover missing entries without duplicating them. Skip interrupted runs without a verdict. Keep the candidate unresolved if the evidence cannot identify it.

During reconciliation, check tracked reviews against later review decisions, operator feedback, and verified merge status. Keep unresolved reviews. Remove routine tracking for a merged candidate after verifying that its reviewed revision was included and accounting for later rejections. Preserve board and GitHub review history and rejection lessons when pruning tracking records.

For every verified rejection or reversal of a passed review, match the later decision to the exact reviewed candidate. Record the review, the later decision and its evidence, what the review missed or could not have known, and a concrete improvement in your project's escalation occurrence log. Record a missing reason as unknown. Distinguish a missed requirement from new scope, an external blocker, or a release hold. Require an explicit rejection or reversal before logging a rejection lesson. Group recurring causes under a stable escalation name and use the same occurrence ID for the same decision on retries. Limit writes during this pass to your project memory and escalation log.
