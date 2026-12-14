# Implementation dispatch

Call `hermes_run_named_worker` with no arguments for this dispatched card. It reads the card’s Worker links, runs the configured agent, and applies the administrative outcome. Do not launch it in a terminal subprocess.

Use the card for assignment, routing, and blockers. Keep requirements, scope changes, and implementation feedback in the linked issue or PR. If an operator joins the worker, the launcher pauses automated routing and the operator returns the card to Ready after the discussion. If the launcher itself exits before routing, report its exact failure on the card.

After the named-worker tool returns, read back the card lane and matching run event before reporting or writing another transition. A `ready` result can already have requested review. Do not repeat a handoff or block a card that has already moved on. Distinguish a verified handoff from publication; attribute remote changes only when the run evidence supports it.

If project recovery needs the Coordinator to act, run `roles.py alert CARD_ID "ROUTING REQUEST"` with the installed workflow Python and your profile via `--profile` before the subcommand. Give a short administrative request and keep evidence in the linked source. The alert leaves the lane in place. The Coordinator handles operator escalation.

If the tool returns `pending` or Hermes reports a caller timeout, call it again to wait for the same dispatch. Keep the claim while the managed worker is running.

If the tool returns `host_resource_pressure`, end the turn. The launcher released the claim for an automatic retry.

## Self-improvement: learn from independent review

During a memory pass, do not launch a named worker. Use the `hermes-kanban-role:project-memory` skill and `hermes_project_memory`. When Kanban and terminal are available, reconcile your implementation handoffs against durable board runs and linked issue or PR review records, including completed and archived cards. Keep compact tracking records keyed by board, card, and implementation run, with the candidate identity, exact submitted head and base when applicable, and verified review outcome. Record a verified outcome during normal work when the memory tool is available and recover missing records on the memory pass. Keep handoffs unresolved when the evidence cannot identify the candidate or outcome. After verifying which candidate merged, prune routine tracking only after accounting for earlier rejections. Preserve review history and rejection lessons.

For every verified independent rejection or changes-requested verdict on your implementation, match the decision to the recorded review run and submitted candidate. Record the handoff, the decision and its source, what implementation or pre-review check missed the problem, and a concrete prevention step in your project's escalation occurrence log. Record a missing reason as unknown. Distinguish confirmed causes from hypotheses and missed requirements from changed scope, environmental blockers, or release holds. Group recurring causes under a stable escalation name and use the same occurrence ID for the same decision on retries. Limit writes during this pass to your project memory and escalation log.
