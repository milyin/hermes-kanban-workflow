"""Write native PresentationML click builds, fades and motion paths."""

from itertools import count

from pptx_drawing import CANVAS_HEIGHT, CANVAS_WIDTH, xml


class Timing:
    def __init__(self, slide):
        self.ids = count(1)
        timing = xml(slide._element, 'p:timing')
        root = self.node(xml(xml(timing, 'p:tnLst'), 'p:par'), dur='indefinite', restart='never', nodeType='tmRoot')
        sequence = xml(xml(root, 'p:childTnLst'), 'p:seq', concurrent=1, nextAc='seek')
        main = self.node(sequence, dur='indefinite', nodeType='mainSeq')
        self.clicks = xml(main, 'p:childTnLst')
        for name, event in [('prevCondLst', 'onPrev'), ('nextCondLst', 'onNext')]:
            trigger = xml(xml(sequence, 'p:' + name), 'p:cond', evt=event, delay=0)
            xml(xml(trigger, 'p:tgtEl'), 'p:sldTgt')

    def node(self, parent, **attrs):
        return xml(parent, 'p:cTn', id=next(self.ids), **attrs)

    def click(self):
        step = self.node(xml(self.clicks, 'p:par'), fill='hold')
        self.start(step, 'indefinite')
        gate = self.node(xml(xml(step, 'p:childTnLst'), 'p:par'), fill='hold')
        self.start(gate, 0)
        self.effects = xml(gate, 'p:childTnLst')

    @staticmethod
    def start(parent, delay):
        return xml(xml(parent, 'p:stCondLst'), 'p:cond', delay=delay)

    def effect(self, preset, category, delay=0, subtype=0):
        trigger = 'clickEffect' if len(self.effects) == 0 else 'withEffect'
        node = self.node(xml(self.effects, 'p:par'), presetID=preset, presetClass=category, presetSubtype=subtype,
                         fill='hold', grpId=0, nodeType=trigger)
        self.start(node, delay)
        return xml(node, 'p:childTnLst')

    def behavior(self, effect, shape, duration, *, fields=(), delay=None, repeat=False, additive=None):
        opts = {'additive': additive} if additive else {}
        behavior = xml(effect, 'p:cBhvr', **opts)
        options = dict(dur=max(1, duration), fill='hold')
        if repeat:
            options.update(repeatCount='indefinite', fill='remove')
        node = self.node(behavior, **options)
        if delay is not None:
            self.start(node, delay)
        if repeat:
            end = xml(xml(node, 'p:endCondLst'), 'p:cond', evt='onNext', delay=0)
            xml(xml(end, 'p:tgtEl'), 'p:sldTgt')
        xml(xml(behavior, 'p:tgtEl'), 'p:spTgt', spid=shape.shape_id)
        if fields:
            attributes = xml(behavior, 'p:attrNameLst')
            for field in fields:
                xml(attributes, 'p:attrName').text = field
        return behavior

    def visibility(self, shape, visible, duration=0, delay=0):
        category = 'entr' if visible else 'exit'
        # Fade is preset 10 in either direction. Appear and Disappear are preset 1.
        children = self.effect(10 if duration else 1, category, delay)
        if duration and not visible:
            fade = xml(children, 'p:animEffect', transition='out', filter='fade')
            self.behavior(fade, shape, duration)
        toggle = xml(children, 'p:set')
        self.behavior(toggle, shape, 1, fields=('style.visibility',), delay=duration if not visible else 0)
        xml(xml(toggle, 'p:to'), 'p:strVal', val='visible' if visible else 'hidden')
        if duration and visible:
            fade = xml(children, 'p:animEffect', transition='in', filter='fade')
            self.behavior(fade, shape, duration)

    def motion(self, shape, start, end, duration, *, repeat=False):
        # PresentationML paths are offsets from the original layout, in fractions of the slide.
        x0, y0 = start[0] / CANVAS_WIDTH, start[1] / CANVAS_HEIGHT
        x1, y1 = end[0] / CANVAS_WIDTH, end[1] / CANVAS_HEIGHT
        path = f'M {x0:.7f} {y0:.7f} L {x1:.7f} {y1:.7f} E'
        children = self.effect(0, 'path')
        motion = xml(children, 'p:animMotion', origin='layout', path=path, pathEditMode='relative')
        self.behavior(motion, shape, duration, fields=('ppt_x', 'ppt_y'), repeat=repeat, additive='base')


def add_animation(slide, drawing, animation, message_shapes):
    timeline = Timing(slide)
    current_message = ''
    overlays = []
    streams = []
    for step in animation['steps']:
        timeline.click()
        for previous in overlays:
            if previous not in step['overlays']:
                timeline.visibility(drawing.shapes_by_id[previous], False)
        for previous in streams:
            if previous not in step['streams']:
                for shape, _ in drawing.streams_by_id[previous]:
                    timeline.visibility(shape, False)
        if step['message'] != current_message:
            if current_message:
                timeline.visibility(message_shapes[current_message], False)
            current_message = step['message']
            if current_message:
                timeline.visibility(message_shapes[current_message], True)
        for overlay in step['overlays']:
            if overlay not in overlays:
                timeline.visibility(drawing.shapes_by_id[overlay], True)
        for stream in step['streams']:
            for shape, offset in drawing.streams_by_id[stream]:
                if stream not in streams:
                    timeline.visibility(shape, True)
                timeline.motion(shape, (0, 0), offset, animation['stream_period_ms'], repeat=True)
        for effect in step['effects']:
            if effect['kind'] == 'visibility':
                shape = drawing.shapes_by_id[effect['target']]
                timeline.visibility(shape, effect['visible'], effect['duration_ms'], effect['delay_ms'])
        for effect in step['effects']:
            if effect['kind'] == 'move':
                shape = drawing.shapes_by_id[effect['target']]
                start = [coordinate * drawing.scale for coordinate in effect['start']]
                end = [coordinate * drawing.scale for coordinate in effect['end']]
                timeline.motion(shape, start, end, effect['duration_ms'])
                for name, marker in drawing.card_markers.get(effect['target'], {}).items():
                    if step['visible'][name]:
                        timeline.motion(marker, start, end, effect['duration_ms'])
        overlays = step['overlays']
        streams = step['streams']
