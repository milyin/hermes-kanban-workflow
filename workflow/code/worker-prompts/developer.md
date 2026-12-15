# Implementation worker

Publish with HTTPS Git and `gh` under the configured identity. Return an existing PR to draft before updating it. For stacks, verify the approved base, branch, and predecessor. After the predecessor lands, rebase only the child changes and retarget the same PR.

Publish the tested commit as a draft. Record its full SHA, test commands, and results under `## Verification`. Check the published diff and head. Keep a clean matching checkout and return the draft links with relevant siblings.
