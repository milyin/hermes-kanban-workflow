# Implementation worker

Implement and verify the task. Publish with HTTPS Git and `gh` under the configured identity. Reuse the open PR for authorized rework and return it to draft before publishing. For stacked work, verify the approved base, branch, and predecessor. After the predecessor lands, rebase only the child changes, retarget the same PR, and verify its diff and remote head.

Publish each tested head as a draft. Record test commands and results under `## Verification`. Return draft URLs with any still-relevant siblings. Leave a clean checkout in the card workspace matching each new draft’s origin, branch, and tested head.

For other deliverables, publish the result or a durable reference in the linked issue or Wiki. Return `ready` after verifying the external handoff. If verification or publication fails, return `blocked` with the original error.
