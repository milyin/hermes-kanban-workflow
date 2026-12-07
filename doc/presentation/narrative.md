# Hermes Kanban presentation narrative

Use this narrative and its linked assets to generate the revised presentation.

Place the [ZettaScale logo](assets/zetta-scale-logo.svg) in the upper-right corner of every pane.

A GitHub project box shows the GitHub icon beside the project name.

## Pane 1 · Herding ~~cats~~ agents

**Timing** 0:00–0:40

### Narrative logic

1. Start with one well-defined task. Give it to Codex or Claude, then review the result in the same chat.
2. Show what changes at project scale. Work spreads across tasks, chats, branches, and sometimes repositories. To decide what happens next, you have to piece together what’s ready, what’s blocked, and what needs review.
3. Introduce the idea behind Hermes Kanban. Reuse familiar project management practices. A shared board makes task status and dependencies visible and gives agents a place to hand work off.

### On-screen text

**Title** Herding ~~cats~~ agents

| One task | Whole project | The board |
| --- | --- | --- |
| Give an agent a clear task. Review the result in the same chat. | Across chats and branches, what’s ready to start? What’s blocked? What needs review? | Use a shared board to track dependencies and agent handoffs. |

### Layout and illustrations

Put the title above three open columns on one shared background. In each column, put the heading first, the text second, and the illustration below it. Align the tops of the three illustrations. Show all elements when the pane opens.

- **One task, left.** Put the upper panel of the [gymnastics meme](assets/mental-gymnastics.webp) below the text. It shows a gymnast moving through three poses on a mat. Use the full image width and crop from y=232 up to y=510, measured from the top of the original.
- **Whole project, center.** Put the lower panel of the same meme below the text. It shows several figures performing stunts at once. Use the full image width and crop from y=568 to the bottom. Keep both illustrations at their original proportions.
- **The board, right.** Put the [Charlie conspiracy-board image](assets/charlie-conspiracy-board.webp) below the text. Keep Charlie and the red strings visible.

### Speaker notes

> When I have one well-defined task, I can open a chat with Codex or Claude, describe the change, and review the result right there. Once I’m running a project across several branches or repositories, I start reopening chats just to work out what can start, what’s blocked, and what’s ready for review. A shared board gives me one place to see those dependencies and gives agents a place to hand work off. Let’s look at what Hermes already provides for that workflow.

## Pane 2 · Hermes Agent

**Timing** 0:40–1:15

### Narrative logic

Show where the shared board lives in Hermes, then introduce profiles as the configurable setups that agents use to take on distinct project roles.

### On-screen text and layout

```text
Hermes Agent

Hermes [logo]                             [official Hermes Agent website link]
├── Services (left)
│   ├── First column
│   │   ├── Messaging [WhatsApp, Telegram, Discord, email, Signal, Slack, Google Chat, Matrix, LINE icons]
│   │   ├── Terminal UI [Hermes screenshot]
│   │   └── Web dashboard [Hermes screenshot]
│   └── Second column
│       ├── Kanban [color-coded lanes with placeholder task cards]
│       └── Cron [schedule table with placeholder profiles and commands]
└── Profiles (right)
    ├── 👤 Profile A [Profile role prompt]
    ├── 👤 Profile B [Profile role prompt]
    ├── 👤 Profile C [Profile role prompt]
    └── 👤 Profile D [Profile role prompt]
```

