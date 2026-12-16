---
name: project-memory
description: Save durable facts and review project memory and escalations.
metadata:
  hermes:
    requires_tools: [hermes_project_memory]
---

<!-- Copyright (c) 2026 -->

# Project memory

Use `hermes_project_memory` for verified facts, decisions, and fixes with lasting value. Omit secrets and personal details. Group recurring problems under stable escalation names and reuse occurrence IDs on retries.

During review, consolidate duplicates, remove obsolete facts, and keep lessons that still apply. Escalate recurring problems or guidance gaps that need an operator decision or lasting fix. Record impact, new evidence, and the next action. Resolve an escalation after a verified fix or enough later evidence that it stopped recurring. Commit changes together.

For project cards, keep recovery and follow-up with the Coordinator. Use the same-card `COORDINATOR ATTENTION` path for technical routing alerts. The Coordinator verifies any operator prerequisite before setting `NEEDS YOU`.
