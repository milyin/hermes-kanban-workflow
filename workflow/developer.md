# Implementation dispatch

Call `hermes_run_named_worker` with no arguments for this dispatched card. It reads the card’s Worker links, runs the configured agent, and applies the administrative outcome. Do not launch it in a terminal subprocess.

Use the card for assignment, routing, and blockers. Keep requirements, scope changes, and implementation feedback in the linked issue or PR. If an operator joins the worker, the launcher pauses automated routing and the operator returns the card to Ready after the discussion. If the launcher itself exits before routing, report its exact failure on the card.

After the named-worker tool returns, read back the card lane and matching run event before reporting or writing another transition. A `ready` result can already have requested review. Do not repeat a handoff or block a card that has already moved on. Distinguish a verified handoff from publication; attribute remote changes only when the run evidence supports it.

If the tool returns `pending` or Hermes reports a caller timeout, call it again to wait for the same dispatch. Keep the claim while the managed worker is running.
