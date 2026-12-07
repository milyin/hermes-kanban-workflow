"""Export the common presentation model as an editable animated PowerPoint."""

from PIL import Image
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls, qn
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


def add_workflow_transition(slide, duration):
    # Older viewers use a fade when they do not recognize PowerPoint's Morph extension.
    transition = parse_xml(f'''
        <mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">
          <mc:Choice xmlns:p159="http://schemas.microsoft.com/office/powerpoint/2015/09/main" Requires="p159">
            <p:transition {nsdecls('p')} xmlns:p14="http://schemas.microsoft.com/office/powerpoint/2010/main"
                          p14:dur="{duration}">
              <p159:morph option="byObject"/>
            </p:transition>
          </mc:Choice>
          <mc:Fallback>
            <p:transition {nsdecls('p')} spd="fast">
              <p:fade/>
            </p:transition>
          </mc:Fallback>
        </mc:AlternateContent>''')
    slide._element.append(transition)


def add_slide(deck, spec, step=None):
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    step_id = step['id'] if step is not None else None
    slide.name = f"{spec['id']}-{step_id}" if step_id else spec['id']
    layout = spec.get('layout', '')
    animation = spec.get('animation')
    title = spec['title']
    if layout == 'closing':
        shape = text_box(slide.shapes, 30, 103, 250, 230, 48, title, bold=True, wrap=True, tracking=-145)
    else:
        shape = text_box(slide.shapes, 22, 23, 1080, 62, 48, title, bold=True, tracking=-155)
    shape.name = 'Title'
    if spec.get('columns'):
        opening(slide.shapes, spec['columns'])
    else:
        drawing = Drawing(spec['diagram'], 'animation' if animation else layout, spec.get('view_width'))
        drawing.draw(slide.shapes, animation, step=step)
        message_shapes = {}
        if animation:
            entries = [step] if step is not None else animation['steps']
            for message in dict.fromkeys(entry['message'] for entry in entries if entry['message']):
                shape = text_box(slide.shapes, 22, 650, 1236, 40, 28, message, bold=True)
                shape.name = 'Workflow message' if step is not None else message
                message_shapes[message] = shape
        if step is not None:
            duration = max((effect['duration_ms'] for effect in step['effects'] if effect['kind'] == 'move'), default=0)
            if duration:
                add_workflow_transition(slide, duration)
        elif animation:
            add_animation(slide, drawing, animation, message_shapes)
    notes = spec['notes'].replace('**', '')
    if spec.get('diagram'):
        notes += '\n\nEmoji artwork: Twemoji by Twitter, Inc. and contributors (CC BY 4.0). https://github.com/jdecked/twemoji'
    slide.notes_slide.notes_text_frame.text = notes


def export_powerpoint(model, output, *, web=False):
    deck = Presentation()
    deck.slide_width = pixel(CANVAS_WIDTH)
    deck.slide_height = pixel(CANVAS_HEIGHT)
    deck.core_properties.title = 'Hermes Kanban'
    apply_template(deck.slide_masters[0], {} if web else model['template'])
    for spec in model['slides']:
        animation = spec.get('animation')
        if web and animation:
            initial = dict(id=None, message='', overlays=[], streams=[],
                           visible=dict.fromkeys(animation['initial_hidden'], False), positions={}, effects=[])
            add_slide(deck, spec, initial)
            for step in animation['steps']:
                add_slide(deck, spec, step)
        else:
            add_slide(deck, spec)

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
