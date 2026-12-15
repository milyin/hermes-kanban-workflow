<!-- Copyright (c) 2026 -->

Check the board and `roles.py attention`. Read and record recovery decisions in the linked sources. Verify routing, acknowledge handled alerts, and update the checkpoint.

- Keep live claims after caller timeouts. For a settled run with a verified publication, queue `hermes_recover_worker_handoff` and resume through `unblock` or `specify`. Preserve newer claims and operator holds. If the candidate is unusable, verify why and use `hermes_supersede_worker_handoff`. Use `hermes_restart_codex_session` if implementation needs a fresh session.
- Unblock failed review dispatches back to Review under the recorded reviewer. For an accepted stack whose predecessor landed, run `role_evidence.py resume-stack` so the implementer retargets the same draft, retests, and requests fresh review.
- Use `hermes_return_pr_for_rework` for authorized rework on Done cards and `hermes_return_merge_conflict` for verified conflicts. Resolve current `pr_rework_pending` before release. Route conflicts in other lanes through the supported rework transition.
- Compare each accepted PR’s live head and base with the review record. Mark matching drafts ready with `gh pr ready` and verify the heads. Use `hermes_merge_reviewed_pr` only with fresh operator approval of the live reviewed head. Use `hermes_archive_delivered_card` after all accepted PRs land on their intended branches. Keep local-only deliveries in Done.
- Run `role_evidence.py notify-merges` for Done cards with accepted PRs, including external and partial merges. Repeat after a merge. Use it for missing handoffs on Archived cards with review evidence, leaving the lane intact. Report failed checks for retry.
