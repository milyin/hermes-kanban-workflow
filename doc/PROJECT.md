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

The installer places the **project workflow** repository at `.hermes-kanban-project-workflow/` in the installation directory. The shared workflow is installed inside `.hermes-local/`.

Setup checks for each shipped profile's `prompt.md` and for `codex-sandbox.yaml`. It commits any missing files together and pushes the commit if you chose a GitHub workflow repository. Existing files are preserved. For example, put the project's review criteria in `reviewer/prompt.md` and the Architect's project priorities in `architect/prompt.md`. Keep repository build instructions that apply to everyone in each source repository's usual `AGENTS.md`.

Each installation uses its own `hermes-project/<installation-id>` branch. The branch you selected in setup supplies its initial files. Memory and GitHub App tools push each commit to the installation branch when a remote is configured. The schedule proxy commits direct edits to Markdown, YAML, and escalation logs every five minutes and synchronizes the branch. Run `./update.sh` to synchronize immediately. A workflow with local Git keeps the same history on disk. Inspect a prompt’s history with `git -C .hermes-kanban-project-workflow log -p -- reviewer/prompt.md`.

Each role starts a fresh conversation for each scheduled pass or card run. It loads its committed `<profile>/prompt.md`, named facts from `<profile>/memory/<fact>.md`, and active escalation summaries from `<profile>/escalate/<fact>.md`. The matching `<fact>.log` records distinct occurrences. The tool creates these files when first needed.

Installed profiles get the shared `hermes-kanban-role:project-memory` skill for saving durable lessons and logging new occurrences of open problems. The nightly review updates memory and escalations in one commit per changed profile. It opens an escalation for a recurring problem that calls for operator action and removes the summary and log when there is evidence of resolution. Git retains the history. Inspect Coordinator escalations with `git -C .hermes-kanban-project-workflow log -p -- coordinator/escalate/`.

The installed base profiles, skills and workflow code are managed by Field Service. The source checkout under `.hermes-local/kanban-workflow/source/` records the revisions used for capture and merging.

### Add a profile

Create the profile with `hermes profile create PROFILE` from the installation shell. Rerun the installer to add the shared workflow plugin to the new profile. Set its base instructions in Hermes and commit any project guidance in `PROFILE/prompt.md` in the project workflow repository. This prompt is optional. Assign cards to the profile in Hermes, or name it in a `cron.yaml` element. Add a nightly element with `mode: memory` to schedule its memory review.

Set `review_profile: PROFILE` in the project workflow's `board.yaml` to choose the default review destination for new cards. Rework uses the reviewer recorded on the prior review request. Configure the model used by the named worker in its profile’s `worker.yaml`.

### Edit project settings

Edit `codex-sandbox.yaml` or `github-app.yaml` at the root of the installed `.hermes-kanban-project-workflow/` checkout. Save the file to make the new settings available to Hermes. The schedule proxy will commit and push the edit. From the project shell, you can also use `hermes -p default chat` and explicitly ask Hermes to update the relevant file and commit the edit. If you make changes in a separate clone, push them to the installation branch. The schedule proxy fast-forwards that branch when possible. Reconcile the histories in Git if both sides have new commits.

