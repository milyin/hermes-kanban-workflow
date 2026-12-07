# Build the Hermes Kanban presentation

Run the commands below from `doc/presentation`, the directory containing this README, `requirements.txt`, and `build.py`. The build produces a self-contained HTML deck and an editable PowerPoint deck. Slide 4 has the same 15 animation steps in both formats.

## Prerequisites

- Python 3.11 or newer. On Debian or Ubuntu, install `python3-venv` if `python3 -m venv` is unavailable.
- Quarto for HTML. On macOS with Homebrew, run `brew install --cask quarto`. Check that `quarto --version` works before building HTML. If Quarto is outside your `PATH`, pass its executable path with `--quarto`. PowerPoint-only builds work without Quarto.
- Cairo for PowerPoint. Run `brew install cairo` on macOS or `sudo apt install libcairo2` on Debian or Ubuntu.

Create a local Python environment and install the build dependencies. If you already created `build/presentation-venv` in this directory, start with the install command.

```bash
python3 -m venv build/presentation-venv
build/presentation-venv/bin/python -m pip install -r requirements.txt
```

## Build both formats

```bash
build/presentation-venv/bin/python build.py
```

Open [hermes-kanban.html](quarto/hermes-kanban.html) in a browser or [hermes-kanban.pptx](quarto/hermes-kanban.pptx) in PowerPoint. The default output directory is `quarto/`.

## Build one format

```bash
build/presentation-venv/bin/python build.py --format html
build/presentation-venv/bin/python build.py --format pptx
```

## Build without the background

```bash
build/presentation-venv/bin/python build.py --format all --no-background --output-dir build/presentation/plain
```

This writes `hermes-kanban-no-background.html` and `hermes-kanban-no-background.pptx` to `build/presentation/plain/`. Both keep the logo and animations. Use `--format html` or `--format pptx` with `--no-background` to build just one file.

## Build PowerPoint without the template

```bash
build/presentation-venv/bin/python build.py --format pptx --no-template
```

Open `quarto/hermes-kanban-no-template.pptx`. This version uses PowerPoint's default canvas color and omits the logo. It keeps the editable slides, speaker notes, and animation steps.

## Build for PowerPoint for the web

```bash
build/presentation-venv/bin/python build.py --format pptx --pptx-web
```

Open `quarto/hermes-kanban-web.pptx` and start Slide Show. This logo-free deck uses one editable slide for each of the 15 workflow steps. Every click advances one step, and Morph animates the card moves where supported. The data-flow dots are static and cards and badges appear together within a step.

## Build options

| Option | Effect |
| --- | --- |
| `--format all` | Build HTML and PowerPoint. This is the default. |
| `--format html` | Build the Quarto HTML deck. |
| `--format pptx` | Build the PowerPoint deck. |
| `--no-background` | Omit the template background and add `-no-background` to the output filename. |
| `--no-template` | Omit the background and logo and add `-no-template` to the output filename. |
| `--pptx-web` | Export `hermes-kanban-web.pptx` with the workflow steps on separate slides and omit the template. |
| `--output-dir PATH` | Write the files to `PATH` instead of `quarto/`. Relative paths start from `doc/presentation` when you run the command here. |
| `--quarto PATH` | Use a particular Quarto executable for HTML. Pass an absolute path or a path relative to `doc/presentation`. The default is `quarto` on `PATH`. |
| `-h`, `--help` | Show the command-line options. |

This example selects the Quarto executable explicitly and writes the HTML deck to a separate directory.

```bash
build/presentation-venv/bin/python build.py --format html --quarto "$(command -v quarto)" --output-dir build/presentation/html
```

See the [editing guide](quarto/README.md#edit) for the shared slide, template, animation, and diagram sources.

## Rebuild the original HTML deck

```bash
python3 render.py
```

Open [reuse-first.html](renders/reuse-first.html) in a browser. This older deck has its own [speaker notes](speaker-notes.md).
