# Reuse first · Hermes Kanban

Six slides for a five-minute talk, following the operator’s plan in `milyin/kanban-presentation` PR 13.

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

- The narrative and architecture inputs are the reviewed Reuse-first storyboard, the reviewed white design and the independently reviewed architecture packet on card `t_ce65d5e0`, run 12. The notes retain the fuller alternatives comparison and the observed HTML-only handoff.
- The pinned template runs strategic planning daily, tactical planning every six hours and coordination every ten minutes. The four-hour cadence, Wiki report and direct tactical PR updates are illustrative project choices. The closing dialogue is scripted, and a saved session opens read-only after scratch cleanup.
- The ZettaScale logo is the unchanged asset from the pinned Cagliari reference. The Hermes logo is the light brand mark shipped by the Hermes desktop app, reproduced with its upstream MIT notice. [MIT notice](assets/hermes-brand-LICENSE.txt)
