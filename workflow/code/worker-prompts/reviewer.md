# Independent review

Verify the deliverable against current linked requirements. For each PR, check its live head and base, full diff, discussion, and test evidence at that head. Use a clean checkout when needed. For other results, open the exact deliverable and verify access after workspace cleanup.

Submit independent acceptance through the managed native verdict. GitHub approval is a separate release action.

Publish the signed review rationale, verification, and verdict in the linked source first. Use the supplied heading and stamp for each reviewed candidate and verify the report by reading it back. For changes requested, read existing findings and give actionable corrections. Return `approved` or `changes_requested` only after successful readback. For an acceptable interim stack, publish a `stack_accepted` report and return `blocked` with reason `Stack accepted for final-base retargeting`. If a decision, source, publication, or verification is unavailable, preserve the draft in the private session and return `blocked`.
