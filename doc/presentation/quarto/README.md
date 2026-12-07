# Hermes Kanban in Quarto and Inkscape

Open [hermes-kanban.html](hermes-kanban.html) in a browser to present. The six slides and animations work offline. On slide 4, each profile run advances from activation to data flow. Separate steps highlight Kanban as it blocks or moves cards. Press `S` for speaker view.

Rebuild with [Quarto](https://quarto.org/docs/download/) from the repository root:

```sh
quarto render doc/presentation/quarto/presentation.qmd
```

[presentation.qmd](presentation.qmd) controls the slide order, titles, and animation order. The speaker notes and timings come from the approved [narrative](../narrative.md). Open the SVGs in [Inkscape](https://inkscape.org/) to edit text, geometry, and artwork.

- [workflow.svg](diagrams/workflow.svg) provides the board, Cron table, and profiles for slides 2–4. Slide 2 shows the **Interfaces** layer and placeholder labels. Slides 3 and 4 show the named roles and GitHub project. Open the **Interfaces** layer in Inkscape to edit the slide 2 illustrations, including the official [terminal UI screenshot](https://hermes-agent.nousresearch.com/docs/user-guide/tui/#live-session-switcher), [Sessions dashboard screenshot](https://hermes-agent.nousresearch.com/docs/user-guide/features/web-dashboard/), and messaging marks from [Simple Icons](https://github.com/simple-icons/simple-icons/tree/c2026b83a303ae69fbc3b685ef4edaa82968c53b/icons) and its [archived Slack mark](https://cdn.jsdelivr.net/npm/simple-icons@13.21.0/icons/slack.svg).
- In the same drawing, show **Animation overlays** in Inkscape’s Layers and Objects panel to edit slide 4. `highlight-*`, `trigger-*`, and `flow-*` identify the three groups for a profile run. `action-*` identifies an independent Kanban step. A group’s `data-board` attribute sets the board state for that step. Keep group IDs stable so Quarto can match them to the sequence in `presentation.qmd`.
- [guidance.svg](diagrams/guidance.svg) contains the split profile cards and GitHub project boxes.
- [session.svg](diagrams/session.svg) contains the card path, the Codex thread, and the doctor and detective terminals.

The diagrams use the [GitHub mark from Octicons](https://github.com/primer/octicons/blob/41c78057/icons/mark-github-24.svg) and the Codex light icon from the OpenAI macOS app. The original slide assets are in [assets](../assets/).
