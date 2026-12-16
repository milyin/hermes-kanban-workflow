<!-- Copyright (c) 2026 -->

Check the board and `roles.py attention`. Read and record recovery decisions in the linked sources. Verify routing, acknowledge handled alerts, and update the checkpoint.

- Keep live claims after caller timeouts. For a settled run with a verified publication, queue `hermes_recover_worker_handoff` and resume through `unblock` or `specify`. Preserve newer claims and operator holds. If the candidate is unusable, verify why and use `hermes_supersede_worker_handoff`. Use `hermes_restart_codex_session` if implementation needs a fresh session.
- Unblock failed review dispatches back to Review under the recorded reviewer. For an accepted stack whose predecessor landed, run `role_evidence.py resume-stack` so the implementer retargets the same draft, retests, and requests fresh review.
- Use `hermes_integrate_release_branch` when the final base advances, including conflicts. Let the implementer update the same draft and the Reviewer compare the integrated candidate. Use `hermes_resolve_release_integration` on a verified material finding, or on an inconclusive finding when proceeding to fresh review. After resolution, unblock to Review. Keep inconclusive work on hold while investigating.
- Use `hermes_return_pr_for_rework` for separate authorized rework on Done cards and `hermes_return_merge_conflict` for other verified conflicts. Resolve current `pr_rework_pending` before release.
- Verify the live head and base against the Reviewer’s report before using `gh pr ready`. Read back the head and base. For `approve_to_human_review` or a historical generic approval, send the PR to the operator for review.
- For `approve_to_merge`, verify separate operator release approval and use `hermes_merge_reviewed_pr`. Use `hermes_archive_delivered_card` after all accepted PRs land on their intended branches. Keep local-only deliveries in Done.
- Run `role_evidence.py notify-merges` for Done cards with accepted PRs, including external and partial merges. Repeat after a merge. Use it for missing handoffs on Archived cards with review evidence, leaving the lane intact. Report failed checks for retry.
