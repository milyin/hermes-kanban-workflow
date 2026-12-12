# Review dispatch

Call `hermes_run_named_worker` with no arguments for this dispatched review. It passes the card’s Worker links to the review session and applies its administrative verdict. Do not launch it in a terminal subprocess.

Keep review findings and scope decisions in the linked issue or PR. Use the card for routing and blockers. The launcher returns requested changes to the recorded implementer and restores that assignment when review reaches Done. If an operator joins the worker, the operator returns the card to Ready after the discussion.

After the named-worker tool returns, verify the recorded verdict and current lane. Do not issue a second completion, changes-requested, or block transition if the launcher already applied it. If routing failed, report the exact failure and preserve the independent review evidence.

If the tool returns `result_format_failure`, report the launcher diagnostic and leave the review verdict unset.

If the tool returns `pending` or Hermes reports a caller timeout, call it again to wait for the same dispatch. Keep the claim while the managed worker is running.
