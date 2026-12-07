"""Export the common presentation model as an editable animated PowerPoint."""

from PIL import Image
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.shapes.shapetree import SlideShapes

from model import ROOT
from pptx_drawing import CANVAS_HEIGHT, CANVAS_WIDTH, Drawing, color, image_file, picture, pixel, png, text_box
from pptx_timing import add_animation


def apply_template(master, template):
    if template.get('background'):
        fill = master.background.fill
        fill.solid()
        fill.fore_color.rgb = color(template['background'])
    else:
        background = master._element.cSld.find('{http://schemas.openxmlformats.org/presentationml/2006/main}bg')
        if background is not None:
            master._element.cSld.remove(background)

    logo = template.get('logo')
    if logo:
        shapes = SlideShapes(master._element.spTree, master)
        shape = picture(shapes, image_file(ROOT / logo['image']), CANVAS_WIDTH - logo['right'] - logo['width'],
                        logo['top'], logo['width'])
        shape.name = logo['alt']


def opening(shapes, columns):
    width = (1236 - 84) / 3
    for index, column in enumerate(columns):
        left = 22 + index * (width + 42)
        text_box(shapes, left, 130, width, 43, 32, column['title'], bold=True, tracking=-60)
        text_box(shapes, left, 182, width, 82, 22, column['text'], wrap=True)
        with Image.open(ROOT / column['image']) as image:
            if 'crop' in column:
                top, bottom = column['crop']
                image = image.crop((0, top, image.width, bottom))
            artwork = picture(shapes, png(image), left, 284, width)
            artwork.name = column['alt']


def export_powerpoint(model, output):
    deck = Presentation()
    deck.slide_width = pixel(CANVAS_WIDTH)
    deck.slide_height = pixel(CANVAS_HEIGHT)
    deck.core_properties.title = 'Hermes Kanban'
    apply_template(deck.slide_masters[0], model['template'])
    for spec in model['slides']:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.name = spec['id']
        layout = spec.get('layout', '')
        animation = spec.get('animation')
        titles = [spec['title'], *(step['title'] for step in animation['steps'])] if animation else [spec['title']]
        title_shapes = {}
        for title in dict.fromkeys(titles):
            if layout == 'closing':
                shape = text_box(slide.shapes, 30, 103, 250, 230, 48, title, bold=True, wrap=True, tracking=-145)
            else:
                shape = text_box(slide.shapes, 22, 23, 1080, 62, 48, title, bold=True, tracking=-155)
            shape.name = 'Title' if title == spec['title'] else title
            title_shapes[title] = shape
        if spec.get('columns'):
            opening(slide.shapes, spec['columns'])
        else:
            drawing = Drawing(spec['diagram'], 'animation' if animation else layout, spec.get('view_width'))
            drawing.draw(slide.shapes, animation)
            if animation:
                add_animation(slide, drawing, animation, title_shapes, spec['title'])
        notes = spec['notes'].replace('**', '')
        if spec.get('diagram'):
            notes += '\n\nEmoji artwork: Twemoji by Twitter, Inc. and contributors (CC BY 4.0). https://github.com/jdecked/twemoji'
        slide.notes_slide.notes_text_frame.text = notes

    # python-pptx creates the notes master relationship without listing it in
    # presentation.xml. Keynote requires the list to import a deck with notes.
    if deck._element.find(qn('p:notesMasterIdLst')) is None:
        relationship_id = deck.part.relate_to(deck.part.notes_master_part, RT.NOTES_MASTER)
        notes_masters = OxmlElement('p:notesMasterIdLst')
        notes_master = OxmlElement('p:notesMasterId')
        notes_master.set(qn('r:id'), relationship_id)
        notes_masters.append(notes_master)
        deck._element.insert_element_before(notes_masters, 'p:handoutMasterIdLst', 'p:sldIdLst', 'p:sldSz')
    deck.save(output)
