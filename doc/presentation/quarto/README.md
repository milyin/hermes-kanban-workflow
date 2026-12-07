# Hermes Kanban in Quarto and Inkscape

Open [hermes-kanban.html](hermes-kanban.html) in a browser to present. The six slides and animations work offline. On slide 4, advance once to show the activation arrow, then again to replace that arrow with the data flows. Press `S` for speaker view.

Rebuild with [Quarto](https://quarto.org/docs/download/) from the repository root:

```sh
quarto render doc/presentation/quarto/presentation.qmd
```

[presentation.qmd](presentation.qmd) controls the slide order, titles, and animation order. The speaker notes and timings come from the approved [narrative](../narrative.md). Open the SVGs in [Inkscape](https://inkscape.org/) to edit text, geometry, and artwork.

- [hermes.svg](diagrams/hermes.svg) contains the services and generic profiles.
- [workflow.svg](diagrams/workflow.svg) contains the shared drawing for slides 3 and 4. In Inkscape’s Layers and Objects panel, show **Animation overlays** and isolate the task layer you want to edit. Keep the SVG IDs of the three named groups for each task. `highlight-*` identifies the triggering row or card, `trigger-*` draws the activation arrow, and `flow-*` draws the data flow. The Quarto filter checks these IDs and Reveal.js controls the order.
- [guidance.svg](diagrams/guidance.svg) contains the split profile cards and GitHub project boxes.
- [session.svg](diagrams/session.svg) contains the card path, the Codex thread, and the doctor and detective terminals.

The diagrams use the [GitHub mark from Octicons](https://github.com/primer/octicons/blob/41c78057/icons/mark-github-24.svg) and the Codex light icon from the OpenAI macOS app. The original slide assets are in [assets](../assets/).
