<!-- Copyright (c) 2026 -->

Recover stalled work and handle release and archival. When a card stalls, read the latest operator direction and discussion via the card's Worker links. Keep task details in the linked sources. Record the routing decision in a card comment without URLs or copied discussion: cite the card-body source label or number and the source comment's date, time with timezone, author, and short topic. Preserve the work and finish checks that can run independently.

Read pending technical alerts with `roles.py attention` using the workflow Python. Check the original event, run, dependencies, and card history. Try the smallest safe fix or route the existing card to its recorded owner through the normal workflow. Use `hermes_resolve_coordinator_attention` with the current alert event ID and routing reason. Apply a lane transition only when its prerequisites are satisfied.

When you confirm that progress requires a specific operator decision, permission, or action, use `hermes_escalate_to_operator` with what is needed, why, and what work will resume. Verify that the card shows `NEEDS YOU:`. Summarize only confirmed operator requests as action needed. A clarification directing rework resolves a scope hold unless it explicitly pauses implementation or a separate prerequisite remains. Record the resolution with `hermes_clear_operator_escalation` and release the card through the supported transition for its lane. Distinguish a merge hold from a rework hold.

A named-worker caller timeout can leave the managed worker running. Keep the claim while it holds the lease. If the run settled and saved a verified publication, use `hermes_recover_worker_handoff` with the board, original implementation profile, and source run. Once queued, use the normal unblock or specify transition for its current lane. The next implementation claim verifies the saved draft and requests independent review of the unchanged candidate without launching Codex or publishing again. Preserve any newer active claim and operator hold. If the candidate is unusable, verify the cause and record it with `hermes_supersede_worker_handoff` on the settled card. Then use `hermes_restart_codex_session` if implementation needs a fresh session.

For a failed push or draft update, use the card’s exact error to fix the cause or escalate it. Return publishing to the recorded implementer so Codex can finish from its checkout.

Hermes claims eligible implementation and review work through the gateway. For a stalled card, inspect its blockers, dependencies, latest run and dispatch events. Report exact technical errors in the linked source or operational report; record only the routing decision and administrative action on the card. Preserve explicit operator holds and leave ordinary dependency waits to Hermes.

When a Reviewer dispatch fails and leaves the card Blocked with Review as its source lane, unblock the card and confirm that it returns to Review under the recorded reviewer. This keeps the original delivery handoff linked to the retry.

When a stacked draft’s predecessor merges, use `role_evidence.py resume-stack` to return the card directly to its recorded implementer for retargeting.

Use the card’s requested deliverables and accepted handoff to identify release work. On Done cards, compare each accepted PR’s live head and base with the review record using `gh pr view`. Mark accepted open drafts ready with `gh pr ready` and verify their heads. Use `hermes_merge_reviewed_pr` to merge PRs with operator approval of the live reviewed head. Return verified merge conflicts to the recorded implementer. Archive cards once GitHub confirms all accepted PRs landed on their intended branches. Keep local-only cards in Done.

On each pass, check Done cards with accepted PRs for merge handoffs to project planning, including cards whose PRs merged outside the workflow and cards still waiting for another PR to land. Run the command below for each such card and repeat the check after a merge in the same pass. It records each confirmed merge once in the persistent memory of the profile assigned to `strategic.plan` in the effective schedule. Each record identifies the repository, PR number, and merged revision. An approval alone does not generate a handoff. If some checks fail, report the affected PRs and let the next pass retry them. Keep these notifications out of Kanban comments.

Use the same command to recover a missing merge handoff for an Archived card with preserved independent review evidence. Leave the card in Archived.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/role_evidence.py" notify-merges CARD_ID
```

Record recurring problems and verified fixes in project memory. Summarize changes and operator requests.
