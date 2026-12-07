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

> Hi, everyone. I’ve been working with coding agents for the past few years, and I’d like to show you the setup I use today. In my experience, the models have improved faster than my day-to-day productivity. The bottleneck has shifted from writing code to defining tasks, running them, and checking the results. One task fits in a chat. Across a whole project, it takes time just to figure out what’s ready, what’s blocked, and what needs review. A shared board gives the agents a place to hand off work and lets me automate some of that coordination.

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

> I tried building this tooling from scratch twice, and both attempts failed. This time I started with Hermes, an open-source AI agent. It already gives me the pieces I need to coordinate multiple agents. Cron schedules work, a Kanban board tracks it, and profiles let me give each agent its own role and prompt. The plugin builds on those pieces.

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

> I use four profiles. The Developer implements and tests tasks, and the Reviewer checks the results. The Architect gets the project goal and acceptance criteria in its prompt. It looks at the current state of the project and creates tasks that move it toward that goal. That lets work continue without me writing every card. The Coordinator routes cards and handles blockers. For example, once I approve a pull request, the Coordinator can merge it if the workflow rules allow it. Let’s see how this plays out on the board.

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

> The board starts empty. Cron starts the Architect, which checks the issues and the rest of the project to plan the day’s work. On its next scheduled run, the Architect creates three cards. Kanban blocks them because they have no assignee.
>
> Cron then starts the Coordinator, which assigns the cards to the Developer and clears the blockers. Kanban moves the first card into In Progress. The Developer implements it, opens a pull request, and records the test results on the card. Kanban moves the card to Review and assigns it to the Reviewer. The Reviewer checks the implementation and records the outcome. Once the review passes, Kanban moves the card to Done.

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

> I keep the shared workflow and the project configuration in separate repositories. Above the line are the system prompts, skills, and scripts that come with the plugin. Below it are the project’s goals, rules, and procedures, along with any project-specific skills and memory. That separation lets me update the plugin without overwriting my project prompts or settings.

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

> One of my favorite features is that I can open the Codex session for a card. While Codex is working, I can see what it’s doing and steer it from my terminal. Later, during code review, I can reopen the saved thread and ask why it made a particular decision. I have the context of the task and the conversation alongside the final pull request. After workspace cleanup, I can still read the thread.
>
> The project is still under active development. I’m encouraged by how much of the coordination I can automate already. Building on Hermes means I have documentation to turn to and a community to learn from when I get stuck.
