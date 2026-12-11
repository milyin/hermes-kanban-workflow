---
name: hermes-kanban-reviewer
description: Handle stacked PR review and rework on existing drafts.
---

# Stacked PR review

Post findings and PR links before returning the card with `kanban_request_changes`. After that transition, cite the existing References entry and identify the PR in new card comments as `owner/repo#NUMBER` plus its exact head. A new full PR URL can re-arm the `active_pr` duplicate-work guard and strand implementation rework on the same draft.

A component with `stack_parent` and no `stack_retargeted` still targets a predecessor branch. Record the interim findings and block an otherwise acceptable card with a reason starting with `Stack accepted for final-base retargeting`. After the predecessor lands, the implementer handles final-base verification and retargeting. Completion follows fresh review of the final-base verification.
