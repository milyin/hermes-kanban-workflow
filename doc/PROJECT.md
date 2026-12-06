# Deploy a Hermes Kanban project

## Configure repositories

Keep the source repository and branch settings in `.hermes-kanban-project-workflow/repositories.yaml`. Add one entry for each GitHub repository that can receive PRs. Codex clones only the repositories the card needs into its scratch directory. A task without a code checkout can use the empty directory directly.

```yaml
operator: example-maintainer
repositories:
  example/service:
    base_branch: develop
    approvers: [example-maintainer]
    required_checks: [Service CI]
  example/client:
    source_url: upstream/client
    base_branch: integration
    final_branch: develop
    path: repos/client
```

- `base_branch` is the project's starting PR base. `final_branch` defaults to the base branch. Both are allowed PR targets.
- `source_url` can name a different GitHub repository to clone from. It defaults to the destination repository. A relative `path` can specify a checkout layout for tasks that need several repositories.
- `operator`, `approvers`, and `required_checks` express automated merge authority and required verification. Configure the GitHub App's repository access separately in `github-app.yaml`.
- Use the source repositories' usual `AGENTS.md` for build and repository instructions. Put project-wide goals and operating rules in the project workflow repository.

Cards can include their repository, PR, branch, and dependency details as part of the task. Before completing a scratch card, publish its PRs or save the deliverables as card attachments or durable links.

## Adapt the roles for this project

The installer places the **project workflow prompts** repository at `.hermes-kanban-project-workflow/` in the installation directory. The shared template lives beside it at `.hermes-kanban-workflow/`.

Setup checks for each shipped profile's `prompt.md` and for `codex-sandbox.yaml`. It commits any missing files together and pushes the commit if you chose a GitHub workflow repository. Existing files are preserved. For example, put the project's review criteria in `reviewer/prompt.md` and the Architect's project priorities in `architect/prompt.md`. Keep repository build instructions that apply to everyone in each source repository's usual `AGENTS.md`.

Edit and commit the project prompts to change the profiles' instructions. From the installation directory, inspect their history with `git -C .hermes-kanban-project-workflow log -p -- reviewer/prompt.md`. With a tracked GitHub branch, use `./update.sh --create-pr` to share local project workflow commits through a pull request.

Each role starts a fresh conversation for each scheduled pass or card run. It loads its committed `<profile>/prompt.md`, named facts from `<profile>/memory/<fact>.md`, and active escalation summaries from `<profile>/escalate/<fact>.md`. The matching `<fact>.log` records distinct occurrences. The tool creates these files when first needed.

Installed profiles get the shared `hermes-kanban-role:project-memory` skill for saving durable lessons and logging new occurrences of open problems. The nightly review updates memory and escalations in one commit per changed profile. It opens an escalation for a recurring problem that calls for operator action and removes the summary and log when there is evidence of resolution. Git retains the history. Inspect Coordinator escalations with `git -C .hermes-kanban-project-workflow log -p -- coordinator/escalate/`.

The base profiles, managed skills and card workflow belong to the template. The deployment makes its tracked source files and their directories read-only during normal use. The updater opens the checkout for Git operations and leaves conflicts editable for the operator. File modes protect against ordinary writes. Use the installation branch to review and publish changes to managed workflow files.

### Add a profile

Create the profile with `hermes profile create PROFILE` from the installation shell. Run `./update.sh` to install the shared workflow plugin in the new profile. Set its base instructions in Hermes and commit any project guidance in `PROFILE/prompt.md` in the project workflow repository. This prompt is optional. Assign cards to the profile in Hermes, or name it in a `cron.yaml` element. Add a nightly element with `mode: memory` to schedule its memory review.

Set `review_profile: PROFILE` in the project workflow's `board.yaml` to choose the default review destination for new cards. A card can specify a different reviewer, and rework can use the reviewer recorded on the card. The same file can set `model_override_comment_authors` to the list of Kanban comment authors whose model override comments the launcher should read.

### Edit project settings

Edit `codex-sandbox.yaml` or `github-app.yaml` at the root of the installed `.hermes-kanban-project-workflow/` checkout. Save the file to make the new settings available to Hermes. Commit the changes to record them in Git. From the project shell, you can also use `hermes -p default chat` and explicitly ask Hermes to update the relevant file and commit the edit. If you make changes in a separate clone, bring them into the installed checkout. Use `git -C .hermes-kanban-project-workflow pull --ff-only` from the installation directory when the workflow branch can fast-forward. Reconcile local commits in Git if the branches diverge.

New project sandbox policies allow workspace edits and limited outbound network access to GitHub, Cargo, and Gradle plugin hosts. The project file supports a read-only or writable workspace, network enablement, limited, full, or direct network mode, local socket binding, and hostname allow/deny rules. A project that needs to download a package can use these settings.

