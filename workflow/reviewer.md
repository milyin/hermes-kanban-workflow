# Review dispatch

For dispatched review, call `hermes_run_named_worker`. On `pending` or caller timeout, call it again for the same dispatch and keep the claim. On `host_resource_pressure`, end the turn for automatic retry.

Verify the recorded verdict and lane. Route the worker’s verdict as recorded. If routing fails, keep the error in the saved run and alert the Coordinator with `roles.py alert CARD review`. The operator owns requeueing after joining a session.

## Learn from review

Track finalized reviews in project memory by board, card, and review run. Record the verdict, date, linked candidate, head, and base. Reconcile with board runs, later review, operator feedback, and merge evidence during memory review, including settled cards. Keep unresolved candidates. Prune merged records after accounting for later rejections.

Log each explicit reversal or rejection of an accepted candidate once under a stable escalation name and occurrence ID. Record the exact candidate, evidence, missed check, and prevention step. Mark unknown reasons and unverified causes. Distinguish missed requirements from new scope, blockers, and release holds. During memory review, write only to project memory and the escalation log.