New project sandbox policies allow workspace edits and proxy outbound connections to approved GitHub, Cargo, and Gradle plugin hosts. The proxy uses `network.domains` to decide which hosts to allow. Reads and writes use the same host rules, including POST requests used by Git pushes and PR creation. Projects can disable networking or choose a read-only workspace separately. [Codex network settings](https://learn.chatgpt.com/docs/config-file/config-reference#named-permission-profiles)

In writable sessions, the runner grants write access to `.git` at the scratch workspace root. This keeps Codex from mounting an empty `.git` that some installers mistake for a Git checkout. An explicit `git init` can create a repository there.

```yaml
version: 1
filesystem: workspace
network:
  enabled: true
  direct: false
  allow_local_binding: true  # Optional; set false to deny local binding.
  domains:
    registry.npmjs.org: allow
```

If an existing `codex-sandbox.yaml` has a `network.mode` key, remove it before starting a worker with the updated workflow. The proxy uses `network.direct: false` by default. To keep direct networking, replace the old `mode: direct` entry with `direct: true`.

The developer launcher reads `codex-sandbox.yaml` when it starts a worker process. The operator session launcher also reads it when opening a saved thread. A running process keeps its current permissions. For a blocked card, save any required policy edits before asking the Coordinator to unblock it. [Codex permission profiles](https://learn.chatgpt.com/docs/permissions)

Network-enabled Codex workers can create and connect to Unix-domain sockets by default. In filtered mode, local TCP binding and access to a loopback test server are also enabled unless the project sets `allow_local_binding: false`. HTTP(S) hostname rules for external hosts still apply. Unix sockets are not restricted by those rules: run tests in isolation if reachable host sockets provide sensitive services. Network-disabled and inspection sessions do not gain these capabilities.

For tasks that need direct networking, such as multicast tests, set `network.enabled: true` and `network.direct: true`. Direct networking bypasses the proxy and its hostname rules. The filesystem profile still applies. [Codex network proxy](https://github.com/openai/codex/tree/main/codex-rs/network-proxy)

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

The board uses the slug set by `board` in the workflow checkout's `board.yaml`, with `default` as the default. Hermes assigns a managed scratch directory when a card starts. To queue an actionable card for the Developer through the workflow, run:

```sh
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/roles.py" \
  create 'Implement the approved project increment' --key next-increment \
  --body '## Worker links

- Issue: [Approved increment](https://github.com/owner/repo/issues/123)'
```

Run `./session.sh WORKER CARD_ID` from the installation directory to view a named worker’s transcript. Use `--take` to attach interactively or resume the worker’s saved thread. If the original scratch directory has been cleaned up, `--take` uses a separate operator workspace. Record scope decisions in the linked issue or PR and return the card to Ready after the discussion.

### Configure named workers

The Developer and Reviewer call the worker with their assigned profile name. Add `<profile>/worker.yaml` at the root of the project workflow checkout to set its agent, model, or project prompt. Each key is optional. The shipped adapter is `codex`, and the default model comes from installation. The workflow supplies the Developer or Reviewer prompt for the dispatched lane and appends the configured project prompt.

```yaml
agent: codex
model: gpt-6.2-sol
prompt: |
  Apply the repository’s integration test requirements before handing off changes.
```

Use the card’s Worker links section to point the worker at the current task. Put project-wide worker instructions in the worker preset and requirements for a single task in the linked issue or PR. [Card links and worker results](WORKFLOW.md#card-links-and-worker-results)

## Maintain the installed workflow

Setup asks whether to enable each Field Service direction. Both default to off. If either is enabled, setup installs the `field_service` profile. The schedule proxy runs maintenance every five minutes. Run `./update.sh` from the installation directory to run the enabled operations and synchronize the project branch immediately.

- **Upstream** captures edits to managed profile prompts, skill packages, plugins, and shared code. Field Service reviews the changes and writes a title and description. The script opens or updates a draft PR in `milyin/hermes-kanban-workflow` using the host’s Git and GitHub CLI credentials. Sign in with an account that can push a branch and open a PR on the repository.
- **Downstream** merges the upstream branch and local managed edits, then installs the result. If Git reports a conflict, Field Service tries to combine independent text edits. If changes overlap or Git cannot safely combine the files, Field Service leaves the active workflow in place and creates a Needs You card on the project board. Retries reuse that card for the same pair of commits. Restart the gateway after active runs finish if the refresh calls for it.

To change directions, rerun `.hermes-local/kanban-workflow/source/install.sh init` from the installation directory. Once the profile is installed, you can also set `upstream` and `downstream` to `true` or `false` in `.hermes-local/kanban-workflow/field-service.yaml`.

The decision card gives three ways to proceed. Reconcile the edits and retry `./update.sh`, add a rule in the project workflow prompt to retain selected local files, or turn off both Field Service directions. To retain local files for future merges, put their source paths or glob patterns in the front matter of `.hermes-kanban-project-workflow/field_service/prompt.md`.

```yaml
---
keep_local:
  - workflow/code/cron-prompts/flow.md
---
```

These files keep their local versions when upstream changes them. Field Service excludes the pinned differences from upstream PRs. Any prose after the closing `---` remains the project prompt for the profile. Run `./update.sh` to commit a direct edit to this file and retry the merge.

Shared workflow code is installed under `.hermes-local/kanban-workflow/code/`. Field Service captures changes there, including new shared helpers. Each installed managed skill is a complete directory under its Hermes profile. Add scripts, references, or assets inside the skill directory to carry them through updates. The capture excludes credentials, job state, project overrides, and generated bytecode.

To migrate an older installation with a separate shared workflow checkout, run the bootstrap again and select the existing installation directory. The bootstrap preserves the existing checkout history while moving it into the runtime. Future setup runs reuse the checkout. Field Service handles subsequent updates.

### Switch an existing board to scratch cards

Before updating, copy any repository and branch rules the project still uses into the workflow checkout's `repositories.yaml` and commit them. For a board with a custom slug, set `board` in the same checkout's `board.yaml`. Stop the gateway and settle outstanding worktree cards. The updater converts queued worktree cards that have no checkout. If an unfinished card has a checkout, the update stops and lists the affected cards so you can finish or preserve their work first.

The refresh clears the board's project and default working directory settings. It leaves the old source checkout and historical card records on disk. If a completed worktree card needs more changes, continue its PR in a new scratch card. Start the gateway after the update completes.

## Run scheduled workflow jobs

Install and update set `kanban.dispatch_in_gateway: true`, `kanban.review_dispatch: true`, and `kanban.auto_decompose: false` on the default profile. Run the default gateway for this deployment. Restart it after active runs settle so it starts the dispatcher with the updated settings. If the gateway environment overrides `HERMES_KANBAN_DISPATCH_IN_GATEWAY` to false, remove the override before starting it. Set `kanban.max_spawn` to limit spawns per board on each tick.

Use Hermes with native gateway dispatch, native review dispatch, and a separate automatic decomposition setting. Upgrade an incompatible runtime before installing or updating. Existing Triage cards stay parked. Before enabling dispatch, the updater converts legacy `NEEDS YOU:` escalations on every live board into native operator holds while preserving prerequisites and review routing. If a held card has an active run, the update names the board and card. Stop the gateway, let the run settle, and retry the update. Existing explicit blocks and unfinished prerequisites remain gates. Use the Coordinator for diagnosis and recovery of exceptions. Native dispatch guards also apply to evidence-only continuations. Native decomposition is available to operators outside the normal workflow.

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

If a board pass for a profile is already active, the schedule proxy logs the overlapping pass as skipped and continues with any remaining elements. The active pass keeps its private working directory through the role command and removes it during teardown before releasing the profile lock. A role error still causes the proxy to report failure.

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

## Configure command approvals

Keep project-specific instructions and any publication destination in the relevant profile prompt or scheduled job prompt in your project workflow repository. If Hermes requires approval for a command used by that prompt, add its exact text under the profile that runs it in `command-approvals.yaml` at the root of the project workflow repository.

```yaml
architect:
  - 'rsync -a ./reports/ docs.example.org:/srv/project-reports/'
```

Setup reads this file in both guided and unattended installs and displays the installed rules. Only use declarations from a project workflow repository you trust. Use exact command text without glob characters. Setup checks declarations with the installed Hermes launcher and rejects approval categories, aliases, URL userinfo, and text Hermes identifies as credentials before displaying any rules. Keep credentials in the project’s authentication configuration. Leave the file absent when no project commands need exceptions. Authentication and destination access are configured separately by the project.

After editing general command declarations, rerun `install.sh init`. Setup removes obsolete entries it added and preserves operator entries, including an identical entry that was already present when setup first saw the declaration.

### Unattended GitHub Wiki reporting on upgrade

Declare the literal Wiki push under each profile whose prompt uses it. Use the actual Wiki HTTPS URL and a fully qualified `refs/heads/` destination. Field Service does not infer a branch from the repository's default branch or grant an approval from a declaration alone.

```yaml
architect:
  - 'git push -- https://github.com/example/project.wiki.git HEAD:refs/heads/master'
```

`./update.sh` reports missing local approvals, profiles and GitHub App configuration for declared Wiki pushes. The updater also checks committed profile prompts and enabled prompts in the effective project schedule. If a prompt or declaration uses a short branch name, the updater prints the branch-qualified replacement. Update the publishing prompt and declare the exact replacement before opting in. Existing local allowlist entries are preserved. Run `./update.sh --check-wiki-reporting` to request a diagnostic when the destination is unknown. To authorize this exact push on the deployment during an update, run:

```sh
./update.sh --approve-wiki-push https://github.com/example/project.wiki.git refs/heads/master
```

Field Service verifies the saved local allowlist and remembers the exact rule so later updates can apply it to newly installed profiles that declare it. Other destinations, branch spellings, and commands require separate authorization. A manually added rule is recognized on its current profile. Use the explicit opt-in to authorize reconciliation on future profiles. If you remove a rule from a profile, routine updates respect that removal even when setup applied the rule before the profile’s first update. Rerun the explicit opt-in to authorize a missing rule again, including after an interrupted allowlist write. Local approval and the local GitHub App configuration check do not verify remote Wiki write access.

## Verify template changes

Run the regression suites from the template checkout with Python from the workflow virtual environment, or another Python environment with `workflow/requirements.txt` installed. These commands create disposable Git checkouts. The second command also exercises registration and card inheritance using the installed Hermes CLI.

```bash
PYTHONPATH=workflow:scripts python3 -m unittest discover -s workflow/tests
TEST_HERMES_PROJECT_CLI=1 python3 -m unittest discover -s scripts/tests
```

To exercise the native approval guard, put a provisioned Hermes CLI on `PATH` and run the focused suite with the workflow Python. The fixture starts with a credential-free home and disables lazy plugin provisioning in its disposable profiles so background installers cannot outlive the test. Hermes still writes the allowlist and evaluates the commands through its native CLI.

```bash
TEST_HERMES_APPROVALS_CLI=1 PYTHONPATH=workflow:scripts \
  python3 -m unittest discover -s workflow/tests -p test_command_approvals.py -v
```
