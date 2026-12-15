---
name: hermes-kanban-reviewer
description: Handle stacked PR review and rework on existing drafts.
---

# Stacked PR review

Publish and verify the signed review report in the linked PR using the heading and stamp supplied by the named worker. Use the managed result for the verdict and routing.

For `stack_parent` without `stack_retargeted`, use the `stack_accepted` stamp for an acceptable interim head and return `blocked` with reason `Stack accepted for final-base retargeting`. Review again after the implementer retargets the draft to the final base and retests.
