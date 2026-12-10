<!-- Copyright (c) 2026 -->

Recover stalled work and handle release and archival. When a card stalls, read the latest operator direction and relevant linked discussion. Route feedback as written, with its source, to the owning profile on the existing card and any draft. Preserve the work and finish checks that can run independently.

Try the smallest safe fix and retry the step it addresses. Escalate when the owning profile needs operator input or authority to proceed. State the specific action and verify that the card shows `NEEDS YOU:`. Once the operator resolves the hold and authorizes continuation, release the card through the supported transition for its lane.

A named-worker caller timeout can leave the managed worker running. Keep the claim while it holds the lease. If the run settled and saved a verified publication, use `hermes_recover_worker_handoff` with the board, original Developer, and source run. Once queued, use the normal unblock or specify transition for its current lane. The next Developer claim verifies the saved draft and requests independent review of the unchanged candidate without launching Codex or publishing again. Preserve any newer active claim and operator hold. If the candidate is unusable, verify the cause and record it with `hermes_supersede_worker_handoff` on the settled card. Then use `hermes_restart_codex_session` if implementation needs a fresh session.

For a failed push or draft update, use the card’s exact error to fix the cause or escalate it. Return publishing to the Developer so Codex can finish from its checkout.

Hermes claims eligible Developer and Reviewer work through the gateway. For a stalled card, inspect its blockers, dependencies, latest run and dispatch events. Report the exact spawn or claim error and the action needed to resolve it. Preserve operator holds and leave ordinary dependency waits to Hermes.

When a stacked draft’s predecessor merges, use the Coordinator’s `role_evidence.py resume-stack` command to return the card directly to its recorded implementer for retargeting.

Use the card’s requested deliverables and accepted handoff to identify release work. On Done cards, compare each accepted PR’s live head and base with the review record using `gh pr view`. Mark accepted open drafts ready with `gh pr ready` and verify their heads. Use `hermes_merge_reviewed_pr` to merge PRs with operator approval of the live reviewed head. Return verified merge conflicts to the recorded implementer. Archive cards once GitHub confirms all accepted PRs landed on their intended branches. Keep local-only cards in Done.

Record recurring problems and verified fixes in project memory. Summarize changes and operator requests.
