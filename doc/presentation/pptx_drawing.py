"""Translate the slide artwork's SVG primitives into editable PowerPoint shapes."""

import math
import re
from io import BytesIO
from xml.etree import ElementTree as ET

import cairosvg
from PIL import Image
from pptx.dml.color import RGBColor
from pptx.enum.dml import MSO_LINE_DASH_STYLE
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Emu, Pt
from svgelements import Close, Line, Matrix, Move, Path as SvgPath, Point

from model import ROOT, SVG

EMU_PER_PIXEL = 9525
CANVAS_WIDTH = 1280
CANVAS_HEIGHT = 720
TYPEFACE = 'Arial'
XLINK = '{http://www.w3.org/1999/xlink}href'


def pixel(value):
    return Emu(round(value * EMU_PER_PIXEL))


def color(value):
    return RGBColor.from_string(value.removeprefix('#').upper())


def xml(parent, tag, **attrs):
    child = OxmlElement(tag)
    for key, value in attrs.items():
        child.set(key, str(value))
    parent.append(child)
    return child


def image_file(path):
    if path.suffix == '.svg':
        return BytesIO(cairosvg.svg2png(bytestring=path.read_bytes(), scale=2))
    with Image.open(path) as image:
        return png(image)


def png(image):
    buffer = BytesIO()
    image.save(buffer, 'PNG')
    buffer.seek(0)
    return buffer


def picture(shapes, image, x, y, width, height=None):
    return shapes.add_picture(image, pixel(x), pixel(y), pixel(width), None if height is None else pixel(height))


def text_box(shapes, x, y, width, height, size, text, *, ink='#172936', bold=False,
             font=TYPEFACE, align=PP_ALIGN.LEFT, wrap=False, hyperlink=None, underline=False, tracking=None):
    shape = shapes.add_textbox(pixel(x), pixel(y), pixel(width), pixel(height))
    frame = shape.text_frame
    frame.word_wrap = wrap
    frame.vertical_anchor = MSO_ANCHOR.TOP
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
    for index, line in enumerate(text.split('\n')):
        paragraph = frame.add_paragraph() if index else frame.paragraphs[0]
        paragraph.alignment = align
        paragraph.space_before = paragraph.space_after = Pt(0)
        paragraph.line_spacing = Pt(size * .75 * 1.08)
        for part_index, part in enumerate(line.split('~~')):
            if not part:
                continue
            run = paragraph.add_run()
            run.text = part
            if hyperlink:
                run.hyperlink.address = hyperlink
            run.font.name = font
            run.font.size = Pt(round(size * 1.5) / 2)
            run.font.bold = bold
            run.font.color.rgb = color(ink)
            run.font.underline = underline
            if tracking is not None:
                run._r.get_or_add_rPr().set('spc', str(tracking))
            if part_index % 2:
                run._r.get_or_add_rPr().set('strike', 'sngStrike')
    return shape


def paint(shape, fill, stroke, weight=1, dash=False, *, fill_opacity=1, stroke_opacity=1):
    if fill in ('none', None):
        shape.fill.background()
    else:
        shape.fill.solid()
        shape.fill.fore_color.rgb = color(fill)
        if fill_opacity < 1:
            xml(shape._element.spPr.find(qn('a:solidFill'))[0], 'a:alpha', val=round(fill_opacity * 100000))
    if stroke in ('none', None):
        shape.line.fill.background()
    else:
        shape.line.color.rgb = color(stroke)
        if stroke_opacity < 1:
            line_fill = shape._element.spPr.find(qn('a:ln')).find(qn('a:solidFill'))
            xml(line_fill[0], 'a:alpha', val=round(stroke_opacity * 100000))
        shape.line.width = Pt(weight * .75)
        if dash:
            shape.line.dash_style = MSO_LINE_DASH_STYLE.DASH
    style = shape._element.find(qn('p:style'))
    if style is not None:
        style.getparent().remove(style)
    return shape


def points_for(segment):
    if isinstance(segment, (Line, Close)):
        return [segment.end]
    samples = [segment.point(index / 4) for index in range(5)]
    length = sum(abs(end - start) for start, end in zip(samples, samples[1:]))
    count = max(4, min(32, math.ceil(length / 4)))
    return [segment.point(index / count) for index in range(1, count + 1)]


