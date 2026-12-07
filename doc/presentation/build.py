#!/usr/bin/env python3
"""Build the browser and PowerPoint decks from the shared presentation source."""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from model import ROOT, load_presentation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--format', choices=('all', 'html', 'pptx'), default='all')
    parser.add_argument('--no-background', action='store_true', help='omit the template background and keep the logo')
    parser.add_argument('--no-template', action='store_true', help='omit both the template background and the logo')
    parser.add_argument('--pptx-web', action='store_true', help='build a logo-free PowerPoint with one slide per workflow step')
    parser.add_argument('--output-dir', type=Path, help='place both generated files in this directory')
    parser.add_argument('--quarto', default='quarto', help='Quarto executable used for HTML')
    args = parser.parse_args()

    quarto = None
    if args.format in ('all', 'html'):
        quarto = shutil.which(os.path.expanduser(args.quarto))
        if quarto is None:
            parser.error(f'Quarto executable {args.quarto!r} was not found. Install Quarto on PATH, '
                         'pass its path with --quarto, or use --format pptx for a PowerPoint-only build.')
        quarto = os.path.abspath(quarto)

    model = load_presentation(args.no_background, no_template=args.no_template)
    output_dir = args.output_dir.resolve() if args.output_dir else ROOT / 'quarto'
    output_dir.mkdir(parents=True, exist_ok=True)
    name = 'hermes-kanban'
    if args.no_template:
        name += '-no-template'
    elif args.no_background:
        name += '-no-background'
    if quarto is not None:
        with tempfile.TemporaryDirectory() as work_dir:
            work = Path(work_dir)
            model_path = work / 'presentation.json'
            model_path.write_text(json.dumps(model), encoding='utf-8')
            environment = dict(os.environ, PRESENTATION_MODEL=str(model_path))
            render_name = 'presentation-' + work.name + '.html'
            command = [quarto, 'render', 'presentation.qmd', '--output', render_name,
                       '--output-dir', str(work), '--quiet']
            try:
                subprocess.run(command, cwd=ROOT / 'quarto', env=environment, check=True)
                output = output_dir / (name + '.html')
                shutil.copyfile(work / render_name, output)
                print(output)
            finally:
                (ROOT / 'quarto' / render_name).unlink(missing_ok=True)
    if args.format in ('all', 'pptx'):
        from powerpoint import export_powerpoint

        output = output_dir / ('hermes-kanban-web.pptx' if args.pptx_web else name + '.pptx')
        export_powerpoint(model, output, web=args.pptx_web)
        print(output)


if __name__ == '__main__':
    main()
