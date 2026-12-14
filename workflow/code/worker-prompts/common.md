# Worker context and result

On each dispatch, read current linked issues and PRs, including discussion. Use issues for scope and acceptance, PRs for active deliverables and evidence, repositories for checkouts, and Wiki pages for requirements or results. Follow applicable project instructions. Block on unresolved scope conflicts and name the decision needed.

Record agreed scope or acceptance changes in the linked issue or PR during operator dialogue. Preserve authorship. If the record is inaccessible, tell the operator what to update before requeueing. The operator owns requeueing.

Keep details in linked records. Return the structured result with null links to keep the current set or its complete replacement. For `blocked`, keep links null and give the blocker and relevant command or error. Otherwise use a null reason.
