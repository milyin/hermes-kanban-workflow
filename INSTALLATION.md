# Hermes Kanban Workflow setup

The installer creates a local Hermes instance and installs the shared workflow inside `.hermes-local/`. The Git repository in `.hermes-kanban-project-workflow/` holds project prompts, memory, and settings, including the Git repositories and branches used by cards. Hermes creates a scratch directory for each card. [Project deployment guide](doc/PROJECT.md)

For the guided GitHub project setup, start the harness installer in an interactive terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/milyin/hermes-kanban-workflow/main/bootstrap.sh | bash
```

Enter an absolute path or a path relative to the directory where you started the installer. For example, from `~/HERMES_DEV`, entering `HERMES_KANBAN_PREBINDGEN` installs the local Hermes instance in `~/HERMES_DEV/HERMES_KANBAN_PREBINDGEN/.hermes-local/`. Choose a dedicated directory for each installation. The installer refuses the home directory itself. The project workflow repository sits beside `.hermes-local/`. To reopen the wizard from the installation directory, run `.hermes-local/kanban-workflow/source/install.sh init`.

## 1. Prerequisites

Install Bash, Git, `flock`, Python 3.9 or later with `venv` and `ensurepip`, and [Codex CLI](https://learn.chatgpt.com/docs/quickstart) 0.172.0 or later. Hermes must support `hermes pm install`, `hermes dashboard --isolated`, and `hermes kanban create --workspace scratch`. You can reuse an existing Hermes installation.

Use APT to install the system packages on Debian or Ubuntu, including WSL.

```bash
sudo apt update
sudo apt install ca-certificates curl git libatomic1 python3 python3-venv util-linux
```

If you need to install Hermes, run its installer outside this repository. [Hermes installation guide](https://hermes-agent.nousresearch.com/docs/getting-started/installation)

```bash
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive
```

## 2. Choose the project workflow repository

At the repository prompt, press Enter to start with local Git, or enter a GitHub `owner/repo` name or clone URL. The starting branch defaults to `main`. If it is missing, setup starts from the remote’s default branch. Each installation gets a branch named `hermes-project/<installation-id>`. Setup commits missing defaults there and pushes the branch if you chose a GitHub repository.

Put the project's source repositories and target branches in `repositories.yaml` in the workflow checkout. Keep project-wide instructions in the workflow repository and code-specific instructions in each source repository's `AGENTS.md`. [Repository settings](doc/PROJECT.md#configure-repositories)

Choose **local** if the browser runs on the Hermes host, or **ssh** if the browser connects through a tunnel from another machine. The dashboard binds to loopback in both modes. For SSH access, the installer also asks for the connection details used to build the tunnel command.

The installer creates four profiles using the `openai-codex` provider. The Developer runs Codex on assigned cards. The Reviewer checks the results. The Architect and Coordinator use the same project's workflow settings and Kanban board.

First choose the Hermes model that manages cards for the Developer profile. The next prompt selects the default model for the Codex agent that the Developer profile launches to carry out each coding job. To override it for one job, put a line such as `model: gpt-6.2-astra` in the card description.

Setup offers two separate Field Service options. Enable downstream updates to merge changes from the shared repository into this installation. Enable upstream publication to capture local workflow edits and explain them in draft PRs. Both default to off. Upstream PRs require Git push access to the shared repository and a signed-in `gh`. [Field Service setup](doc/PROJECT.md#maintain-the-installed-workflow)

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

The launcher prints the browser URL when the configured port is available to this installation. If you chose SSH access, it also prints the tunnel command to run on the machine with your browser. Leave the tunnel running while using the dashboard. The Files tab opens at the project workflow checkout. Dashboard startup errors are logged to `.hermes-local/cache/dashboard.log`.

Run the authentication commands printed by the installer from the project shell. The Hermes profiles share the installation's default Hermes login. If Hermes is logged out, sign in once with `hermes -p default auth add openai-codex --type oauth`. The Codex CLI that does the work on cards has its own session. Run `codex login` if its status reports that it is logged out. [Hermes profile authentication](https://hermes-agent.nousresearch.com/docs/user-guide/profiles)

The installer installs Hermes’s bundled `sdlc-review` skill for the reviewer and disables automatic card decomposition.

## 4. Optional GitHub setup

Install `gh` with `sudo apt install gh`. For operator GitHub work from your own shell, sign in with `gh auth login` and configure Git credentials with `gh auth setup-git`. The account needs access to the target GitHub repository and a writable head branch.

The installer seeds new worker sandbox policies with limited network access to GitHub, Cargo, and Gradle plugin hosts. Edit `.hermes-kanban-project-workflow/codex-sandbox.yaml` to allow another required host. Set its hostname to `"allow"` under `network.domains` and ensure `network.enabled` is true. The next worker launch reads those settings and translates them into a native Codex permission profile. The next schedule proxy run commits and pushes direct edits on the installation branch, or run `./update.sh` to synchronize immediately. [Project settings](doc/PROJECT.md#edit-project-settings) · [Codex permission profiles](https://learn.chatgpt.com/docs/permissions)

Use the optional App wizard during interactive setup to give all profiles a GitHub identity, including scheduled runs. You can register a new App in your browser, configure one you already own, or skip setup. Rerun `./install.sh init` from the installed template checkout to open the wizard later and keep or change the current settings. `update` and non-interactive installation skip the wizard. The wizard commits the public settings on the installation branch and pushes them if there is a remote. The settings file is `.hermes-kanban-project-workflow/github-app.yaml`. Give it the path to the PEM on the Hermes host, or defer the key until you need publication. [GitHub App setup](doc/GITHUB_APP.md)

To enable Architect Wiki reporting, enter the Wiki’s HTTPS clone URL and its branch during setup. In unattended setup, pass both options to the installed workflow’s installer.

```bash
.hermes-local/kanban-workflow/source/install.sh init --non-interactive --workflow-repo '' \
  --wiki-url https://github.com/example/service.wiki.git --wiki-branch master