Draw one large Hermes box with the [Hermes logo](assets/hermes-brand.png) beside its label and the [official Hermes Agent website](https://hermes-agent.nousresearch.com/) linked in its upper-right corner. Draw the Services and Profiles boxes inside it, side by side. Under Services, use the two columns shown, with the [terminal UI](quarto/screenshots/hermes-tui.png) and [web dashboard](quarto/screenshots/hermes-dashboard.png) screenshots below their labels. Share the drawings of the Kanban board, Cron table, and profile cards with panes 3 and 4. Use placeholder text on this pane, an unframed Unicode person emoji, and the same **Profile role prompt** label on each card. Color the Kanban lanes gray for To Do, blue for In Progress, amber for Review, and green for Done. Show the full diagram when the pane opens.

### Speaker notes

> Hermes gives people several ways to interact with the agent, through messaging, the terminal, or the web dashboard. Cron schedules work, and the Kanban board tracks it. Each profile can have its own role prompt. Next, we’ll give those profiles distinct roles in the project workflow.

## Pane 3 · Hermes Kanban Workflow plugin

**Timing** 1:15–1:55

### Narrative logic

Turn the generic Hermes view into a concrete project setup. The board holds tasks, Cron schedules profile runs, and the four named profiles each have a distinct job. The GitHub project box groups the assets those profiles work with. This diagram establishes the elements that pane 4 will connect.

### On-screen text and layout

```text
Hermes Kanban Workflow plugin

Hermes [Hermes logo]
├── Services (left)
│   ├── Kanban
│   │   To Do             In Progress        Review              Done
│   │   [Add CSV export]  [Fix login retry]  [Review API change]  [Set up CI]
│   │   [Update docs]
│   │
│   └── Cron
│       Time           | Profile     | Command
│       5 3 * * *      | Architect   | "plan project"
│       5 */6 * * *    | Architect   | "create cards"
│       */10 * * * *   | Coordinator | "check cards"
│
└── Profiles (right)
    ├── 👷 Architect
    │   "Set priorities and plan the work."
    ├── 🧑‍💻 Developer
    │   "Implement and test the assigned task."
    ├── 🧑‍⚖️ Reviewer
    │   "Check the work against the task requirements."
    └── 🧑‍💼 Coordinator
        "Control cards route and resolve blockers"

user/project [GitHub icon] (one box to the right of Hermes)
├── Sources [folder and file tree]
├── Issues [issue list]
├── PRs [branch and merge diagram]
└── Wiki [open pages]
```

Reuse pane 2’s diagram. Put the [GitHub repository URL](https://github.com/milyin/hermes-kanban-workflow/) in the top-right corner of the Hermes box and hide the column containing Messaging, Terminal UI, and Web dashboard. Place the shared Kanban board and Cron table in the Services box, and use the concrete task names, roles, unframed Unicode emojis, and prompts shown above. Place one wide GitHub project box for `user/project` outside Hermes. Align its top and bottom with the Hermes box, match the gap between Services and Profiles, and give each nested box its own illustration. Display the full diagram when the pane opens.

The task titles illustrate the board. The Cron table uses the [repository’s default schedules](../../workflow/code/cron.yaml#L10-L47) and short summaries of the scheduled actions.

### Speaker notes

> Here’s what that looks like for one project. The board holds the work, and Cron starts the Architect and Coordinator on their schedules. The Architect plans the work. The Developer implements and tests an assigned task, and the Reviewer checks the result independently. The Coordinator keeps the board moving and deals with blockers. On the right are the project’s sources, issues, pull requests, and Wiki. Now let’s follow how those pieces interact.

## Pane 4 · Hermes Kanban Workflow plugin

**Timing** 1:55–3:20

### Narrative logic

Follow three cards from planning and assignment, then follow one card through development, review, and completion. Show both what the profiles do and when Kanban itself updates the board.

### On-screen text and layout

**Title** Hermes Kanban Workflow plugin

Reuse pane 3’s diagram, including its repository link and the `user/project` GitHub project box. Show the empty Kanban lanes when the pane opens. Keep the title fixed at the top and show the current step’s narrative message below the panels as the cards appear, gain status and assignment marks, and move between lanes.

### Animation sequence

Each profile run takes two clicks and keeps the same message for both. An independent Kanban action takes one click. The board is highlighted during those actions and returns to its normal appearance on the final click.

1. **Activation.** Clear the entire previous overlay. Highlight the triggering Cron row or Kanban card and draw a static arrow from it to the profile.
2. **Data flow.** Keep the highlight and hide the static trigger arrow. Draw all the animation’s data-flow arrows at once. Show data streaming in the direction it travels.

| Message below the panels | Activation | Data flow or board change |
| --- | --- | --- |
| Architect plan daily work | Cron’s **plan project** row starts Architect. | The board starts empty. Project Sources, Issues, and PRs flow to Architect. Architect reads and updates project memory. A report flows from Architect to Wiki. |
| Architect plan nearest steps | Cron’s **create cards** row starts Architect. | Issues and PRs flow to Architect. Backlog updates flow to Kanban. **Add CSV export**, **Update docs**, and **Fix login retry** appear one by one in **To Do**, each unassigned. |
| Problem: kanban blocked the unassigned cards :-( | Kanban activates. | A 🚫 appears in the top-right corner of each card, one card at a time. |
| Coordinator resolves the block | Cron’s **check cards** row starts Coordinator. | Card status and blockers flow from Kanban to Coordinator. On each card in turn, the 🚫 fades out as `@developer` appears. |
| Kanban executes the card by Developer | Kanban activates. | **Add CSV export** moves from **To Do** to **In Progress**. |
| Developer implements the task | **Add CSV export** starts Developer. | Task details flow to Developer. Project Sources and Issues or PRs flow from GitHub to Developer. Code changes and a PR flow back to GitHub. Results and evidence flow back to the card. The card stays in **In Progress**. |
| Kanban moves the card to Review | Kanban activates. | **Add CSV export** moves from **In Progress** to **Review** and its assignee changes from `@developer` to `@reviewer`. |
| Reviewer checks the implementation | **Add CSV export** starts Reviewer. | Task details and evidence flow from the card to Reviewer. The PR and relevant Sources flow from GitHub to Reviewer. Findings and the review outcome flow back to the card. The card stays in **Review**. |
| Kanban moves the card to Done | Kanban activates. | **Add CSV export** moves from **Review** to **Done**. |
| Kanban moves the card to Done | Kanban deactivates. | The board highlight clears and the previous message stays visible. **Add CSV export** stays in **Done**, assigned to `@reviewer`. |

### Speaker notes

> Start with an empty board. Cron starts the Architect to plan the project, then starts a second pass that creates three unassigned cards. Kanban marks them blocked. On its own scheduled pass, the Coordinator assigns them to the Developer profile and clears the blocks. Kanban takes the first card into In Progress. The Developer works from the card and the project sources, then returns a PR and test evidence. Kanban moves that same card into Review and assigns it to the Reviewer. The Reviewer checks the work and records the outcome. Kanban then moves the card to Done. The board settles with the finished card visible.

## Pane 5 · Project-specific configuration

**Timing** 3:20–4:05

### Narrative logic

Show where each role’s guidance comes from. The shared workflow defines the system prompt and skills. The project workflow supplies project-specific guidance and memory that can carry forward to later runs.

### On-screen text and layout

**Title** Project-specific configuration

Place the four profile cards side by side inside the Hermes box. Keep the repository link in the top-right corner. Reuse the card styling, role names, and role icons from pane 3. Within each profile card, show these fields in this order:

| Upper part | Lower part |
| --- | --- |
| System prompt | Project prompt |
| System skills | Project Skills |
| | Memory |

Draw a dashed horizontal line from the left edge of the slide to the right edge, separating the two parts of all four profile cards. Outside Hermes, place two matching GitHub project boxes to the right of the cards, each with a GitHub icon beside its name.

| Position | GitHub repository | Text |
| --- | --- | --- |
| Above the line | `hermes-kanban-workflow` | Universal, project-agnostic skills and tools |
| Below the line | `user/project-workflow` | Project-specific goals, rules and procedures |

### Speaker notes

> Above the line is the shared workflow. It gives each role its system prompt and skills. Below the line is the project workflow. It can supply a project prompt, project skills, and memory for each role. For this presentation, when the operator switched the deliverable to HTML only, the team committed that requirement to the Developer’s project prompt. The next run could load it from Git, and the Reviewer could check the resulting HTML handoff.

## Pane 6 · One card, one saved Codex thread

**Timing** 4:05–5:00

### Narrative logic

Follow one card from assignment through review and archive. Use the same Codex thread to show two ways the human developer can participate. During work they can steer the task. Afterward they can investigate what Codex did.

### On-screen text and layout

**Title** One card, one saved Codex thread

On the right, stack five large Kanban stage panels vertically. Match the colors of the active lanes to the board on pane 3. Draw one continuous line following the illustrative card `t_a1b2c3d4` down through all five stages.

| Stage | What the card path passes through |
| --- | --- |
| To Do | The card with its ID visible. |
| In Progress | The **Developer** profile reads the task and starts Codex. Make this the largest panel so it can show that internal sequence. |
| Review | The **Reviewer** profile. |
| Done | The card completes the active workflow. |
| Archive | The last destination. Draw this panel with a transparent fill. |

Reuse the Developer and Reviewer profile styles and icons from pane 3. Beside the stages, draw one tall session box, with **Codex** and its logo in a separate heading above it. Point the arrow from the Developer profile to the top edge of the **Working** zone, where the session starts. Use a different fill for the **Idle** zone, ending at the bottom of **Done**.

To the right of the Codex box, show two expressions from the [face grid](assets/operator-face-grid.png) beside the terminals. Set both terminals in monospace at the same font size.

- **During Working**, use the thinking face from column 4, row 3. Connect the terminal to the Working zone to show that the operator can watch and steer Codex. The terminal reads

  ```text
  # ./session.sh t_a1b2c3d4
  Working...
  ```

- **During Done**, use the lamenting face from column 4, row 1. Connect the terminal to the Idle zone to show that the operator can reopen the same thread to investigate the result. The terminal reads

  ```text
  # ./session.sh t_a1b2c3d4
  > WTF?
  You are absolutely right!
  ```

### Speaker notes

> Follow this card into In Progress. The Developer reads the task and starts Codex with the card context. While Codex is working, I can open the same thread from my terminal and steer it. Then the card goes to independent review and reaches Done. I can reopen the saved conversation to investigate the result. After workspace cleanup, the saved conversation opens read-only. Picture me opening the thread while it is still writable. I ask, “WTF?” Codex says, “You are absolutely right!”
