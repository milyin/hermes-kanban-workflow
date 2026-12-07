"""Load the common slide source and resolve its click actions against SVG IDs."""

import re
from pathlib import Path
from xml.etree import ElementTree as ET

import yaml
from PIL import Image

ROOT = Path(__file__).resolve().parent
SVG = '{http://www.w3.org/2000/svg}'


def load_yaml(path):
    with path.open(encoding='utf-8') as source:
        return yaml.safe_load(source)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def milliseconds(value, owner):
    check(type(value) is int and value >= 0, f'{owner} must be a nonnegative integer')
    return value


def compile_animation(path, drawing):
    source = load_yaml(path)
    objects = {}
    for node in drawing.iter():
        identifier = node.get('id')
        if identifier:
            check(identifier not in objects, f'Repeated SVG ID: {identifier}')
            objects[identifier] = node
    overlay_layer = objects['workflow-overlays']
    overlay_ids = {node.get('id') for node in overlay_layer.iter() if node.tag == SVG + 'g'}

    def ids(values, owner, allowed=objects):
        check(isinstance(values, list), f'{owner} must be a list of IDs')
        check(all(isinstance(value, str) and value in allowed for value in values),
              f'{owner} contains an unknown SVG ID or action: {values!r}')
        check(len(set(values)) == len(values), f'{owner} contains repeated IDs')
        return values

    def lane_origin(lane):
        box = objects[lane].find(SVG + 'rect')
        check(box is not None, f'Lane {lane} needs a rectangle in the SVG')
        return float(box.attrib['x']), float(box.attrib['y'])

    check(set(source) == {'initial_hidden', 'actions', 'steps', 'stream_period_ms'}, f'Invalid animation fields in {path.name}')
    period = milliseconds(source['stream_period_ms'], 'stream_period_ms')
    check(period > 0, 'stream_period_ms must be positive')
    hidden = ids(source['initial_hidden'], 'initial_hidden')
    check(not overlay_ids.intersection(hidden), 'Overlay visibility belongs in overlay actions')
    actions = source['actions']
    allowed_fields = {'overlay', 'stream', 'show', 'hide', 'move', 'fade_ms', 'stagger_ms'}
    for name, effect in actions.items():
        check(set(effect) <= allowed_fields, f'Unknown field in action {name}')
        overlay = ids(effect.get('overlay', []), name + '.overlay', overlay_ids)
        for stream in ids(effect.get('stream', []), name + '.stream', overlay):
            check(any('data-stream' in leaf.get('class', '').split() for leaf in objects[stream].iter()),
                  f'No data-stream paths in {stream}')
        show = ids(effect.get('show', []), name + '.show', hidden)
        hide = ids(effect.get('hide', []), name + '.hide', hidden)
        check(not set(show).intersection(hide), f'{name} shows and hides the same SVG ID')
        milliseconds(effect.get('fade_ms', 0), name + '.fade_ms')
        milliseconds(effect.get('stagger_ms', 0), name + '.stagger_ms')
        if 'move' in effect:
            move = effect['move']
            check(set(move) == {'shape', 'from', 'to', 'duration_ms'}, f'Invalid move fields in {name}')
            ids([move['shape']], name + '.move.shape', hidden)
            ids([move['from'], move['to']], name + '.move lanes')
            milliseconds(move['duration_ms'], name + '.move.duration_ms')

    message = ''
    visible = dict.fromkeys(hidden, False)
    positions = {}
    lanes = {}
    steps = []
    step_ids = set()
    for step in source['steps']:
        identifier = step['id']
        check(set(step) <= {'id', 'message', 'title', 'actions'}, f'Unknown field in step {identifier}')
        check(isinstance(identifier, str) and re.fullmatch(r'[a-z0-9-]+', identifier) and identifier not in step_ids,
              f'Invalid or repeated step ID: {identifier}')
        step_ids.add(identifier)
        message = step.get('message', step.get('title', message))
        check(isinstance(message, str), f'{identifier}.message must be a string')
        names = ids(step['actions'], identifier + '.actions', actions)
        overlays = [actions[name] for name in names if 'overlay' in actions[name]]
        check(len(overlays) == 1, f'Step {identifier} needs exactly one overlay action')
        effects = []
        for name in names:
            action = actions[name]
            for field, visibility in [('hide', False), ('show', True)]:
                for index, target in enumerate(action.get(field, [])):
                    check(visible[target] != visibility, f'{identifier}: {target} already has the requested visibility')
                    visible[target] = visibility
                    effects.append(dict(kind='visibility', target=target, visible=visibility,
                                        delay_ms=index * action.get('stagger_ms', 0),
                                        duration_ms=action.get('fade_ms', 0)))
            if 'move' in action:
                move = action['move']
                target = move['shape']
                check(visible[target], f'{identifier}: cannot move hidden object {target}')
                check(lanes.get(target, move['from']) == move['from'], f'{identifier}: {target} is in a different lane')
                start = positions.get(target, [0, 0])
                origin = lane_origin(move['from'])
                dest = lane_origin(move['to'])
                end = [p + b - a for p, a, b in zip(start, origin, dest)]
                lanes[target] = move['to']
                positions[target] = end
                effects.append(dict(kind='move', target=target, start=start, end=end, duration_ms=move['duration_ms']))
        steps.append(dict(id=identifier, message=message, overlays=overlays[0]['overlay'],
                          streams=overlays[0].get('stream', []), visible=visible.copy(),
                          positions=positions.copy(), effects=effects))
    return dict(initial_hidden=hidden, stream_period_ms=period, steps=steps)


def load_presentation(no_background=False, *, no_template=False):
    template = {'background': None} if no_template else load_yaml(ROOT / 'template.yml')
    if no_background:
        template['background'] = None
    elif template['background'] is not None:
        check(re.fullmatch(r'#[0-9a-fA-F]{6}', template['background']), 'Template background must be a hex color')

    slides = load_yaml(ROOT / 'slides.yml')['slides']
    narrative = (ROOT / 'narrative.md').read_text(encoding='utf-8')
    panes = re.split(r'^## Pane \d+ .*$', narrative, flags=re.M)[1:]
    check(len(panes) == len(slides), 'The narrative and slide source have different slide counts')
    check(len({slide['id'] for slide in slides}) == len(slides), 'Slide IDs must be unique')
    for slide, pane in zip(slides, panes):
        timing = re.search(r'^\*\*Timing\*\* (.+)$', pane, flags=re.M)
        speech = re.search(r'^### Speaker notes\s*\n\s*> (.+)', pane, flags=re.M | re.S)
        check(timing and speech, f'Missing speaker notes or timing for {slide["id"]}')
        slide['notes'] = '**' + timing[1] + '**\n\n' + re.sub(r'^> ?', '', speech[1].strip(), flags=re.M)
        for column in slide.get('columns', []):
            with Image.open(ROOT / column['image']) as image:
                column['image_size'] = list(image.size)
            if 'crop' in column:
                top, bottom = column['crop']
                check(0 <= top < bottom <= column['image_size'][1], 'A slide crop extends outside its image')
        if 'diagram' in slide:
            drawing = ET.parse(ROOT / slide['diagram']).getroot()
            if 'animation' in slide:
                slide['animation'] = compile_animation(ROOT / slide['animation'], drawing)
    return dict(template=template, slides=slides)


if __name__ == '__main__':
    import json

    print(json.dumps(load_presentation()))
