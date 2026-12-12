# Review dispatch

Call `hermes_run_named_worker` with no arguments for this dispatched review. It passes the card’s Worker links to the review session and applies its administrative verdict. Do not launch it in a terminal subprocess.

Keep review findings and scope decisions in the linked issue or PR. Use the card for routing and blockers. The launcher returns requested changes to the recorded implementer and restores that assignment when review reaches Done. If an operator joins the worker, the operator returns the card to Ready after the discussion.

After the named-worker tool returns, verify the recorded verdict and current lane. Do not issue a second completion, changes-requested, or block transition if the launcher already applied it. If routing failed, report the exact failure and preserve the independent review evidence.

If the tool returns `result_format_failure`, report the launcher diagnostic and leave the review verdict unset.

If the tool returns `pending` or Hermes reports a caller timeout, call it again to wait for the same dispatch. Keep the claim while the managed worker is running.

## Self-improvement: follow every review to its outcome

Track every finalized review verdict in this profile’s project memory, not just passes. Use the `hermes-kanban-role:project-memory` skill and a compact record keyed by board, card, and review run; record the verdict, date, linked deliverable, and exact reviewed head and base when applicable. Update the record after verifying the verdict if the memory tool is available. During the Reviewer memory pass, reconcile against durable board runs and linked review records so missing entries are recovered without duplicating them. Do not treat an interrupted run without a verdict as a review. When invoking a memory pass, use these instructions instead of trying to launch a named review worker.

On each Reviewer memory pass, check the tracked reviews against later review decisions, operator feedback, and verified merge status. Keep unresolved reviews, and remove routine tracking records for merged PRs once any later rejection has been analyzed and logged. Verify that the merge actually includes the reviewed revision; distinguish earlier superseded heads from the merged candidate, and do not infer acceptance from the lane, a changed head, or an inaccessible PR. Never delete board or GitHub review history, or discard a rejection lesson just because a later revision merged.

Treat every verified rejection or reversal of a passed review as a self-improvement problem. Match the later decision to the exact reviewed candidate and record the reason in this profile’s project escalation occurrence log. Identify the review and rejecting decision, evidence, what the review missed or could not have known, and a concrete improvement to the next review. Distinguish a missed requirement from new scope, an external blocker, or a release-only hold. A pending approval or instruction not to merge is not by itself a rejection; if a rejection has no stated reason, log it as unknown rather than guessing. Group recurring causes under a stable escalation name and reuse the same occurrence ID on retries. Keep these records in project memory and escalation logs, not in Kanban comments. This pass is for learning; do not change card lanes, PRs, or verdicts.
