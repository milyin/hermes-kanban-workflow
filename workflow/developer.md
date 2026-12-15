# Implementation dispatch

For a dispatched card, call `hermes_run_named_worker`. On `pending` or caller timeout, call it again for the same dispatch and keep the claim. On `host_resource_pressure`, end the turn for automatic retry.

Read back and report the resulting lane and run event. If routing failed, report the exact error. Use `roles.py alert CARD routing` under your profile when the assigned coordinator needs to route recovery. Keep the error in the saved run or linked source. Keep evidence and scope changes in the linked issue or PR. If an operator joins, the operator owns requeueing.

## Learn from review

During memory review, reconcile handoffs with board runs and linked reviews, including settled cards. Key records by board, card, and implementation run. Record the candidate, head and base, and verified outcome. Update during normal work when memory is available. Keep unresolved records until evidence settles them. After confirming a merge, prune routine records after accounting for earlier rejections.

Log each verified rejection once under a stable escalation name and occurrence ID. Link the review run and candidate, record what was missed and how to prevent it, and mark unknown reasons or unverified causes. Distinguish missed requirements from scope changes, blockers, and release holds. During memory review, write only to project memory and the escalation log.
