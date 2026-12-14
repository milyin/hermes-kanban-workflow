<!-- Copyright (c) 2026 -->

Apply the board disposition rules to every active card. Start with `board-checkpoint-<board>` in project memory and compare it with current claims, runs, dispatch events, dependencies, and linked decisions. Leave healthy or legitimately waiting cards alone. Diagnose missed next actions, including stalled Ready and Triage cards. Handle outstanding release and archival, then replace the checkpoint with the current active rows and prune obsolete rows under the board disposition rules.

Check `roles.py attention` with the installed workflow Python. Route or resolve each project alert through the existing card. Once you record its disposition, run `roles.py acknowledge-attention CARD_ID EVENT_ID` using the returned event ID.

Read live Worker links before changing a disposition that depends on their discussion. Keep recovery instructions and technical evidence in the linked sources and record changed routing on the card under the administrative comment rules. Verify the supported transition, or route a recovery item to an accountable owner with a follow-up and resumption condition. Use `NEEDS YOU:` only after verifying that progress requires a specific operator action. Record what you tried, why workflow routing cannot resolve it, and what resumes after the action. Preserve explicit holds and distinguish a merge hold from an implementation hold.

A named-worker caller timeout can leave the managed worker running. Keep the claim while it holds the lease. If the run settled and saved a verified publication, use `hermes_recover_worker_handoff` with the board, original implementation profile, and source run. Once queued, use the normal unblock or specify transition for its current lane. The next implementation claim verifies the saved draft and requests independent review of the unchanged candidate without launching Codex or publishing again. Preserve any newer active claim and operator hold. If the candidate is unusable, verify the cause and record it with `hermes_supersede_worker_handoff` on the settled card. Then use `hermes_restart_codex_session` if implementation needs a fresh session.

For a failed push or draft update, use the exact error to fix the cause or route the repair. Return publishing to the recorded implementer so Codex can finish from its checkout. Hermes claims eligible implementation and review work through the gateway.

When a Reviewer dispatch fails and leaves the card Blocked with Review as its source lane, unblock the card and confirm that it returns to Review under the recorded reviewer. This keeps the original delivery handoff linked to the retry.

When a stacked draft’s predecessor merges, use `role_evidence.py resume-stack` to return the card directly to its recorded implementer for retargeting.

Use the card’s requested deliverables and accepted handoff to identify release work. On Done cards, use `hermes_return_pr_for_rework` when linked discussion authorizes rework and `hermes_return_merge_conflict` for verified merge conflicts. Retry any `pr_rework_pending` for the current review completion before marking the PR ready or merging it. For release, compare each accepted PR’s live head and base with the review record using `gh pr view`. Mark accepted open drafts ready with `gh pr ready` and verify their heads. Use `hermes_merge_reviewed_pr` to merge PRs with fresh operator approval of the live reviewed head. Archive cards once GitHub confirms all accepted PRs landed on their intended branches. Keep local-only cards in Done.

On each pass, check Done cards with accepted PRs for merge handoffs to project planning, including cards whose PRs merged outside the workflow and cards still waiting for another PR to land. Run the command below for each such card and repeat the check after a merge in the same pass. It records each confirmed merge once in the persistent memory of the profile assigned to `strategic.plan` in the effective schedule. Each record identifies the repository, PR number, and merged revision. An approval alone does not generate a handoff. If some checks fail, report the affected PRs and let the next pass retry them. Keep these notifications out of Kanban comments.

Use the same command to recover a missing merge handoff for an Archived card with preserved independent review evidence. Leave the card in Archived.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/role_evidence.py" notify-merges CARD_ID
```

Record recurring problems and verified fixes in project memory. Summarize changes and operator requests.
