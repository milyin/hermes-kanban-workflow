# Reuse first · Hermes Kanban

Six slides for a five-minute talk, following the [operator’s plan on PR #13](https://github.com/milyin/kanban-presentation/pull/13#issuecomment-7464812933).

## Animated presentation

- [Browser deck](quarto/hermes-kanban.html)
- [PowerPoint deck](quarto/hermes-kanban.pptx)
- [Build instructions](../../README.md#build-the-presentation)
- [Editing guide](quarto/README.md)

## Original HTML version

- [Standalone HTML presentation](renders/reuse-first.html)
- [Timed speaker notes and evidence](speaker-notes.md)
- [Editable deck](deck.html), [theme](theme.css) and [navigation](deck.js)

Open the committed HTML directly. Use Previous and Next or the arrow keys. On slide 4, Next reveals one connection at a time and Previous hides it. Advancing after the final connection opens slide 5. The deck works offline. The handoff target is `reviewer`. Independent review, operator acceptance and release are separate.

Run `python3 render.py` from this directory to rebuild the HTML. The script uses the Python 3 standard library to embed the theme, navigation and both logos.

## Evidence and scope

- The narrative and architecture inputs are the [reviewed Reuse-first storyboard](https://github.com/milyin/kanban-presentation/blob/0c6174a21a0d8674f1d7e510db87655f2751e86c/drafts/round-1/narrative/reuse-first.html), the [reviewed white design](https://github.com/milyin/kanban-presentation/pull/5) and the independently reviewed architecture packet on card `t_ce65d5e0`, run 12. The notes retain the fuller alternatives comparison and the observed HTML-only handoff.
- The pinned template runs strategic planning daily, tactical planning every six hours and coordination every ten minutes. The four-hour cadence, Wiki report and direct tactical PR updates are illustrative project choices. The closing dialogue is scripted, and a saved session opens read-only after scratch cleanup. [Schedule defaults and overrides](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/PROJECT.md#L145-L155) · [Session behavior](https://github.com/milyin/hermes-kanban-workflow/blob/c24ae38a4608c45e558c3d7df4979420a3d39609/doc/WORKFLOW.md#L36-L44)
- The ZettaScale logo is the unchanged asset from the pinned Cagliari reference. The Hermes logo is the light brand mark shipped by the Hermes desktop app, reproduced with its upstream MIT notice. [ZettaScale source](https://github.com/ZettaScaleLabs/Cagliari2026/blob/cb01c52da44ebdc24c59d9b601ec07e01bd6776c/assets/svg-components/zetta-scale-logo.svg) · [Hermes mark source](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/apps/desktop/public/nous-girl.png) · [Hermes brand component](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/apps/desktop/src/components/brand-mark.tsx) · [MIT notice](assets/hermes-brand-LICENSE.txt)
