---
name: hermes-kanban-reviewer
description: Handle stacked PR review and rework on existing drafts.
---

# Stacked PR review

Post findings and link the PR before `kanban_request_changes`. In later card comments cite the existing References entry, `owner/repo#NUMBER`, and exact head. Keep PR URLs out of comments.

For `stack_parent` without `stack_retargeted`, record findings and block an acceptable interim head with a reason starting with `Stack accepted for final-base retargeting`. Review again after the implementer retargets to the final base and retests.
