"""Regression checks for the shared timeline and its editable PowerPoint effects."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import yaml
from pptx import Presentation

from model import ROOT, compile_animation, load_presentation, load_yaml
from powerpoint import export_powerpoint

NS = {'p': 'http://schemas.openxmlformats.org/presentationml/2006/main',
      'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'}


class PresentationTest(unittest.TestCase):
    def test_build_reports_missing_quarto_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output'
            result = subprocess.run(
                [sys.executable, str(ROOT / 'build.py'), '--output-dir', str(output)],
                env=dict(os.environ, PATH=directory), cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("Quarto executable 'quarto' was not found", result.stderr)
            self.assertIn('--format pptx', result.stderr)
            self.assertNotIn('Traceback', result.stderr)
            self.assertFalse(output.exists())

    def test_build_resolves_relative_quarto_path_from_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            quarto = work / 'quarto'
            quarto.write_text('#!/bin/sh\n'
                              'test "$3" = --output && test "$5" = --output-dir || exit 1\n'
                              'printf rendered > "$6/$4"\n')
            quarto.chmod(0o755)
            result = subprocess.run(
                [sys.executable, str(ROOT / 'build.py'), '--format', 'html', '--quarto', './quarto',
                 '--output-dir', 'output'],
                env=dict(os.environ, PATH=directory), cwd=work, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((work / 'output/hermes-kanban.html').read_text(), 'rendered')

    def test_storyboard(self):
        timeline = load_presentation()['slides'][3]['animation']
        steps = {step['id']: step for step in timeline['steps']}
        self.assertEqual(len(steps), 15)
        self.assertEqual(steps['plan-trigger']['overlays'], ['highlight-plan', 'trigger-plan'])
        self.assertEqual(steps['plan-flow']['overlays'], ['highlight-plan', 'flow-plan'])
        self.assertEqual(steps['plan-flow']['message'], steps['plan-trigger']['message'])
        self.assertEqual([effect['delay_ms'] for effect in steps['backlog-flow']['effects']], [0, 340, 680])
        self.assertTrue(steps['block']['visible']['blocked-add-csv-export'])
        self.assertFalse(steps['coordinate-flow']['visible']['blocked-add-csv-export'])
        self.assertTrue(steps['coordinate-flow']['visible']['developer-add-csv-export'])
        card = 'animated-card-add-csv-export'
        self.assertEqual([steps[id]['positions'][card][0] for id in ('claim', 'handoff', 'complete')], [131, 262, 393])
        self.assertFalse(steps['handoff']['visible']['developer-add-csv-export'])
        self.assertTrue(steps['handoff']['visible']['reviewer-add-csv-export'])
        self.assertEqual(steps['deactivate']['overlays'], [])
        self.assertEqual(steps['deactivate']['message'], steps['complete']['message'])
        self.assertEqual(steps['deactivate']['positions'], steps['complete']['positions'])

    def test_rejects_unknown_shapes(self):
        data = load_yaml(ROOT / 'workflow.yml')
        data['actions']['plan-activation']['overlay'].append('missing-shape')
        drawing = ET.parse(ROOT / 'quarto/diagrams/workflow.svg').getroot()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'invalid.yml'
            path.write_text(yaml.safe_dump(data), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'missing-shape'):
                compile_animation(path, drawing)

    def test_powerpoint_template_modes_and_click_effects(self):
        for no_background, no_template in ((False, False), (True, False), (False, True)):
            with self.subTest(no_background=no_background, no_template=no_template), tempfile.TemporaryDirectory() as directory:
                model = load_presentation(no_background, no_template=no_template)
                path = Path(directory) / 'presentation.pptx'
                export_powerpoint(model, path)
                with ZipFile(path) as deck:
                    master = ET.fromstring(deck.read('ppt/slideMasters/slideMaster1.xml'))
                    logo = master.find('.//p:pic/p:nvPicPr/p:cNvPr[@name="ZettaScale"]', NS)
                    self.assertEqual(logo is None, no_template)
                    self.assertEqual(master.find('p:cSld/p:bg', NS) is None, no_background or no_template)
                    slides = ET.fromstring(deck.read('ppt/presentation.xml')).findall('p:sldIdLst/p:sldId', NS)
                    self.assertEqual(len(slides), 6)
                    overview = ET.fromstring(deck.read('ppt/slides/slide2.xml'))
                    labels = [node.text for node in overview.findall('.//a:t', NS)]
                    self.assertTrue(all(f'Task {letter}' in labels for letter in 'ABCDE'))
                    self.assertFalse({'Add CSV export', 'Update docs', 'Fix login retry', '@developer', '@reviewer'} & set(labels))
                    names = {node.attrib['name'] for node in overview.findall('.//p:cNvPr', NS)}
                    self.assertTrue(names.isdisjoint(model['slides'][3]['animation']['initial_hidden']))
                    for pane in range(1, 7):
                        notes = ET.fromstring(deck.read(f'ppt/notesSlides/notesSlide{pane}.xml'))
                        self.assertTrue(notes.findall('.//a:t', NS))
                    slide = ET.fromstring(deck.read('ppt/slides/slide4.xml'))
                shape_ids = {node.attrib['id']: node.attrib['name'] for node in slide.findall('.//p:cNvPr', NS)}
                targets = slide.findall('.//p:spTgt', NS)
                self.assertTrue(all(shape_ids.get(node.attrib['spid']) not in (None, 'Title') for node in targets))
                title = slide.find('p:cSld/p:spTree/p:sp/p:txBody/a:p/a:r/a:t', NS)
                self.assertEqual(title.text, model['slides'][3]['title'])
                clicks = slide.findall('.//p:cTn[@nodeType="mainSeq"]/p:childTnLst/p:par', NS)
                self.assertEqual(len(clicks), 15)
                steps = model['slides'][3]['animation']['steps']
                messages = {step['message'] for step in steps if step['message']}
                visible_messages = set()
                for click, step in zip(clicks, steps):
                    start = click.find('p:cTn/p:stCondLst/p:cond', NS)
                    self.assertEqual(start.get('delay'), 'indefinite', step['id'])
                    self.assertEqual(len(click.findall('.//p:cTn[@nodeType="clickEffect"]', NS)), 1, step['id'])
                    moving = click.findall('.//p:animMotion/p:cBhvr/p:tgtEl/p:spTgt', NS)
                    moving_names = {shape_ids[target.attrib['spid']] for target in moving}
                    by_target = {}
                    for timing in click.findall('.//p:cTn[@presetClass]', NS):
                        target = timing.find('.//p:spTgt', NS)
                        by_target.setdefault(shape_ids[target.attrib['spid']], []).append(timing)
                    for message in messages.intersection(by_target):
                        value = by_target[message][0].find('.//p:set/p:to/p:strVal', NS).get('val')
                        if value == 'visible':
                            visible_messages.add(message)
                        else:
                            visible_messages.discard(message)
                    self.assertEqual(visible_messages, {step['message']} if step['message'] else set())
                    for effect in step['effects']:
                        if effect['kind'] == 'move':
                            motion = by_target[effect['target']][0].find('.//p:animMotion', NS)
                            self.assertIsNotNone(motion)
                            self.assertEqual(int(motion.find('p:cBhvr/p:cTn', NS).get('dur')), effect['duration_ms'])
                        else:
                            timing = by_target[effect['target']][0]
                            self.assertEqual(timing.find('p:stCondLst/p:cond', NS).get('delay'), str(effect['delay_ms']))
                            self.assertEqual(timing.find('.//p:set/p:to/p:strVal', NS).get('val'),
                                             'visible' if effect['visible'] else 'hidden')
                            self.assertEqual(timing.find('.//p:animEffect', NS) is not None, bool(effect['duration_ms']))
                    for name in moving_names.intersection(step['visible']):
                        self.assertTrue(step['visible'][name], f'{name} must be visible before it moves')
                    for group in step['streams']:
                        members = [name for name in moving_names if name.startswith(group + ' · stream')]
                        self.assertTrue(members)
                        for name in members:
                            motion = by_target[name][-1].find('.//p:animMotion/p:cBhvr/p:cTn', NS)
                            self.assertEqual(motion.get('repeatCount'), 'indefinite')
                            self.assertEqual(motion.find('p:endCondLst/p:cond', NS).get('evt'), 'onNext')

    def test_web_powerpoint_renders_each_workflow_state(self):
        model = load_presentation()
        workflow = model['slides'][3]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hermes-kanban-web.pptx'
            export_powerpoint(model, path, web=True)
            deck = Presentation(path)
        steps = workflow['animation']['steps']
        self.assertEqual(len(deck.slides), len(model['slides']) + len(steps))
        self.assertIsNone(deck.slide_masters[0]._element.find('p:cSld/p:bg', NS))
        self.assertIsNone(deck.slide_masters[0]._element.find('.//p:pic', NS))
        states = list(deck.slides)[3:4 + len(steps)]
        card = '!!animated-card-add-csv-export'
        initial = {shape.name: shape for shape in states[0].shapes}
        self.assertNotIn(card, initial)
        self.assertNotIn('Workflow message', initial)
        self.assertEqual(initial['Title'].text, workflow['title'])
        overlays = {overlay for step in steps for overlay in step['overlays']}
        locations = {}
        for slide, step in zip(states[1:], steps):
            with self.subTest(step=step['id']):
                shapes = {shape.name: shape for shape in slide.shapes}
                self.assertEqual(shapes['Title'].text, workflow['title'])
                self.assertEqual(shapes['Workflow message'].text, step['message'])
                self.assertIsNone(slide._element.find('p:timing', NS))
                self.assertEqual(overlays & shapes.keys(), set(step['overlays']))
                self.assertFalse(slide._element.xpath('.//p:transition[@advTm]'))
                for target, visible in step['visible'].items():
                    self.assertEqual('!!' + target in shapes, visible)
                morph = slide._element.xpath('.//*[local-name()="morph"]')
                self.assertEqual(bool(morph), any(effect['kind'] == 'move' for effect in step['effects']))
                if card in shapes:
                    locations[step['id']] = shapes[card].left
        self.assertLess(locations['backlog-flow'], locations['claim'])
        self.assertLess(locations['claim'], locations['handoff'])
        self.assertLess(locations['handoff'], locations['complete'])
        self.assertEqual(locations['complete'], locations['deactivate'])


if __name__ == '__main__':
    unittest.main()
