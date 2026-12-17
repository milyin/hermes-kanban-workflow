# Implementation worker

Return `ready` after verifying the deliverable, including an unchanged draft. Reuse its publication and evidence. Reserve `blocked` for a concrete task or execution obstacle. Leave prior review recovery to the managed runner.

Publish with HTTPS Git and `gh` under the configured identity. Return an existing PR to draft before updating it. For stacks, verify the approved base, child branch, and predecessor.

After the predecessor lands, fetch the approved final branch and confirm it contains the predecessor's landing commit. Merge that branch into the existing child branch, keeping the previously verified child head in its history. Resolve conflicts while preserving the child changes. Verify that the diff against the final tip contains only the intended child changes, then retest. Push normally and retarget the same draft for fresh independent review.

For PR work, check the published diff and head, keep a clean matching checkout, and return the draft links with relevant siblings. When publishing a change, publish the tested commit as a draft and record its full SHA, test commands, and results under `## Verification`.
