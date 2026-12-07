# Hermes Kanban in Quarto, PowerPoint, and Inkscape

Open [hermes-kanban.html](hermes-kanban.html) in a browser or [hermes-kanban.pptx](hermes-kanban.pptx) in PowerPoint. Both versions have six slides. On slide 4, advance through 15 clicks to activate the profiles, follow their data flows, and watch Kanban route the cards. Press `S` in the browser for speaker view.

## Build

Follow the [repository build instructions](../../../README.md#build-the-presentation) from the root of the checkout. The `--no-background` option applies to both formats. PowerPoint displays its default canvas color in that mode.

## Edit

- [slides.yml](../slides.yml) defines slide order, titles, opening copy, and artwork references. [narrative.md](../narrative.md) supplies the speaker notes and timing.
- [template.yml](../template.yml) contains the deck background and logo. The PowerPoint deck puts them on the slide master.
- [workflow.yml](../workflow.yml) defines the reusable actions and the order in which the presenter clicks through them. Reference drawing objects by SVG ID. Use `overlay` to select the highlights and arrows for a step, `stream` for the moving data marks, `show` and `hide` for persistent objects, and `move` to move a card between lane IDs. Fades, delays, and the stream period use milliseconds. A step without a title inherits the previous title.
- Open the [diagrams](diagrams/) in Inkscape to edit layout, text, paths, and card artwork. Keep IDs referenced by the timeline stable. PowerPoint exports editable text, shapes, cards, and native animation effects. Use the Selection Pane to find the exported objects by name and the Animation Pane to adjust their timing. Raster artwork and the PowerPoint emoji illustrations remain picture objects. The PowerPoint emoji illustrations use [Twemoji](https://github.com/jdecked/twemoji) by Twitter, Inc. and contributors under [CC BY 4.0](../assets/emoji/LICENSE.txt).

Run the timeline and PowerPoint regression checks with `build/presentation-venv/bin/python -m unittest discover -s doc/presentation -p test_presentation.py` from the repository root.