class Drawing:
    def __init__(self, path, layout, view_width=None):
        self.path = ROOT / path
        self.root = ET.parse(self.path).getroot()
        self.objects = {node.attrib['id']: node for node in self.root.iter() if 'id' in node.attrib}
        self.layout = layout
        self.shapes_by_id = {}
        self.streams_by_id = {}
        self.card_markers = {}
        self.animation_targets = set()
        width = view_width or float(self.root.attrib['viewBox'].split()[2])
        left, top, content_width = {
            'configuration': (0, 106, 1280),
            'closing': (307, 61, 951),
        }.get(layout, (22, 106, 1236))
        self.scale = content_width / width
        self.placement = Matrix(f'scale({self.scale}) translate({left / self.scale} {top / self.scale})')

    def draw(self, shapes, animation=None, *, step=None):
        self.animation_targets = set(animation['initial_hidden']) if animation else set()
        for node in self.root:
            if node.get('id') == 'workflow-overlays':
                continue
            self.render(node, shapes, self.placement)
        if animation:
            steps = animation['steps'] if step is None else [step]
            overlay_ids = dict.fromkeys(overlay for entry in steps for overlay in entry['overlays'])
            stream_ids = {stream for entry in steps for stream in entry['streams']}
            for id in overlay_ids:
                self.render(self.objects[id], shapes, self.placement)
                if id in stream_ids:
                    self.streams_by_id[id] = self.stream_particles(shapes, self.objects[id])
        if step is not None:
            self.apply_step(step)

    def apply_step(self, step):
        for target, visible in step['visible'].items():
            shape = self.shapes_by_id[target]
            if visible:
                # PowerPoint pairs objects with the same !! name for Morph.
                shape.name = '!!' + target
            else:
                element = shape._element
                element.getparent().remove(element)
        for card, (x, y) in step['positions'].items():
            for target in (card, *self.card_markers.get(card, {})):
                if step['visible'][target]:
                    shape = self.shapes_by_id[target]
                    shape.left += pixel(x * self.scale)
                    shape.top += pixel(y * self.scale)

    def render(self, node, shapes, matrix, hyperlink=None):
        tag = node.tag.removeprefix(SVG)
        identifier = node.get('id')
        classes = node.get('class', '').split()
        if tag in {'defs', 'title', 'style'} or 'data-stream' in classes:
            return
        if self.layout == 'overview' and 'project-only' in classes:
            return
        show_overview = self.layout == 'overview' and 'overview-only' in classes
        show_animation = self.layout == 'animation' and identifier == 'animated-kanban-cards'
        if node.get('display') == 'none' and not (show_overview or show_animation):
            return
        if self.layout == 'animation' and 'static-kanban-card' in classes:
            return

        transform = Matrix(node.get('transform', ''))
        if self.layout == 'overview':
            if 'workflow-operations-placement' in classes:
                transform *= Matrix('translate(330 0)')
            if 'workflow-profiles-placement' in classes:
                transform *= Matrix('translate(300 0)')
        transform *= matrix
        if node.get('clip-path'):
            shape = self.clipped_picture(shapes, node, transform)
        elif tag in {'g', 'a'}:
            url = node.get('href') if tag == 'a' else hyperlink
            # Only movable cards and individually shown overlays require native groups.
            animation_group = self.layout == 'animation' and identifier and identifier.startswith(
                ('animated-card-', 'highlight-', 'trigger-', 'flow-'))
            shape = shapes.add_group_shape() if animation_group else None
            # Revealing a PowerPoint group reveals its children, including children with
            # later entrance effects. Keep card badges beside the group and move them with it.
            card_group = animation_group and identifier.startswith('animated-card-')
            markers = {}
            for child in node:
                child_id = child.get('id')
                is_marker = card_group and child_id in self.animation_targets
                child_shapes = shape.shapes if shape is not None and not is_marker else shapes
                self.render(child, child_shapes, transform, url)
                if is_marker:
                    markers[child_id] = self.shapes_by_id[child_id]
            if markers:
                self.card_markers[identifier] = markers
        elif tag in {'rect', 'circle'}:
            shape = self.rect_or_circle(shapes, node, transform)
        elif tag == 'text':
            shape = self.text(shapes, node, transform, hyperlink)
        elif tag == 'path':
            shape = self.path_shape(shapes, node, transform)
        elif tag == 'image':
            shape = self.image(shapes, node, transform)
        else:
            raise ValueError(f'Unsupported slide element {tag} in {self.path.name}')
        if shape is not None and identifier:
            shape.name = identifier
            self.shapes_by_id[identifier] = shape

    def rect_or_circle(self, shapes, node, matrix):
        if node.tag == SVG + 'circle':
            radius = float(node.attrib['r'])
            x, y = float(node.attrib['cx']) - radius, float(node.attrib['cy']) - radius
            width = height = 2 * radius
            kind = MSO_SHAPE.OVAL
        else:
            x, y = float(node.get('x', 0)), float(node.get('y', 0))
            width, height = float(node.attrib['width']), float(node.attrib['height'])
            radius = float(node.get('rx', 0))
            kind = MSO_SHAPE.ROUNDED_RECTANGLE if radius else MSO_SHAPE.RECTANGLE
            if self.layout == 'overview':
                width = {'workflow-hermes-frame': 1233, 'workflow-services-frame': 905}.get(node.get('class'), width)
        left, top = matrix.point_in_matrix_space(Point(x, y))
        shape = shapes.add_shape(kind, pixel(left), pixel(top), pixel(width * matrix.a), pixel(height * matrix.d))
        if kind == MSO_SHAPE.ROUNDED_RECTANGLE:
            shape.adjustments[0] = radius / min(width, height)
        return paint(shape, node.get('fill', '#000000'), node.get('stroke'),
                     float(node.get('stroke-width', 1)) * self.scale, bool(node.get('stroke-dasharray')),
                     fill_opacity=float(node.get('fill-opacity', 1)), stroke_opacity=float(node.get('stroke-opacity', 1)))

    def text(self, shapes, node, matrix, hyperlink):
        raw_x = float(node.get('x', 0))
        raw_y = float(node.get('y', 0))
        size = float(node.get('font-size', 16)) * matrix.d
        text = node.text or ''
        spans = node.findall(SVG + 'tspan')
        if spans:
            text = '\n'.join(''.join(span.itertext()).strip() for span in spans)
        align = {'end': PP_ALIGN.RIGHT, 'middle': PP_ALIGN.CENTER}.get(node.get('text-anchor'), PP_ALIGN.LEFT)
        x, y = matrix.point_in_matrix_space(Point(raw_x, raw_y))
        width = min(CANVAS_WIDTH, max(35, max(map(len, text.split('\n'))) * size * .72))
        if align == PP_ALIGN.RIGHT:
            x -= width
        elif align == PP_ALIGN.CENTER:
            x -= width / 2
        font = 'Courier New' if 'mono' in node.get('class', '').split() else TYPEFACE
        if 'Emoji' in node.get('style', ''):
            code = '-'.join(f'{ord(character):x}' for character in text)
            asset = ROOT / 'assets' / 'emoji' / (code + '.svg')
            if asset.is_file():
                icon_x = x + (width - size) / 2 if align == PP_ALIGN.CENTER else x
                shape = picture(shapes, image_file(asset), icon_x, y - size * .85, size, size)
                shape.name = text
                return shape
            font = 'Segoe UI Emoji'
        shape = text_box(shapes, x, y - size * .95, width, size * 1.32 * max(1, len(spans)), size, text,
                         ink=node.get('fill', '#172936'), bold=float(node.get('font-weight', 400)) >= 600,
                         font=font, align=align, hyperlink=hyperlink, underline=node.get('text-decoration') == 'underline')
        return shape

    def path_shape(self, shapes, node, matrix):
        path = SvgPath(node.attrib['d'])
        freeform = None
        last_pair = None
        for segment in path:
            if isinstance(segment, Move):
                point = matrix.point_in_matrix_space(segment.end)
                if freeform is None:
                    freeform = shapes.build_freeform(pixel(point.x), pixel(point.y))
                else:
                    freeform.move_to(pixel(point.x), pixel(point.y))
            elif freeform is not None:
                points = [matrix.point_in_matrix_space(point) for point in points_for(segment)]
                freeform.add_line_segments([(pixel(p.x), pixel(p.y)) for p in points], close=isinstance(segment, Close))
                if points:
                    previous = matrix.point_in_matrix_space(segment.start) if len(points) == 1 else points[-2]
                    last_pair = previous, points[-1]
        shape = freeform.convert_to_shape()
        weight = float(node.get('stroke-width', 1)) * self.scale
        opacity = float(node.get('opacity', 1))
        paint(shape, node.get('fill', 'none'), node.get('stroke'), weight, bool(node.get('stroke-dasharray')),
              fill_opacity=opacity, stroke_opacity=opacity)
        if node.get('marker-end') and last_pair:
            start, end = last_pair
            dx, dy = end.x - start.x, end.y - start.y
            length = math.hypot(dx, dy)
            if length:
                ux, uy = dx / length, dy / length
                length = 9 * self.scale
                half_width = 4.8 * self.scale
                x = end.x + ux * self.scale
                y = end.y + uy * self.scale
                tail = [(x - ux * length - uy * half_width, y - uy * length + ux * half_width),
                        (x - ux * length + uy * half_width, y - uy * length - ux * half_width)]
                arrow = shapes.build_freeform(pixel(x), pixel(y))
                arrow.add_line_segments([(pixel(px), pixel(py)) for px, py in tail])
                paint(arrow.convert_to_shape(), node.get('stroke'), None)
        return shape

    def image(self, shapes, node, matrix):
        x, y = matrix.point_in_matrix_space(Point(float(node.get('x', 0)), float(node.get('y', 0))))
        path = self.path.parent / (node.get('href') or node.attrib[XLINK])
        return picture(shapes, image_file(path), x, y,
                       float(node.attrib['width']) * matrix.a, float(node.attrib['height']) * matrix.d)

    def clipped_picture(self, shapes, node, matrix):
        clip = self.objects[re.fullmatch(r'url\(#([^)]+)\)', node.attrib['clip-path'])[1]].find(SVG + 'rect')
        use = node.find(SVG + 'use')
        source = self.objects[use.attrib['href'][1:]]
        local = Matrix(use.attrib['transform'])
        width, height = float(clip.attrib['width']), float(clip.attrib['height'])
        start = (~local).point_in_matrix_space(Point(0, 0))
        end = (~local).point_in_matrix_space(Point(width, height))
        path = self.path.parent / (source.get('href') or source.attrib[XLINK])
        with Image.open(path) as image:
            cropped = png(image.crop(tuple(round(v) for v in (*start, *end))))
        return picture(shapes, cropped, matrix.e, matrix.f, matrix.a * width, matrix.d * height)

    def stream_particles(self, shapes, overlay):
        pulses = []
        for node in overlay.iter(SVG + 'path'):
            if 'data-stream' not in node.get('class', '').split():
                continue
            for segment in SvgPath(node.get('d')):
                if isinstance(segment, Move):
                    continue
                start = self.placement.point_in_matrix_space(segment.start)
                end = self.placement.point_in_matrix_space(segment.end)
                length = abs(end - start)
                if not length:
                    continue
                ux, uy = (end.x - start.x) / length, (end.y - start.y) / length
                spacing = 19 * self.scale
                distance = min(spacing, length * .75)
                radius = 1.4 * self.scale
                group = shapes.add_group_shape()
                group.name = f'{overlay.attrib["id"]} · stream {len(pulses) + 1}'
                count = max(1, math.floor((length - distance) / spacing) + 1)
                for index in range(count):
                    offset = index * spacing
                    dot = group.shapes.add_shape(MSO_SHAPE.OVAL, pixel(start.x + ux * offset - radius),
                                                 pixel(start.y + uy * offset - radius), pixel(2 * radius), pixel(2 * radius))
                    paint(dot, node.attrib['stroke'], None)
                pulses.append((group, (ux * distance, uy * distance)))
        return pulses
