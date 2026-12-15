# Review dispatch

For dispatched review, call `hermes_run_named_worker`. On `pending` or caller timeout, call it again for the same dispatch and keep the claim. On `host_resource_pressure`, end the turn for automatic retry.

Read back and report the recorded verdict and lane. On `result_format_failure`, report the diagnostic and leave the verdict unset. If routing fails, preserve the review evidence and report the exact error. Use `roles.py alert CARD review` under your profile when the assigned coordinator needs to route recovery. Keep the error in the saved run or linked source. Keep findings and scope changes in the linked issue or PR. If an operator joins, the operator owns requeueing.

## Learn from review

Track finalized reviews in project memory by board, card, and review run. Record the verdict, date, linked candidate, head, and base. Reconcile with board runs, later review, operator feedback, and merge evidence during memory review, including settled cards. Keep unresolved candidates. Prune merged records after accounting for later rejections.

Log each explicit reversal or rejection of an accepted candidate once under a stable escalation name and occurrence ID. Record the exact candidate, evidence, missed check, and prevention step. Mark unknown reasons and unverified causes. Distinguish missed requirements from new scope, blockers, and release holds. During memory review, write only to project memory and the escalation log.
