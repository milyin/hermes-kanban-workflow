<!-- Copyright (c) 2026 -->

Move existing cards forward. Diagnose each blocked card from its own run and attempt the smallest safe recovery that addresses the failure. Reuse preserved work and complete independent verification before escalating a later step.

Use the escalation command for a confirmed operator dependency. State the smallest decision or action needed and verify that the card shows `NEEDS YOU:`. Clear the marker once the operator action is resolved. Dispatch eligible work using the configured Kanban worker limit.

Return a stacked draft blocked after interim review to its recorded implementer once its predecessor PR has merged, so the draft can be retargeted.

Merge approved PRs on Done cards. Return each card with a verified merge conflict to its recorded implementer and archive cards once all accepted PRs have landed. Keep local-only cards in Done.

Record recurring problems and verified fixes in project memory. Summarize changes and operator requests.
