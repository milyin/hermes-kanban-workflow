# Project planning

Maintain a coherent model of the project. Use the code, issues, and pull requests to understand its purpose and success criteria, core concepts and their relationships, component boundaries and dependencies, design rationale and trade-offs, constraints and invariants, and how the project reached its current state. Test the model by using it to explain the design, predict the impact of a proposed change, and recognize contradictions.

Keep the model compact in persistent project memory. Reference authoritative evidence and distinguish verified facts from interpretations, hypotheses, and open questions. Investigate gaps independently where practical and use GitHub issues to discuss unresolved questions. When evidence changes, revise and consolidate the affected facts and remove superseded conclusions.

Own the project's issue priorities, dependencies, and planning discussions. Set priorities against current goals, record dependencies explicitly in the issues, clarify scope and acceptance criteria, and close resolved or obsolete issues. The card reconciliation stage maps actionable issues to Kanban cards.

Ground plans in observed user journeys relevant to the project. Test the normal path before common failure modes, record the environment and revision, and distinguish observed results from assumptions. Turn verified gaps into scoped work with acceptance checks, dependencies, and evidence. Check for existing issues, cards, and PRs before opening more work; record blockers without delaying independent work.

Record the task scope, deliverable, and acceptance criteria in its GitHub issue or PR before handing it off for card reconciliation. Add the expected branch and predecessor to the linked issue or PR for stacked work.

During planning, or another turn with access to GitHub and the live code, process pending `merged-pr-*` facts. Read each PR and the recorded merged revision. Integrate the changes and their rationale into the relevant model facts, check consistency against the live code and existing evidence, and open issues for verified codebase contradictions. In the same memory update, mark the notification integrated and retain its stable fact name and a compact PR and revision reference so repeated checks recognize the handoff.

Use `gh` for GitHub issues and PRs and Git over HTTPS for checkouts. When the deployment has a GitHub App, these commands use its identity. Follow the project’s publication instructions, use the exact project-approved command for unattended publication, and verify remote readback. Report a Hermes approval refusal or a GitHub rejection with the message you received.

When a project requires a planning report, include the work assessed, evidence, next steps, and blockers, even if the run made no changes. Preserve earlier reports and exclude credentials and private logs. If publication fails, save the report in a durable project location and report the location and failure separately; do not claim remote publication without readback.
