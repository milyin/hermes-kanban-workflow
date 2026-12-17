# Hermes Kanban Workflow setup

The installer creates a local Hermes instance and installs the shared workflow inside `.hermes-local/`. The Git repository in `.hermes-kanban-project-workflow/` holds project prompts, memory, and settings, including the Git repositories and branches used by cards. Hermes creates a scratch directory for each card. [Project deployment guide](doc/PROJECT.md)

Install the [prerequisites](#1-prerequisites) first. The workflow installer requires Hermes and Codex to already be available on `PATH`. For guided project setup, run it in an interactive terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/milyin/hermes-kanban-workflow/main/bootstrap.sh | bash
```

Enter an absolute path or a path relative to the directory where you started the installer. For example, from `~/HERMES_DEV`, entering `HERMES_KANBAN_PREBINDGEN` installs the local Hermes instance in `~/HERMES_DEV/HERMES_KANBAN_PREBINDGEN/.hermes-local/`. Choose a dedicated directory for each installation. The installer refuses the home directory itself. The project workflow repository sits beside `.hermes-local/`. To reopen the wizard from the installation directory, run `.hermes-local/kanban-workflow/source/install.sh init`.

Type a listed choice, or press Enter to use the default shown in brackets. If an answer is invalid or cannot be decoded, setup explains the problem and asks again at the same prompt. Set `NO_COLOR=1` for plain output.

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

The official Hermes Agent installer's `--non-interactive` option skips its interactive setup. The project bootstrap below uses the already installed Hermes and Codex executables to initialize a project. [Hermes installer source](https://github.com/NousResearch/hermes-agent/blob/main/scripts/install.sh)

Open a new terminal after installing Hermes so the shell loads its updated `PATH`, then run `hermes --version` before retrying the workflow installer. On WSL, install Hermes inside the Linux distribution where you run the workflow.

If setup reports missing Python venv support, install `python3-venv` even if `python3 -m pip --version` succeeds. The workflow creates its own virtual environment, which also needs `ensurepip`. For a non-default Python, use the matching venv package (for example, `python3.10-venv` for Python 3.10) or a Python distribution with `ensurepip`. After fixing the prerequisites, use the printed resume command to keep your selected directory and project workflow repository.

## Initialize without a terminal

Choose a dedicated destination and pass an empty `--workflow-repo` for local Git. From a downloaded copy, run this with stdin closed if desired.

```bash
bash bootstrap.sh --non-interactive --parent "/path/to/project" --workflow-repo '' </dev/null
```

The public bootstrap also accepts these flags when streamed with `curl` and `bash` as above. It needs access to the shared template and runtime dependencies. The local Git option commits the project workflow defaults locally. To authorize unattended publication of the installation branch, pass its GitHub policy repository with `--workflow-repo` and arrange Git read and push access before running setup. `--workflow-branch` defaults to `main`. A fresh unattended project uses the default models and CLI-only dashboard settings and skips the App wizard. Field Service directions start off. Use `--enable-field-service-upstream` or `--enable-field-service-downstream` to opt in to either direction independently.

Setup names the shared template checkout, the project workflow checkout, the Hermes runtime dependencies, and the workflow Python environment as it prepares them. For more detail, pass `--verbose` to bootstrap (`curl ... | bash -s -- --verbose`) or run the retained checkout's `install.sh init --verbose`. This shows subprocess exit status and output volume, plus recognized installer activity. Failures report the stage and an actionable cause. Both modes keep raw Git and package output out of the transcript.

On success, the installer prints **Project initialized** and reports Hermes and Codex model readiness as **unverified**. The project files are ready for the separate sign-in steps below.

## Resume interrupted initialization

Fix the reported problem, then copy the resume command printed by the installer. It runs the shared workflow installer from the original directory, even if `env.sh` and the other launchers are still missing. Keep both checkouts. If bootstrap stopped before downloading the shared workflow, repeat your original bootstrap command with the same destination.

Before the project workflow is bound, the command keeps the repository and starting branch you already selected. An unattended retry needs `--non-interactive` and the original `--workflow-repo` value, including `''` for local Git. Once the binding is saved, omit both `--workflow-repo` and `--workflow-branch`. For example, an unattended retry of a bound installation can run with stdin closed.

```bash
cd -- "/path/to/project" && bash .hermes-local/kanban-workflow/source/install.sh init --non-interactive </dev/null
```

Resuming a pending setup reuses saved Field Service settings and any locally imported GitHub App key. If a named worker failed preflight, repair the reported problem and reenter the unsaved worker choices when prompted. A saved key and a synchronized Git branch do not verify GitHub App publication or model access. The pending marker stays in place until setup succeeds.

When setup prints **Project initialized**, run `bash .hermes-local/kanban-workflow/source/install.sh check` from the installation directory to check the local installation. Retry any sign-in failures separately from the project shell.

## 2. Choose the project workflow repository

At the project workflow policy repository prompt, press Enter to start with local Git, or enter a GitHub `owner/repo` name or credential-free clone URL. This checkout holds the policy, prompts, and memory for the installation. The shared Hermes Kanban source comes from `milyin/hermes-kanban-workflow`. Cards use their own checkouts of the code repositories and target branches you specify in the policy checkout's `repositories.yaml`. Keep code-specific instructions in each code repository's `AGENTS.md`. [Repository settings](doc/PROJECT.md#configure-repositories)

The policy starting branch defaults to `main`. If it is missing, setup starts the local branch from the remote's default branch when available. Setup shows the policy repository, starting branch, and `hermes-project/<installation-id>` branch before publishing. It commits missing policy defaults on the installation branch. For a GitHub policy repository, answer **yes** to allow setup to synchronize and push pending commits on that branch, including any public App settings you save later in the wizard. Press Enter or answer **no** to cancel before publishing. The local checkout may already have been cloned. A guided rerun uses its existing binding when present and asks before syncing a remote again.

The initial clone and project branch sync use the Git credentials already configured for bootstrap. Set up Git read access and permission to push the installation branch before choosing GitHub. The optional deployment App supplies an identity for later managed GitHub commands. With local Git, setup makes no project push.

Choose **local** if the browser runs on the Hermes host, or **ssh** if the browser connects through a tunnel from another machine. The dashboard binds to loopback in both modes. For SSH access, the installer also asks for the connection details used to build the tunnel command. Enter a free port on the Hermes host to have `./env.sh` start the dashboard. On a fresh setup, pressing Enter at the port prompt leaves the dashboard off. On a rerun, Enter keeps a saved port and `off` clears it. Give each installation its own port to run dashboards in parallel. Setup saves these settings in `.hermes-local/dashboard.env`.

Hermes resolves each profile's model through the provider configured in Hermes. Setup uses `openai-codex` for new workflow profiles and keeps existing provider and model selections. If an existing profile uses another provider, model availability and sign-in depend on that provider.

For card work and review, the assigned Hermes profile calls an external worker using its same-named preset. For example, the `developer` profile uses `developer/worker.yaml` in the project policy checkout. Codex CLI (`codex`, the default) and GitHub Copilot CLI (`copilot`) have their own model settings and sign-in. Their sessions are linked to the board, card, and worker. [View or take over a worker session](#view-or-take-over-a-worker-session)

Review the proposed Hermes models and effective worker models. Press Enter to keep them in one step, or choose **customize** to select models for new Hermes profiles and, during initial setup, the deployment-wide Codex model and CLI and model for new Developer and Reviewer presets. A blank Codex worker model inherits the deployment default. A blank Copilot worker model uses Copilot's `auto`. Setup keeps existing profile model settings and worker presets. After installation, use `./setup.sh worker` to change a worker preset. [Configure named workers](doc/PROJECT.md#configure-named-workers)

Setup offers two independent Field Service options. Both start off, and reruns default to the saved choices.

- **Publish upstream.** Capture shareable local workflow changes and open or update a draft PR for independent review in `milyin/hermes-kanban-workflow`. The deployment App needs repository access and write grants for Contents and Pull requests. Changes to `.github/workflows/` also require Workflows write. Pending policy commits published by upstream maintenance require Contents write on the policy repository. Publication stops before pushing if an applicable grant is missing.
- **Install downstream.** Stage the update on current shared upstream and replay local changes. If required local behavior verification is missing or fails, Field Service saves the snapshot, reports an incident, and leaves the installed version intact. [Field Service setup](doc/PROJECT.md#maintain-the-installed-workflow)

The installer prepares the runtime, creates the workflow virtual environment, and installs the profiles. Settings, credentials and Kanban data live in the installation directory’s `.hermes-local/`.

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

From the Kanban board, select **Workflow** to inspect default card routing, enabled scheduled roles, and the paths of their core and project prompts. Reload the tab after changing the project configuration or committing project prompts.

Use the project shell to check each login and sign in if needed.

- **Hermes profiles.** For profiles using `openai-codex`, check the shared Hermes login with `hermes -p default auth status openai-codex`. If signed out, run `hermes -p default auth add openai-codex --type oauth`, then open the displayed URL, sign in and enter the device code. For other providers, follow their Hermes credential setup. [Hermes credential commands](https://hermesagent.com/docs/user-guide/features/credential-pools) · [Hermes profile authentication](https://hermes-agent.nousresearch.com/docs/user-guide/profiles)
- **Codex CLI.** Run `codex login status`. For subscription access, run `codex login` and complete browser sign-in, or use `codex login --device-auth` when device-code sign-in is permitted and complete the browser step on another device. For API access, provision a key explicitly and pipe it to `codex login --with-api-key`, or supply it as `CODEX_API_KEY` to the individual `codex exec` invocation. The project shell sets `CODEX_HOME` to the project's `.hermes-local/codex` directory. [Codex authentication](https://learn.chatgpt.com/docs/auth?surface=cli) · [Non-interactive Codex](https://learn.chatgpt.com/docs/non-interactive-mode)

To verify model readiness, run a test prompt in each CLI after signing in. For independent credential tests in a disposable project, test the Hermes OAuth login before provisioning the separate Codex CLI login.

The installer installs Hermes’s bundled `sdlc-review` skill for the reviewer and disables automatic card decomposition.

## 4. Optional GitHub setup

Install `gh` with `sudo apt install gh`. For operator GitHub work from your own shell, sign in with `gh auth login` and configure Git credentials with `gh auth setup-git`. The account needs access to the target GitHub repository and a writable head branch.

During guided setup, select Copilot when customizing the named workers. If setup asks for a token, [generate a fine-grained personal access token](https://github.com/settings/personal-access-tokens/new) from your Copilot-enabled GitHub account. Select your personal account as resource owner and grant **Copilot Requests** under **Account permissions**. Paste the generated value into the hidden prompt. Setup saves it in `.hermes-local/kanban-workflow/credentials/copilot-token` outside Git. If your secret manager provisions credentials, it can write the token to that file or supply the generated value as `COPILOT_GITHUB_TOKEN` to setup and the worker gateway. [Set up managed Copilot](doc/PROJECT.md#set-up-managed-copilot) · [GitHub token instructions](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli#authenticating-with-environment-variables)

If the managed check reports a missing credential or policy, fix the prerequisite and choose `recheck`. Choose `defer` to finish the rest of the installation and leave all selected preset changes pending. Rerun the printed `init` command to resume. To refresh older presets, run the worker setup command after provisioning the native sandbox. [Update older Copilot presets](doc/PROJECT.md#update-older-copilot-presets)

To select a profile explicitly, pass `--copilot-worker PROFILE` to bootstrap or to the retained installer's `init` command. The flag is repeatable and selects Copilot's default model, `auto`, for each named profile. Omit the flag when resuming deferred choices. For unattended bootstrap, supply `--parent DIRECTORY --non-interactive` and your chosen repository options. An unsuccessful managed check stops unattended setup before it saves any of the chosen worker presets. [Set up managed Copilot](doc/PROJECT.md#set-up-managed-copilot)

The installer seeds new worker sandbox policies with limited network access to GitHub, Cargo, and Gradle plugin hosts. Edit `.hermes-kanban-project-workflow/codex-sandbox.yaml` to allow another required host. Set its hostname to `"allow"` under `network.domains` and ensure `network.enabled` is true. The next worker launch reads those settings and translates them into a native Codex permission profile. The next schedule proxy run commits and pushes direct edits on the installation branch, or run `./update.sh` to synchronize immediately. [Project settings](doc/PROJECT.md#edit-project-settings) · [Codex permission profiles](https://learn.chatgpt.com/docs/permissions)

Guided and unattended init validate the existing `codex-sandbox.yaml` shared by managed Codex and Copilot workers before preparing the installation branch. An invalid policy stops setup before it writes to the remote, even after you approve publication. For example, if init reports a missing `network.domains` or an unsupported `network.mode` and the workers need no outbound access, use this `network` block and keep your existing `version` and `filesystem` settings.

```yaml
network:
  enabled: false
  direct: false
  allow_local_binding: false
  domains: {}
```

Review the repair in your project checkout and rerun the same init command. Keep any host rules the project requires when repairing a policy that intentionally permits network access.

Use the optional App wizard during interactive setup to give all profiles a managed GitHub identity, including scheduled runs. Register or configure an App, import a host PEM for saved settings, or skip to keep the current setup. Skipping without an App or deferring the key leaves App-authenticated publication unavailable, including Field Service upstream drafts. Local Kanban work can continue. Rerun `./install.sh init` from the installed template checkout to supply the key later. `update` and non-interactive installation skip the wizard. The wizard commits public settings in `.hermes-kanban-project-workflow/github-app.yaml` and synchronizes them on the policy installation branch using bootstrap Git access. The PEM stays on the Hermes host. [GitHub App setup](doc/GITHUB_APP.md)

If a project prompt or scheduled job needs a terminal command that Hermes gates, declare the command in the project workflow repository. Guided and unattended setup apply the declared rules to the selected profiles. See [Project command approvals](doc/PROJECT.md#configure-command-approvals).

## 5. Run a card

After authenticating, run `./setup.sh service enable` from the installation directory to start this project's gateway as a systemd user service. Check the first successful tick with `./setup.sh service status`. The native **Kanban Schedule Proxy** wakes every five minutes and runs the jobs defined by the layered `cron.yaml` files. Use `hermes -p default cron list` to inspect the native schedule. [Project schedules and service requirements](doc/PROJECT.md#run-scheduled-workflow-jobs)

Record the goal, deliverable, and target branch in the linked issue or PR before filing a card. Put the named URLs in the card’s Worker links section. For longer tasks or operator sessions, set an appropriate card runtime limit. [Card links and worker results](doc/WORKFLOW.md#card-links-and-worker-results)

Use the Scratch workspace for cards. From the CLI, pass `--workspace scratch`. Codex clones the source repositories it needs inside the card directory and reuses the checkouts on retry. Publish PRs and link other deliverables from the issue or Wiki before completion so Hermes can clean up the scratch directory.

To create a card from a GitHub issue, run `roles.py create` from the project shell. The card enters the native Developer queue and waits for any unfinished prerequisites. Reuse the same key if you run the command again for the same issue.

```bash
card_body=$(cat <<'EOF'
## Worker links

\`\`\`json
{"issues":["https://github.com/owner/repo/issues/123"]}
\`\`\`
EOF
)
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/roles.py" create "Work on owner/repo issue #123" \
  --key "github-issue:owner/repo:123" --body "$card_body"
```

To verify a fresh installation, use a disposable issue with a small deliverable. File its Scratch card with the workflow command above. Check that the gateway claims it for the Developer, the Developer records the result in the linked issue or draft, the Reviewer verifies it, and the card reaches Done with the Developer assigned.

### View or take over a worker session

On the Hermes host, run `./session.sh WORKER CARD_ID` from the installation directory, alongside `env.sh` and `update.sh`. Use the profile’s worker name, such as `developer` or `reviewer`. The command uses the bound board unless you pass `--board BOARD`.

For Codex, the command displays a live or saved transcript. Use `--take` to join a live session that accepts operator attachment or resume an eligible saved thread. Archived threads are view-only.

For Copilot, the command displays the final response of the latest dispatch when one is available. Pass `--take` from an interactive terminal to resume a saved conversation on an active card after its dispatch ends. The card goes on operator hold before the session opens, and the card lease prevents another worker or operator from starting until the terminal exits or disconnects. After the dialogue, record decisions in the linked issue or PR and requeue the card. The existing handoff lane determines whether work or review resumes.

Copilot retains one private conversation event log per board, card, and worker. The next Copilot dispatch replaces it and a switch to Codex clears it. Use `./session.sh WORKER CARD_ID --forget-copilot` to delete it early. The final response remains available in the default view. Existing dispatches from before this feature have no resumable Copilot history. Takeover requires the original workspace on a filesystem that reports directory creation time, along with a matching worker policy. Session sync is off.

Set `HERMES_WORKFLOW_PYTHON` if the session launcher should use a Python interpreter outside the installed workflow virtual environment.

## 6. Uninstall and reinstall a project workflow

Use the installer from this project's retained source checkout. If its `install.sh --help` does not list `uninstall`, update the workflow first. For an older, interrupted setup, finish setup with a release that supports `uninstall` before using this procedure.

Wait for this project's active cards and scheduled jobs to finish. Close its project shells and Codex sessions. Uninstall stops and removes the registered project gateway service, and the dashboard launched by the project shell stops when it sees the uninstall marker. Stop any gateway or dashboard started directly through native Hermes in the terminal or service that launched it. Verify that manually stopped processes belong to this project's `.hermes-local/`.

From the project directory, run:

```bash
bash .hermes-local/kanban-workflow/source/install.sh uninstall
```

The command removes the project's unchanged generated root launchers and known installer-owned runtime links. It prints each removal and any occupied launcher it leaves behind. Run it again safely if setup or uninstall was interrupted. The local inactive marker keeps the installed workflow entry points, schedule proxy, and role plugin inactive. Uninstall sets the project’s native `kanban.dispatch_in_gateway` to `false` so restarting its Hermes gateway cannot dispatch cards. It records the previous setting for reinstall. Native schedules, review settings, and profile settings stay on disk.

The project directory, source checkout, and `.hermes-kanban-project-workflow/` remain. So do runtime code and dependencies, native profiles, configuration, Codex and Hermes credentials, board databases, attachments, workspaces, card logs, and unknown or edited files. Other Hermes and Codex installations are outside this operation. Keep the retained paths if you want to reinstall with the same data.

```bash
bash .hermes-local/kanban-workflow/source/install.sh init
bash .hermes-local/kanban-workflow/source/install.sh check
```

For a completed setup, `init` restores missing workflow entry points and reuses the retained runtime and settings. It restores the previous native gateway dispatch setting, including an explicit `false` or the Hermes default when the key was absent. If a retained file blocks a required runtime link, preserve it somewhere else in the project before retrying. An interrupted first setup resumes the guided installation and needs the prerequisites in section 1. Start the project's gateway and dashboard again when ready.

`check` inspects the installed runtime, project binding, and board without a model call. To verify signed-in Hermes, Codex, and reviewer execution, run the live smoke card in section 5 separately.

To reproduce the offline uninstall and reinstall regression checks from a source checkout, run `python3 -m unittest discover -s scripts/tests -p test_uninstall.py -v`.