```

Omit `--workflow-repo` when rerunning setup for an existing deployment. Setup remembers the Wiki destination and branch on this host and displays the exact command it adds to Architect’s allowlist. [Architect Wiki reporting](doc/GITHUB_APP.md#configure-architect-wiki-reporting)

## 5. Run a card

After authenticating, start the Hermes gateway with `hermes gateway run` from the project shell if it is stopped. The native **Kanban Schedule Proxy** wakes every five minutes and runs the jobs defined by the layered `cron.yaml` files. Use `hermes -p default cron list` to inspect the native schedule. [Project schedules](doc/PROJECT.md#run-scheduled-workflow-jobs)

Create a card in the dashboard or with `hermes kanban create` and assign it to the profile that will implement it. Give a clear goal and expected deliverable. Include the repository and branch for repository work and the PR URL when updating one. For longer tasks or operator sessions, set an appropriate card runtime limit.

Use the Scratch workspace for cards. From the CLI, pass `--workspace scratch`. Codex clones the source repositories it needs inside the card directory and reuses the checkouts on retry. Publish PRs and attach or link other deliverables before completion so Hermes can clean up the scratch directory.

Add a standalone line such as `model: gpt-6.2-astra` to the card description to select the Codex model for the next developer run. This line takes precedence over operator comments. With no description override, the latest standalone `model:` operator comment selects the model. An empty `model:` comment clears the comment override. If there is no override, or if Codex rejects it, the launcher uses the default chosen during installation. The card's built-in **Model** field controls Hermes.

```bash
hermes kanban comment CARD_ID 'model: gpt-6.2-astra' --author operator
```

To create a card from a GitHub issue, run `roles.py create` from the project shell. The card enters Triage. Reuse the same key if you run the command again for the same issue.

```bash
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/roles.py" create "Work on owner/repo issue #123" \
  --key "github-issue:owner/repo:123" --body "https://github.com/owner/repo/issues/123"
```

To verify a fresh installation, create a card that exercises the developer, Codex, and reviewer without needing GitHub access. Check that it reaches Done.

```bash
hermes kanban create "Verify Hermes Codex workflow" --assignee developer \
  --workspace scratch --max-runtime 5m \
  --body "Explain in one sentence why six times seven equals 42. The sentence is the deliverable. No repository or PR is needed."
hermes kanban list
```

On the Hermes host, run `./session.sh CARD_ID` from the installation directory, alongside `env.sh` and `update.sh`. Setup and updates install this launcher. It uses the bound board unless you pass `--board BOARD`. It connects to the live Codex session or resumes the saved thread after the worker stops. If Hermes has cleaned up the original workspace, the saved conversation opens read-only. After the operator disconnects and Codex is idle, Hermes hands the result to `reviewer`. Review approval completes the card.

Set `HERMES_WORKFLOW_PYTHON` if the session launcher should use a Python interpreter outside the installed workflow virtual environment. Existing cards with `./workflow/session.sh CARD_ID` can still use that command from the workflow checkout.
