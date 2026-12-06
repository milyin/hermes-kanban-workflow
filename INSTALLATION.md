# Hermes Kanban Workflow setup

The installer sets up two Git repositories. The **project workspace** at `.hermes-kanban-project-workspace/` holds the code and project documents and supplies card worktrees. The **project workflow prompts** repository at `.hermes-kanban-project-workflow/` holds the instructions and settings that adapt the four roles to this project. Each repository can start locally or be cloned from GitHub. The universal profiles and card workflow live in `.hermes-kanban-workflow/`. See the [project deployment guide](doc/PROJECT.md) for board setup and the [GitHub App guide](doc/GITHUB_APP.md) for PR and report publication.

For the guided GitHub project setup, start the harness installer in an interactive terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/milyin/hermes-kanban-workflow/main/bootstrap.sh | bash
```

Enter an absolute path or a path relative to the directory where you started the installer. For example, from `~/HERMES_DEV`, entering `HERMES_KANBAN_PREBINDGEN` installs the local Hermes instance in `~/HERMES_DEV/HERMES_KANBAN_PREBINDGEN/.hermes-local/`. Choose a dedicated directory for each installation. The installer refuses the home directory itself. The shared workflow, project workspace and project workflow prompts are sibling Git checkouts alongside a private `.hermes-local/` runtime in the guided layout. An existing template checkout can start the same wizard with `./install.sh`. Cloning a private workspace requires Git access to it.

## 1. Prerequisites

Install Bash, Git, `flock`, Python 3.9 or later with `venv` and `ensurepip`, and [Codex CLI](https://learn.chatgpt.com/docs/quickstart) 0.172.0 or later. Hermes must support `hermes pm install`, `hermes dashboard --isolated`, and `hermes kanban boards set-default-workdir`. You can reuse an existing Hermes installation.

Use APT to install the system packages on Debian or Ubuntu, including WSL.

```bash
sudo apt update
sudo apt install ca-certificates curl git libatomic1 python3 python3-venv util-linux
```

If you need to install Hermes, run its installer outside this repository. [Hermes installation guide](https://hermes-agent.nousresearch.com/docs/getting-started/installation)

```bash
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive
```

## 2. Choose project workspace settings

At either repository prompt, press Enter to start with a local Git repository, or enter a GitHub `owner/repo` name or HTTPS or SSH clone URL. Choose a branch for each repository. Press Enter at either branch prompt to use `main`.

Setup preserves existing workflow files and commits missing role prompts and worker sandbox settings. If you choose a GitHub workflow repository, setup pushes the additions to the selected branch using your Git credentials. Choose a writable branch if setup needs to add files.

If the selected GitHub branch is missing, setup starts it from the remote’s default branch. An empty workspace gets an initial local commit so Git can create card worktrees.

Choose **local** if the browser runs on the Hermes host, or **ssh** if the browser connects through a tunnel from another machine. The dashboard binds to loopback in both modes. For SSH access, the installer also asks for the connection details used to build the tunnel command.

The installer creates four profiles using the `openai-codex` provider. The Developer runs Codex on assigned cards. The Reviewer checks the results. The board is bound to the selected repository. Architect and Coordinator can read its committed root `AGENTS.md` when present.

First choose the Hermes model that manages cards for the Developer profile. The next prompt selects the default model for the Codex agent that the Developer profile launches to carry out each coding job. To override it for one job, put a line such as `model: gpt-6.2-astra` in the card description.

The installer prepares the runtime, creates the workflow virtual environment, and installs the profiles. Settings, credentials and Kanban data live in the installation directory’s `.hermes-local/`.

Choose a free dashboard port on the Hermes host, or press Enter for a CLI-only shell. Give each installation its own port to run dashboards in parallel. The installer saves the port and access settings in `.hermes-local/dashboard.env`. To change the port, rerun `./install.sh init` from the installed workflow checkout. Enter `off` to clear the saved port.

## 3. Open the shell and sign in

Open the project shell from the installation directory that contains `.hermes-local/`.

```bash
./env.sh
```

Your prompt shows `(hermes)` while the project settings are active. Type `exit` to return to your previous shell and environment.

In this shell, `hermes` and `codex` use the project's settings and credentials. If you selected a port during setup, `./env.sh` starts the dashboard on that port. To choose another port for one shell session, set `HERMES_DASHBOARD_PORT` when opening it.

```bash
HERMES_DASHBOARD_PORT=9120 ./env.sh
```

The launcher prints the browser URL when the configured port is available to this installation. If you chose SSH access, it also prints the tunnel command to run on the machine with your browser. Leave the tunnel running while using the dashboard. The Files tab opens at the repository root. Dashboard startup errors are logged to `.hermes-local/cache/dashboard.log`.

Run the authentication commands printed by the installer from the project shell. The Hermes profiles share the workspace's default Hermes login. If Hermes is logged out, sign in once with `hermes -p default auth add openai-codex --type oauth`. The Codex CLI that does the work on cards has its own session. Run `codex login` if its status reports that it is logged out. [Hermes profile authentication](https://hermes-agent.nousresearch.com/docs/user-guide/profiles)

The installer installs Hermes’s bundled `sdlc-review` skill for the reviewer and disables automatic card decomposition.

## 4. Optional GitHub setup

For local GitHub PR work, install `gh` with `sudo apt install gh`, sign in with `gh auth login`, and configure Git credentials with `gh auth setup-git`. The account needs access to the target GitHub repository and a writable head branch.

The installer seeds new worker sandbox policies with limited network access to GitHub, Cargo, and Gradle plugin hosts. Edit `.hermes-kanban-project-workflow/codex-sandbox.yaml` to allow another required host. Set its hostname to `"allow"` under `network.domains` and ensure `network.enabled` is true. The next worker launch reads those settings and translates them into a native Codex permission profile. Commit the edit for the project’s Git history. [Project settings](doc/PROJECT.md#edit-project-settings) · [Codex permission profiles](https://learn.chatgpt.com/docs/permissions)

For App-authored publication, use the optional App wizard during interactive setup. You can register a new App in your browser, configure one you already own, or skip setup. Rerun `./install.sh init` from the installed template checkout to open the wizard later and keep or change the current settings. `update` and non-interactive installation skip the wizard. The wizard commits public settings locally in `.hermes-kanban-project-workflow/github-app.yaml`. Give it the path to the PEM on the Hermes host, or defer the key until you need publication. [GitHub App setup](doc/GITHUB_APP.md)

## 5. Run a card

After authenticating, start the workspace gateway with `hermes gateway run` from the project shell if it is stopped. The native **Kanban Schedule Proxy** wakes every five minutes and runs the jobs defined by the layered `cron.yaml` files. Use `hermes -p default cron list` to inspect the native schedule. [Project schedules](doc/PROJECT.md#run-scheduled-workflow-jobs)

Create a card in the dashboard or with `hermes kanban create` and assign it to the profile that will implement it. Give a clear goal and expected deliverable. Include the repository and branch for repository work and the PR URL when updating one. For longer tasks or operator sessions, set an appropriate card runtime limit.

A worktree card uses its board's configured checkout when no repository path is given. Hermes creates a separate branch and checkout under that repository's `.worktrees/` directory. For a different repository on the same board, pass `--workspace worktree:/absolute/path/to/checkout` when creating the card. For a project covering several repositories on one board, use the [project manifest](doc/PROJECT.md) and its component checkouts. To change an existing board's checkout from the project shell, run `hermes kanban boards set-default-workdir BOARD /absolute/path/to/checkout`.

Add a standalone line such as `model: gpt-6.2-astra` to the card description to select the Codex model for the next developer run. This line takes precedence over operator comments. With no description override, the latest standalone `model:` operator comment selects the model. An empty `model:` comment clears the comment override. If there is no override, or if Codex rejects it, the launcher uses the default chosen during installation. The card's built-in **Model** field controls Hermes.

```bash
hermes kanban comment CARD_ID 'model: gpt-6.2-astra' --author operator
```

To create a PR task from a GitHub issue, run the helper below. It prints the exact Kanban command it runs. Project cards enter Triage for routing. On a standalone board, add `--assignee PROFILE` before the issue URL to select an implementer, or let Hermes use the board's default assignment.

```bash
./workflow/create-issue-task.sh https://github.com/owner/repo/issues/123
```

To verify a fresh installation, create a card that exercises the developer, Codex, and reviewer without needing GitHub access. Check that it reaches Done.

```bash
hermes kanban create "Verify Hermes Codex workflow" --assignee developer \
  --workspace scratch --max-runtime 5m \
  --body "Explain in one sentence why six times seven equals 42. The sentence is the deliverable. No repository or PR is needed."
hermes kanban list
```

If you configured a worktree checkout, also run a card with `--workspace worktree` and no path to test the board default. Use a checkout with a configured remote and access to the starting branch. Replace the example repository and branch with yours.

```bash
hermes kanban --board default create "Verify worktree setup" --assignee developer \
  --workspace worktree --max-runtime 5m \
  --body "Use owner/repo and its main branch. Report the HEAD commit and one tracked file. Leave the checkout clean."
```

Check that the card uses a linked checkout under the configured repository's `.worktrees/` directory and reaches Done.

On the Hermes host, run `./session.sh CARD_ID` from the installation directory, alongside `env.sh` and `update.sh`. Setup and updates install this launcher. It uses the bound board unless you pass `--board BOARD`. It connects to the live Codex session or resumes the saved thread after the worker stops. If Hermes has cleaned up the original workspace, the saved conversation opens read-only. After the operator disconnects and Codex is idle, Hermes hands the result to `reviewer`. Review approval completes the card.

Set `HERMES_WORKFLOW_PYTHON` if the session launcher should use a Python interpreter outside the installed workflow virtual environment. Existing cards with `./workflow/session.sh CARD_ID` can still use that command from the workflow checkout.
