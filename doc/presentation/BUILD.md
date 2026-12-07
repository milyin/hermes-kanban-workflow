# Build from `doc/presentation`

Run these commands while your terminal is in `doc/presentation`, the directory containing this guide, `build.py`, and `requirements.txt`. Use Python 3.11 or newer. HTML builds need Quarto, and PowerPoint builds need Cairo. See the [prerequisites](README.md#prerequisites).

## Reuse a virtual environment created here

If you already created `build/presentation-venv` in this directory, reuse it to install the dependencies and build both decks.

```bash
build/presentation-venv/bin/python -m pip install -r requirements.txt
build/presentation-venv/bin/python build.py
```

The `requirements.txt` path is relative to your current directory. If you got a “No such file or directory” error, retry the install command above.

## Build with a new virtual environment

Use the repository’s build directory for the virtual environment.

```bash
python3 -m venv ../../build/presentation-venv
../../build/presentation-venv/bin/python -m pip install -r requirements.txt
```

The first command builds both formats. Use one of the other two for a single format.

```bash
../../build/presentation-venv/bin/python build.py
../../build/presentation-venv/bin/python build.py --format html
../../build/presentation-venv/bin/python build.py --format pptx
```

Open [quarto/hermes-kanban.html](quarto/hermes-kanban.html) in a browser or [quarto/hermes-kanban.pptx](quarto/hermes-kanban.pptx) in PowerPoint. If you are reusing the environment created here, substitute `build/presentation-venv/bin/python` for `../../build/presentation-venv/bin/python` in the examples.

## Build without the background

```bash
../../build/presentation-venv/bin/python build.py --format all --no-background --output-dir ../../build/presentation/plain
```

This writes `hermes-kanban-no-background.html` and `hermes-kanban-no-background.pptx` under `../../build/presentation/plain/`. Both keep the logo and animations. To export a single format, replace `--format all` with `--format html` or `--format pptx`.

Use `--output-dir PATH` to choose another output folder. Relative paths start from `doc/presentation` when you run the command here. Use `--quarto PATH` to select a Quarto executable for HTML or `--help` to list the available options.
