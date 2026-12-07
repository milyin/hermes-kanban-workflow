# Hermes Kanban Workflow

Hermes gives each Kanban card a scratch directory. The Developer runs Codex there, and Codex clones the repositories the card needs. The project workflow repository holds repository settings, project-specific prompts, and persistent memory. The Kanban board coordinates assignments, dependencies, and review.

## Install

From an interactive terminal, run:

```bash
curl -fsSL https://raw.githubusercontent.com/milyin/hermes-kanban-workflow/main/bootstrap.sh | bash
```

Choose an installation directory, then enter a GitHub repository for the project workflow or press Enter to start with local Git. The branch defaults to `main`. Setup commits missing workflow defaults and pushes them if you chose a GitHub repository.

```text
HERMES_KANBAN_PREBINDGEN/
├── env.sh                            opens this installation’s Hermes shell
├── update.sh                         refreshes the shared workflow
├── session.sh                        opens a card’s Codex session
├── quota.sh                          shows the current Codex quota
├── .hermes-kanban-workflow/           read-only base profiles, skills and card workflow
├── .hermes-kanban-project-workflow/   repository settings, prompts, and project memory
└── .hermes-local/                     credentials, board, sessions, and runtime
    └── kanban/workspaces/<card-id>/   scratch directory on the default board
```

Use a dedicated parent directory for each installation. The parent can be an ordinary directory outside Git. From the installation directory, run `./env.sh`, then use `hermes` there. Type `exit` to leave it.

Interactive setup can guide you through registering a GitHub App, configuring an existing App, or skipping App setup. Use an App for bot-authored PRs and reports. Basic Kanban work can run without one. [GitHub App setup](doc/GITHUB_APP.md)

Project setup registers one Hermes cron job that runs the schedule proxy every five minutes. It loads the template and project `cron.yaml` files. By default, the Architect plans daily and creates cards four times a day, the Coordinator reconciles the board every ten minutes, and the four shipped profiles review memory daily. Additional Hermes profiles can join the schedule through the project configuration. Run `hermes gateway run` from the project shell to process the schedule.

Run `./update.sh` from the installation directory. The updater commits local edits to managed workflow files on an installation branch in `.hermes-kanban-workflow/`, merges the upstream branch, and installs the result. If Git reports a conflict, resolve it before running the updater again. Use `./update.sh --create-pr` to push the installation branch and open a pull request for its changes. From the same directory, run `./session.sh CARD_ID` to open a live or saved Codex session. Pass `--board BOARD` to select a different board.

Each automated role run starts a fresh conversation. In `.hermes-kanban-project-workflow/`, each profile can have a `prompt.md`, named facts under `memory/`, and active problems with occurrence logs under `escalate/`. The roles use `hermes_project_memory` to commit changes locally and review facts and escalations together each night. Push the project workflow repository when you want to share its commits. The same checkout holds `codex-sandbox.yaml` and `github-app.yaml`. New workers read the current sandbox settings.

The [project deployment guide](doc/PROJECT.md) covers repository settings, schedules, and upgrades. The [workflow specification](doc/WORKFLOW.md) describes card handoffs and release authority. The [installation guide](INSTALLATION.md) covers prerequisites, authentication and project setup.

## Build the presentation

On macOS or Linux, install Python 3.11 or newer, put Quarto on your `PATH`, and install Cairo for PowerPoint export. Use `brew install cairo` on macOS. On Debian or Ubuntu, use `sudo apt install python3-venv libcairo2`. [Quarto installation](https://quarto.org/docs/download/)

From the repository root, create a Python environment and build both formats:

```bash
python3 -m venv build/presentation-venv
build/presentation-venv/bin/python -m pip install -r doc/presentation/requirements.txt
build/presentation-venv/bin/python doc/presentation/build.py
```

Open [hermes-kanban.html](doc/presentation/quarto/hermes-kanban.html) in a browser or [hermes-kanban.pptx](doc/presentation/quarto/hermes-kanban.pptx) in PowerPoint. Use `--format html` or `--format pptx` to build one format, or `--output-dir PATH` to write the files elsewhere.

To export PowerPoint without the template background, run:

```bash
build/presentation-venv/bin/python doc/presentation/build.py --format pptx --no-background
```

Open the resulting `doc/presentation/quarto/hermes-kanban-no-background.pptx`. It keeps the logo and animations. See the [editing guide](doc/presentation/quarto/README.md) for the shared slide, template, and animation sources.

## Optional direnv activation

If you use direnv with its shell hook enabled, run `direnv allow` in the template checkout. Its `.envrc` loads the same project settings automatically when you enter that checkout. [Shell hook setup](https://direnv.net/docs/hook.html)