```yaml
version: 1
filesystem: workspace
network:
  enabled: true
  mode: limited
  allow_local_binding: false
  domains:
    registry.npmjs.org: allow
```

The developer launcher reads `codex-sandbox.yaml` when it starts a worker process. The operator session launcher also reads it when opening a saved thread. A running process keeps its current permissions. For a blocked card, save the edit before asking the Coordinator to unblock it. [Codex permission profiles](https://learn.chatgpt.com/docs/permissions)

For tasks that need direct networking, such as multicast tests, set `network.enabled: true` and `network.mode: direct`. Direct mode bypasses the network proxy while retaining the configured filesystem permissions. The setting applies to subsequent workers. [Codex network proxy](https://github.com/openai/codex/tree/main/codex-rs/network-proxy)

### Configure a GitHub App

Interactive `init` offers optional App setup, including when you rerun it on an existing installation. The wizard records the public App ID, slug and repository settings in the project workflow checkout’s local Git history. Provision the private key separately on each host. [GitHub App setup](GITHUB_APP.md)

## Initialize and check

From the shared workflow checkout, run the installer interactively or supply the workflow repository and branch.

```sh
./install.sh init --non-interactive --workflow-repo OWNER/PROMPTS --workflow-branch main
./install.sh check
cd ..
./env.sh
```

The board uses the slug set by `board` in the workflow checkout's `board.yaml`, with `default` as the default. Hermes assigns a managed scratch directory when a card starts. To create a Triage card through the workflow, run:

```sh
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/roles.py" \
  create 'Plan the next approved project increment' --key next-increment \
  --body 'Read the project plan and identify the next deliverable.'
```

Run `./session.sh CARD_ID` from the installation directory to attach to a live developer session or resume a saved thread. If Hermes cleaned up the card directory, the saved conversation opens read-only.

## Update managed files

From the installation root, run:

```sh
./update.sh
```

The updater captures local changes to managed workflow code, profile instructions, skill packages and role plugins on a `hermes-local/<installation-name>` branch in `.hermes-kanban-workflow/`. It fetches the original upstream branch, merges it into the installation branch and installs the resulting commit. The installation branch stays checked out so you can review and push its commits.

If `.hermes-kanban-project-workflow/` has a remote, the updater fetches its tracked branch and merges it into that checkout before refreshing Hermes. A workflow repository that uses local Git alone needs no fetch. Local commits, including prompts, memory and project settings, stay on the same local branch. Commit or stash any uncommitted project workflow edits before updating.

After a successful refresh, restart a running gateway with `hermes gateway restart` from the project shell once active runs finish.

Each `workflow/skills/<role>/` directory is installed as a complete Hermes skill under `.hermes-local/profiles/<role>/skills/hermes-kanban-<role>/`. Add scripts, references or assets inside the skill directory to carry them through the next update. The updater captures additions, edits and deletions within these packages.

Shared workflow code is installed under `.hermes-local/kanban-workflow/code/`. A new shared helper there maps to `workflow/code/` in the template. Existing modules keep their source paths, and previously issued commands can still use the corresponding paths under `.hermes-local/kanban-workflow/`. Keep credentials, job state and project memory in their runtime locations outside the managed packages. Generated Python bytecode stays local.

If the first upgrade reports uncaptured package files, rerun `./update.sh`. The updated template captures those files before refreshing the runtime.

If Git reports conflicts, the updater stops before refreshing the runtime. Use `git status` in the checkout named in the error to identify the conflicting files, resolve them, stage the resolutions and commit the merge. Then run `./update.sh` again from the installation directory.

Run `./update.sh --create-pr` from the installation directory to publish local changes after a successful refresh. Each repository with a diff gets its own PR against its tracked upstream branch. The template uses `hermes-local/<installation-name>` as its PR head. The project workflow pushes to `hermes-project/<installation-name>` and keeps its current checkout branch. The updater reuses and prints any open PR for the same head and base. It uses your Git credentials to push and requires a signed-in GitHub CLI (`gh`).

To review and publish the branch separately, use Git from the installation directory. The example uses the standard `origin` remote.

```sh
git -C .hermes-kanban-workflow branch --show-current
git -C .hermes-kanban-workflow push origin HEAD
```

`update` refreshes the installed workflow and distribution-owned role files. It preserves profile memory, local settings, credentials, and card history. Use `init` to create missing profiles.

On Hermes versions with `curator lock`, the installer locks the template skill `hermes-kanban-reviewer` in the Reviewer profile. Hermes keeps the skill readable while preventing agent edits and curator archival. The installer can refresh it and preserves its usage records. On older Hermes versions, installation completes with a message. Upgrade Hermes and rerun the installer to enable the locks.

### Switch an existing board to scratch cards

Before updating, copy any repository and branch rules the project still uses into the workflow checkout's `repositories.yaml` and commit them. For a board with a custom slug, set `board` in the same checkout's `board.yaml`. Stop the gateway and settle outstanding worktree cards. The updater converts queued worktree cards that have no checkout. If an unfinished card has a checkout, the update stops and lists the affected cards so you can finish or preserve their work first.

The refresh clears the board's project and default working directory settings. It leaves the old source checkout and historical card records on disk. If a completed worktree card needs more changes, continue its PR in a new scratch card. Start the gateway after the update completes.

## Run scheduled workflow jobs

Project initialization turns off the gateway's automatic Kanban dispatch so the Coordinator controls when cards dispatch. Set `kanban.max_spawn` in the installation's `.hermes-local/config.yaml` to cap the number of running workers per board. If you adopted a deployment with a running gateway, restart that gateway to load its new setting.

Run the first configured board prompt for a profile from the project shell. Replace `PROFILE` with its Hermes name, or pass `--prompt` with an explicit instruction.

```sh
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/roles.py" run PROFILE
```

Project setup registers **Kanban Schedule Proxy** in the default Hermes profile. It runs one script every five minutes. The system `workflow/code/cron.yaml` defines three jobs in the deployment's timezone.

| Job | Default schedule | Purpose |
| --- | --- | --- |
| `strategic` | 03:05 daily | The Architect sets priorities and records durable decisions in project memory. The default memory steps then review each shipped profile’s memory in sequence. |
| `tactical` | 00:05, 06:05, 12:05, 18:05 | The Architect turns project priorities into concrete Kanban cards. |
| `operational` | Every ten minutes | The Coordinator advances existing cards, resolves blockers, and escalates issues requiring the operator. |

An optional `.hermes-kanban-project-workflow/cron.yaml` overrides the system file. A job name identifies its schedule and element mapping. An element name identifies its profile, mode, and prompt list. Set only the fields you want to override. Use `prompts` to replace the inherited list or `append_prompts` to add files after it. Prompt paths are relative to the checkout layer that lists them. Use a new name to add a job or element, `null` or `{}` to remove an inherited entry, or `enabled: false` to pause it. `jobs: {}` clears the entire schedule. `elements: {}` clears every step of that job. Omit a mapping to inherit it.

The top-level `modes` mapping gives each mode its tool list. A project can add a mode with any name using lowercase letters, digits, underscores, and hyphens, starting with a letter. It can replace an inherited list by defining the same mode, remove one with `null` or `{}`, or clear them all with `modes: {}`. Use `toolset:kanban` for native board tools, `toolset:hermes_kanban_delivery` for card recovery and closeout, and `toolset:skills` with `hermes_project_memory` for project memory. Project guidance loads automatically. Hermes exposes other named groups through `toolset:NAME`. A mode with `[]` asks Hermes for an empty tool selection. Set `mode: null` or leave the mode unset for a new element to use the profile's default tool selection.

Cron runs default to `check_quota: false`. Set `check_quota: true` at the top level of the project `cron.yaml` to check the Codex allowance before each scheduled run. An element's explicit `check_quota` value takes precedence over that default. Set `quota_policy: paced` to pause until elapsed time catches up with usage. The default `exhaustion` pauses only when a quota window is exhausted. Set `quota_limit_id` to select an allowance other than `codex`. Their tools are selected by the configured mode.

```yaml
modes:
  review-notes: [toolset:skills, hermes_project_memory]
jobs:
  strategic:
    elements:
      coordinator-memory:
        mode: review-notes
  tactical:
    elements:
      cards:
        append_prompts: [cron-prompts/project-card-criteria.md]
```

Run `bash "$HERMES_HOME/scripts/hermes-kanban-proxy.sh" --check` from the project shell to show the effective schedule without starting agents. The proxy uses `HERMES_TIMEZONE`, then the default profile's configured timezone, then the host timezone. It records claimed runs locally to avoid launching the same slot twice. After downtime it can run the latest missed slot of an existing job once.

After authenticating, run `hermes gateway run` in the project shell and leave it running for unattended processing. To see the next run and job ID for each schedule, use:

```sh
hermes -p default cron list
```

Project updates register the proxy if it is missing. To suspend all project jobs, pause the native proxy. To change one job's cadence or pause it, edit its entry in the project `cron.yaml`.

## Verify template changes

Run the regression suites from the template checkout with Python from the workflow virtual environment, or another Python environment with `workflow/requirements.txt` installed. These commands create disposable Git checkouts. The second command also exercises registration and card inheritance using the installed Hermes CLI.

```bash
PYTHONPATH=workflow:scripts python3 -m unittest discover -s workflow/tests
TEST_HERMES_PROJECT_CLI=1 python3 -m unittest discover -s scripts/tests
```
