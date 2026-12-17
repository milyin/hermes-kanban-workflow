# Hermes Kanban Workflow

Hermes gives each Kanban card a scratch directory. The Developer runs Codex there, and Codex clones the repositories the card needs. The project workflow repository holds repository settings, project-specific prompts, and persistent memory. The Kanban board coordinates assignments, dependencies, and review.

## Install

From an interactive terminal, run:

```bash
curl -fsSL https://raw.githubusercontent.com/milyin/hermes-kanban-workflow/main/bootstrap.sh | bash
```

Choose an installation directory, then enter a GitHub repository for project policy or press Enter to start with local Git. The starting branch defaults to `main`. Guided setup names the repository and installation branch and asks for permission before publishing it.

For terminal-free initialization, pass `--non-interactive --parent DIRECTORY --workflow-repo ''` to the bootstrap to start with local Git. [Unattended initialization and sign-in](INSTALLATION.md#initialize-without-a-terminal)

```text
HERMES_KANBAN_PREBINDGEN/
├── workflow                          runs project commands
├── .hermes-kanban-project-workflow/   repository settings, prompts, and project memory
└── .hermes-local/                     credentials, board, sessions, and runtime
    ├── kanban-workflow/               shared workflow and its source checkout
    └── kanban/workspaces/<card-id>/   scratch directory on the default board
```

Use a dedicated parent directory for each installation. The parent can be an ordinary directory outside Git. From the installation directory, run `./workflow shell`, then use `hermes` there. Type `exit` to leave it.

Run `./workflow --help` to list the commands and `./workflow COMMAND --help` for options. Use `./workflow quota` to check Codex quota. From the source checkout, the command is `./scripts/workflow`.

Interactive setup can guide you through registering a GitHub App, configuring an existing App, or skipping App setup. Use an App for bot-authored PRs and reports. Basic Kanban work can run without one. [GitHub App setup](doc/GITHUB_APP.md)

For disposable development installations, use the [native Hermes fixture](doc/HERMES_FIXTURE.md) to check gateway connectivity and scheduled Architect delivery with a local synthetic model.

Project setup registers one Hermes cron job that runs the schedule proxy every five minutes. It loads the template and project `cron.yaml` files. By default, the Architect plans daily, the Coordinator reconciles issues with cards four times a day and checks for stalled work and release tasks every ten minutes, and the four shipped profiles review memory daily. Additional Hermes profiles can join the schedule through the project configuration. Enable this project's scheduler with `./workflow setup service enable` and check it with `./workflow setup service status`. [Project gateway and deletion behavior](doc/PROJECT.md#run-scheduled-workflow-jobs)

During setup, enable either Field Service direction independently. **Upstream** can publish shareable workflow edits as a draft PR in this shared repository. **Downstream** stages the local changes on current upstream and requires behavior verification before installing an update that involves local changes. If required verification is missing or fails, the installation stays at its current version. Both directions start disabled. The schedule proxy runs maintenance automatically, and `./workflow update` runs it on demand. [Field Service setup](doc/PROJECT.md#maintain-the-installed-workflow)

Run `./workflow worker view WORKER CARD_ID` from the installation directory to read a Codex transcript or the latest completed Copilot response. Run `./workflow worker take WORKER CARD_ID` to attach interactively to Codex or resume an eligible saved Codex or Copilot session. Add `--force` to `take` to bypass the startup cooldown and memory pressure checks when resuming. Pass `--board BOARD` to select a different board.

Scheduled Hermes role runs start fresh conversations. Codex workers keep a separate resumable conversation for each card and worker name. In `.hermes-kanban-project-workflow/`, each profile can have a `prompt.md`, named facts under `memory/`, and active problems with occurrence logs under `escalate/`. Use `worker.yaml` under the profile to configure its named worker. The roles use `hermes_project_memory` to commit and push changes to the installation branch. The schedule proxy also saves direct overrides and synchronizes that branch. The same checkout holds `codex-sandbox.yaml` and `github-app.yaml`. New workers read the current sandbox settings.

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

If you use direnv with its shell hook enabled, copy `.hermes-local/kanban-workflow/source/.envrc` into the installation directory and run `direnv allow` there. [Shell hook setup](https://direnv.net/docs/hook.html)
