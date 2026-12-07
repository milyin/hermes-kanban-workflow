# Build the Hermes Kanban presentation

Run the commands below from the repository root. If your terminal is already in `doc/presentation`, follow the [build guide for this directory](BUILD.md). The build produces a self-contained HTML deck and an editable PowerPoint deck. Slide 4 has the same 15 animation steps in both formats.

## Prerequisites

- Python 3.11 or newer. On Debian or Ubuntu, install `python3-venv` if `python3 -m venv` is unavailable.
- Quarto for HTML. Put `quarto` on your `PATH` or pass its executable path with `--quarto`.
- Cairo for PowerPoint. Run `brew install cairo` on macOS or `sudo apt install libcairo2` on Debian or Ubuntu.

Create a local Python environment and install the build dependencies:

```bash
python3 -m venv build/presentation-venv
build/presentation-venv/bin/python -m pip install -r doc/presentation/requirements.txt
```

## Build both formats

```bash
build/presentation-venv/bin/python doc/presentation/build.py
```

Open [hermes-kanban.html](quarto/hermes-kanban.html) in a browser or [hermes-kanban.pptx](quarto/hermes-kanban.pptx) in PowerPoint. The default output directory is `doc/presentation/quarto/`.

## Build one format

```bash
build/presentation-venv/bin/python doc/presentation/build.py --format html
build/presentation-venv/bin/python doc/presentation/build.py --format pptx
```

## Build without the background

```bash
build/presentation-venv/bin/python doc/presentation/build.py --format all --no-background --output-dir build/presentation/plain
```

This writes `hermes-kanban-no-background.html` and `hermes-kanban-no-background.pptx` to `build/presentation/plain/`. Both keep the logo and animations. Use `--format html` or `--format pptx` with `--no-background` to build just one file.

## Build options

| Option | Effect |
| --- | --- |
| `--format all` | Build HTML and PowerPoint. This is the default. |
| `--format html` | Build the Quarto HTML deck. |
| `--format pptx` | Build the PowerPoint deck. |
| `--no-background` | Omit the template background and add `-no-background` to the output filename. |
| `--output-dir PATH` | Write the files to `PATH` instead of `doc/presentation/quarto/`. Relative paths are resolved from the directory in which you run the command. |
| `--quarto PATH` | Use a particular Quarto executable for HTML. The default is `quarto` on `PATH`. |
| `-h`, `--help` | Show the command-line options. |

For example, select the Quarto executable explicitly and write only the HTML deck to a separate directory:

```bash
build/presentation-venv/bin/python doc/presentation/build.py --format html --quarto "$(command -v quarto)" --output-dir build/presentation/html
```

See the [editing guide](quarto/README.md#edit) for the shared slide, template, animation, and diagram sources.

## Rebuild the original HTML deck

```bash
python3 doc/presentation/render.py
```

Open [reuse-first.html](renders/reuse-first.html) in a browser. This older deck has its own [speaker notes](speaker-notes.md).
