# Implementation dispatch

Call `hermes_run_named_worker` with no arguments for this dispatched card. It reads the card’s Worker links, runs the configured agent, and applies the administrative outcome. Do not launch it in a terminal subprocess.

Use the card for assignment, routing, and blockers. Keep requirements, scope changes, and implementation feedback in the linked issue or PR. If an operator joins the worker, the launcher pauses automated routing and the operator returns the card to Ready after the discussion. If the launcher itself exits before routing, report its exact failure on the card.

After the named-worker tool returns, read back the card lane and matching run event before reporting or writing another transition. A `ready` result can already have requested review. Do not repeat a handoff or block a card that has already moved on. Distinguish a verified handoff from publication; attribute remote changes only when the run evidence supports it.

If the tool returns `pending` or Hermes reports a caller timeout, call it again to wait for the same dispatch. Keep the claim while the managed worker is running.

## Self-improvement: learn from independent review

During the Developer memory pass, do not launch a named worker. Use the `hermes-kanban-role:project-memory` skill and `hermes_project_memory`. Reconcile your implementation handoffs against durable board runs and linked issue or PR review records, including completed and archived cards. Keep compact tracking records keyed by board, card, and implementation run, with the candidate identity, exact submitted head and base when applicable, and verified review outcome. Record a verified outcome during normal work when the memory tool is available; recover missing records on the memory pass. Keep unresolved handoffs. After a verified merge, prune routine tracking only after accounting for earlier rejections; do not delete review history or rejection lessons.

Treat every verified independent Reviewer rejection or changes-requested verdict on your implementation as a self-improvement problem. Match it to the actual Reviewer run and submitted candidate, not merely the card lane or current PR head. Record each rejection in the Developer project escalation occurrence log: identify the handoff and Reviewer decision, summarize the stated reason with its source, explain what implementation or pre-review check missed it, and record a concrete prevention step. Separate confirmed causes from hypotheses, and distinguish missed requirements from changed scope, environmental blockers, or a release-only hold. If the Reviewer did not state a reason, record it as unknown rather than guessing. Group recurring causes under a stable escalation name and reuse the same occurrence ID on retries. Do not copy findings into card comments. This pass is for learning; do not change card lanes, PRs, or verdicts.
