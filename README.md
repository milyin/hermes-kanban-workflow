# Hermes Kanban Workflow

Point the Kanban board at the Git repository you develop. Hermes creates a linked Git worktree for each worktree card. The Developer works directly in that checkout, and the Reviewer checks the changes on the same card. The project workspace supplies the source code and its usual `AGENTS.md`. A separate Git repository holds the project workflow prompts for the four roles.

## Install

From an interactive terminal, run:

```bash
curl -fsSL https://raw.githubusercontent.com/milyin/hermes-kanban-workflow/main/bootstrap.sh | bash
```

Choose an installation directory, then enter a GitHub repository or press Enter to start with local Git for each checkout. The **project workspace** supplies code and documents for card worktrees. The **project workflow prompts** repository holds project-specific role instructions and settings. Both branch prompts default to `main`. Setup commits missing workflow defaults and pushes them if you chose a GitHub workflow repository.

```text
HERMES_KANBAN_PREBINDGEN/
├── env.sh                            opens this installation’s Hermes shell
├── update.sh                         refreshes the shared workflow
├── session.sh                        opens a card’s Codex session
├── quota.sh                          shows the current Codex quota
├── .hermes-kanban-workflow/           read-only base profiles, skills and card workflow
├── .hermes-kanban-project-workflow/   role prompts, worker sandbox and GitHub App settings
├── .hermes-kanban-project-workspace/  project workspace used as the board source
│   └── .worktrees/<card-id>/           created when a worktree card runs
└── .hermes-local/                     credentials, board, sessions and installed runtime
```

Use a dedicated parent directory for each installation. The parent can be an ordinary directory outside Git. From the installation directory, run `./env.sh`, then use `hermes` there. Type `exit` to leave it.

Interactive setup can guide you through registering a GitHub App, configuring an existing App, or skipping App setup. Use an App for bot-authored PRs and reports. Basic Kanban work can run without one. [GitHub App setup](doc/GITHUB_APP.md)

Project setup registers one Hermes cron job that runs the schedule proxy every five minutes. It loads the template and project `cron.yaml` files. By default, the Architect plans daily and creates cards four times a day, the Coordinator reconciles the board every ten minutes, and the four shipped profiles review memory daily. Additional Hermes profiles can join the schedule through the project configuration. Run `hermes gateway run` from the project shell to process the schedule.

Run `./update.sh` from the installation directory. The updater commits local edits to managed workflow files on an installation branch in `.hermes-kanban-workflow/`, merges the upstream branch, and installs the result. If Git reports a conflict, resolve it before running the updater again. Use `./update.sh --create-pr` to push the installation branch and open a pull request for its changes. From the same directory, run `./session.sh CARD_ID` to open a live or saved Codex session. Pass `--board BOARD` to override the bound board.

Each automated role run starts a fresh conversation. In `.hermes-kanban-project-workflow/`, each profile can have a `prompt.md`, named facts under `memory/`, and active problems with occurrence logs under `escalate/`. The roles use `hermes_project_memory` to commit changes locally and review facts and escalations together each night. Push the project workflow repository when you want to share its commits. The same checkout holds `codex-sandbox.yaml` and `github-app.yaml`. New workers read the current sandbox settings.

The [project deployment guide](doc/PROJECT.md) covers board binding, schedules, upgrades, and optional manifest-based installations. The [workflow specification](doc/WORKFLOW.md) describes card handoffs and release authority. The [installation guide](INSTALLATION.md) covers prerequisites, authentication and project setup.

## Optional direnv activation

If you use direnv with its shell hook enabled, run `direnv allow` in the template checkout. Its `.envrc` loads the same project settings automatically when you enter that checkout. [Shell hook setup](https://direnv.net/docs/hook.html)
