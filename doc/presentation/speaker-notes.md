# Reuse first · Five-minute speaker notes

The elapsed cues include time to point to a diagram or reveal connections. Read the text under **Say**.

## 0:00–0:40 · One task fits in a chat. A project needs a board.

**Cue** · Point to each column, then the line at the bottom.

**Say**

When I have one well-defined task, one chat with Codex or Claude is often enough. I can describe the change, review the result and move on. A project has many tasks, branches and sometimes more than one repository. Soon I am opening multiple sessions just to work out what is waiting, what can run next and which result is ready for review. Each switch costs attention, and the next chat starts without the context I just assembled. Project management already has a way to make that work visible. Reuse a board, dependencies and handoffs, and use them to manage agents.

**Sources** · [Reviewed Reuse-first opening](https://github.com/milyin/kanban-presentation/blob/0c6174a21a0d8674f1d7e510db87655f2751e86c/drafts/round-1/narrative/reuse-first.html#beat-1) · [Fuller alternatives comparison](https://github.com/milyin/kanban-presentation/blob/0c6174a21a0d8674f1d7e510db87655f2751e86c/drafts/round-1/narrative/reuse-first.html#comparison) · [Multi-repository workflow](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/WORKFLOW.md#L29-L35)

## 0:40–1:15 · Hermes has services and profiles

**Cue** · Introduce the Hermes boundary and point to Services, then Profiles.

**Say**

Hermes already supplies the services this needs. The Kanban board carries the work, cron runs scheduled jobs, and messaging, the terminal UI and the web dashboard give people ways to interact with Hermes. On the other side are custom profiles. Think of these as distinct Hermes setups, with their own instructions, memory and skills. The two profiles here are placeholders. The next slide shows the roles this workflow assigns to them.

**Sources** · [Native profiles](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/website/docs/user-guide/profiles.md) · [Kanban](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/website/docs/user-guide/features/kanban.md) · [Cron](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/website/docs/user-guide/features/cron.md) · [Messaging](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/website/docs/user-guide/messaging/index.md) · [TUI](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/website/docs/user-guide/tui.md) · [Web dashboard](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/website/docs/user-guide/features/web-dashboard.md)

## 1:15–1:55 · The project gives profiles distinct roles

**Cue** · Stay in the same layout. Point to the expanded board, name all four roles and gesture outside Hermes.

**Say**

Keep the layout in mind. Inside Services, we zoom in on the board and cron. A card holds task context, dependencies, and who should take it. Hermes checks whether the work can run and records the claim. In the profile column, the Architect plans and scopes work, the Developer implements, the Reviewer checks independently, and the Coordinator routes work and handles blockers. Outside Hermes, GitHub holds the repositories, issues and pull requests. The project workflow checkout holds the instructions and memory. The Wiki box is an example of a place a project could report to.

**Sources** · [Workflow roles](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/WORKFLOW.md#L1-L18) · [Native readiness and claim](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/hermes_cli/kanban_db.py#L1995-L2162) · [Project deployment](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/PROJECT.md#L28-L46). Reviewed system map on architecture card `t_ce65d5e0`, run 12.

## 1:55–3:20 · How the board, cron and profiles connect

**Cue** · Reveal one connection at a time. Steps 1–6 are daily planning. In the tactical pass, 7 starts the Architect, 8–9 reveal reads, and 10–11 reveal updates. Steps 12–15 follow the card. Step 16 starts the Coordinator, 17 reveals the card read, and 18 reveals the card update.

**Say**

Daily, cron starts the Architect. It can read the cards, project and pull requests, then consult memory and save the current plan in Git. A Wiki report is an example of how a project might publish that summary.

Then the tactical pass turns the plan into work. Four hours is an example override. The pinned template runs it every six. First the Architect reads issues, pull requests and cards. Then it creates needed issues and cards and updates the backlog. Direct pull-request updates from this pass are illustrative.

The board takes over once the parents settle and the card is ready. Hermes claims it into In Progress and starts the Developer. The Developer sends the verified result to Review. Hermes runs the Reviewer, who checks the exact head and completes the card if it passes. Findings can send it back for rework.

Every ten minutes, the Coordinator reads cards and examines blocked runs, then updates cards to route work or record escalations. Release has its own authorization.

**Sources** · [Pinned cron defaults](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/code/cron.yaml#L10-L47) · [Project schedule overrides](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/PROJECT.md#L145-L155) · [Planning prompt](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/code/cron-prompts/plan.md) · [Tactical prompt](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/code/cron-prompts/cards.md) · [Coordinator prompt](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/code/cron-prompts/flow.md) · [Review and release](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/WORKFLOW.md#L46-L56). Architecture card `t_ce65d5e0` documents the later native gateway dispatch override. The map shows the happy path. Native eligibility and a claim sit between To Do and In Progress. The Wiki report, four-hour cadence and tactical PR updates are examples rather than deployment receipts.

## 3:20–4:05 · Shared roles, project-specific guidance

**Cue** · Follow the horizontal dividing line through the four profiles.

**Say**

Each profile combines two sources. Above the line, the shared workflow repository supplies the base prompts, scripts and managed skills. Below the line, the project workflow repository can supply a role prompt, project scripts where configured, and durable memory. A fresh role run reads its committed prompt, named facts and any open escalation summaries. Scheduled memory review can consolidate recurring findings and clear resolved escalations. This project also made a deliberate prompt change in Git when the operator switched presentation review to HTML only. Independent review then checked the exact HTML handoff. That is how changed project guidance carries forward without someone repeating it in each chat.

**Sources** · [Project prompts and memory](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/PROJECT.md#L28-L46) · [Shared packages and scripts](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/PROJECT.md#L100-L110) · [Role context hook](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/role_plugin.py#L138-L175) · [Reviewed HTML-only handoff](https://github.com/milyin/kanban-presentation/tree/2a78083467c8d3ebab5313ecfdd6994547f7c58f/drafts/round-1/synthesis). Operator scope and Coordinator routing on card `t_39e7ecf7` record Developer prompt override `eb58f0bb24323480e3428f198aef1d9ab249b8df` and Reviewer run 32's exact-head acceptance. Project scripts are optional, with execution governed by project configuration and role permissions.

## 4:05–5:00 · One card, one saved Codex thread

**Cue** · Trace the card through Developer and Codex. Then read the command and deliver the illustrative exchange.

**Say**

Zoom in on the Developer. It receives the assigned card and passes the relevant context to Codex. Codex edits and tests in the card's scratch area, opens or updates the pull request, and returns the links and verification. The Developer reads that output, updates the card and passes it back for independent review.

The operator can use session dot sh with the card ID to see the same Codex output and steer the live thread. After Done, they can reopen that saved conversation. If the workspace has been cleaned up, the conversation is read-only. Picture a Done card with a thread still writable. The operator asks, “WTF?” Codex says, “You are absolutely right!” That's the illustrative part. The durable part is the card, the checked head and the saved thread. A reviewed head still needs separate human approval and authorization for release.

**Sources** · [Developer workflow and handoff](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/developer.md) · [Session launcher](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/session.sh#L1-L12) · [Saved thread, operator access and release](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/WORKFLOW.md#L36-L56) · [Read-only reopen](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/workflow/codex_runner.py#L752-L774). The exchange is scripted. It does not show a live instruction to reopen a finished card.
