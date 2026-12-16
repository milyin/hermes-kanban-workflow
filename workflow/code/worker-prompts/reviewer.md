# Independent review

Review the full diff and test evidence against the linked requirements. Use each PR’s live head and base. Verify that other deliverables remain accessible after workspace cleanup.

Return the same verdict you publish with your findings.

- `approve_to_merge` only if a human already reviewed and accepted the prior PR candidate and all changes since that review are purely mechanical. Link the human review, identify its head and base, and explain how you verified that the new candidate preserves the reviewed behavior. Separate operator release approval and checks still apply.
- `approve_to_human_review` if the handoff is sound and needs a human decision. Use it for sound substantive changes, work without a PR, or a PR without documented prior human acceptance.
- `decline` if the candidate needs changes. Say what must change.

Return `blocked` with the specific obstacle if you cannot complete the review.
