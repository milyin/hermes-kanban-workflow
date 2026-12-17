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
- `operator`, `approvers`, and `required_checks` express automated merge authority and required verification. Manage the App's repository access in its GitHub installation settings.
- Use the source repositories' usual `AGENTS.md` for build and repository instructions. Put project-wide goals and operating rules in the project workflow repository.

Cards can include their repository, PR, branch, and dependency details as part of the task. Before completing a scratch card, publish its PRs or save the deliverables as card attachments or durable links.

## Adapt the roles for this project

The installer places the **project workflow** repository at `.hermes-kanban-project-workflow/` in the installation directory. The shared workflow is installed inside `.hermes-local/`.

Setup checks for each shipped profile's `prompt.md` and for `codex-sandbox.yaml`. It commits any missing files together and pushes the commit if you chose a GitHub workflow repository. Existing files are preserved. For example, put the project's review criteria in `reviewer/prompt.md` and the Architect's project priorities in `architect/prompt.md`. Keep repository build instructions that apply to everyone in each source repository's usual `AGENTS.md`.

Each installation uses its own `hermes-project/<installation-id>` branch. The branch you selected in setup supplies its initial files. Memory and GitHub App tools push each commit to the installation branch when a remote is configured. The schedule proxy commits direct edits to Markdown, YAML, and escalation logs every five minutes and synchronizes the branch. Run `./workflow update` to synchronize immediately. A workflow with local Git keeps the same history on disk. Inspect a prompt’s history with `git -C .hermes-kanban-project-workflow log -p -- reviewer/prompt.md`.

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

### Use Workflow Settings

Open **Workflow → Settings** in the installed dashboard. The inventory labels each source by root.
**Project** is the checkout identified by `.hermes-local/kanban-workflow/workprompts-root`.
**Runtime** is the deployment's `.hermes-local` directory. **Installed code** is
`.hermes-local/kanban-workflow/code`. The table shows which layer supplies the current value,
what it controls, and how to apply changes. Shell overrides can change the dashboard's launch
settings. The inventory shows the saved `HERMES_DASHBOARD_AUTOSTART` state and marks launch
environment overrides unknown. Autostart defaults to on when a port is configured. Run
`printenv HERMES_DASHBOARD_AUTOSTART` in the launching shell before it loads the saved settings
to check for an override. The value `0` disables autostart.

- **Default review profile** changes `review_profile` in the working `board.yaml`. Choose an
  installed profile for new review requests. **Restore inherited review profile** removes that
  key so the installed default applies. Existing requests keep their recorded reviewer.
- **Profiles** offers a model override for Codex-backed named workers. Save sets the model in
  the working `PROFILE/worker.yaml`. **Restore inherited model** clears that key, so new
  dispatches use the installed Codex model. For agent selection, Copilot preflight, and
  execution mode, use [Configure named workers](#configure-named-workers).
- **Commit project prompt** saves a complete replacement for `PROFILE/prompt.md` in a local
  Git commit. The profile section shows the committed revision and redacts prompt text. A
  dirty or staged version of that path needs to be resolved on the host first. To inspect or
  recover a previous prompt, run `git show COMMIT:PROFILE/prompt.md` in the project checkout.
  Paste that version as the replacement, or restore and commit the file on the host. A
  profile with no committed prompt uses its other instruction sources. To return to that
  state, remove the file and commit the deletion on the host.

Routing and model changes take effect from the working files. The Settings request itself
does not commit those YAML edits. Normal project synchronization can commit and push them
later. Prompt edits take effect from the committed revision. Push from the host if the
project needs the commit remotely before normal synchronization. Reload after a conflict,
then check the current source before trying again. Already running turns keep the settings
and instructions loaded when they started.

Setup and upgrade inputs are grouped alongside the runtime readers they affect.

| Sources | Readers and how they apply |
| --- | --- |
| `dashboard.env`, launch variables, deployment binding and profile configuration | Installer, shell launcher, and native Hermes. Apply port or access changes by restarting the dashboard. Apply gateway or profile environment changes after active turns finish. |
| `board.yaml`, shipped board defaults, native `kanban.*` options | Setup and upgrade prepare board bindings and reconcile native dispatch. The role and worker readers resolve routing and legacy comment model authorization at runtime. |
| `repositories.yaml`, `github-app.yaml`, `scratch-credentials.yaml`, host credential files | Setup checks configuration. Checkout, release, and publication read project rules and credentials. The inventory reports App configuration and local PEM presence separately. Use the host and GitHub administrator steps for key validation and grants. |
| Workflow host environment `HERMES_INSTALLATION_NAME` | Publishers use this value for the attribution line and fall back to the system hostname when it is unset or blank. The dashboard marks the publisher's environment override unknown. Export the name in the publishing shell or set it in the gateway service environment, then relaunch the affected processes after active turns finish. |
| `codex-sandbox.yaml`, named worker files, `default-codex-model`, managed Copilot settings | Worker dispatch and resumed sessions resolve worker defaults and the applicable permission policy. Review live card overrides in **Cards**. |
| `command-approvals.yaml`, native profile allowlists, local approval records, `upgrade-prerequisites.yaml` | Setup and upgrade compare declarations, consent, native rules, and executables. The inventory reports native entry counts and declared-command coverage by profile. Check the exact native entries from the host and use the terminal command in the inventory for an approved opt-in. |
| Field Service directions and installed upstream binding | Setup and template update read local publication and refresh settings. Follow the terminal steps under [Maintain the installed workflow](#maintain-the-installed-workflow). |
| `SOUL.md`, committed project prompt, named worker prompt, shared worker prompts | Native profile, project workprompt resolver, and named worker dispatch load their respective instruction sources. Inspect contents on the host. |

The inventory groups native Hermes options and credential sources. It redacts prompt contents,
credentials, repository identities, approval lists, and private configuration values. Deployment
and session receipts, logs, project memory, and card data are runtime records. The per-card
controls are in **Cards**. Workflow schedule settings are in **Cron**.

### Configure workers for an active card

Open **Workflow → Cards** in the workspace dashboard. Filter the active board by status,
assignee, or **Needs you**, or search by title or card ID. Each card shows its named links
and current block reason. Save Developer and Reviewer overrides independently. Blank model and
effort fields keep the selected worker's defaults. Changes apply when the next worker starts. Reopening a stopped Codex thread also reads the current Unsafe setting for that role.

Profiles can use `roles.py --profile PROFILE alert CARD_ID "ROUTING REQUEST"` with the installed workflow Python to flag an existing project card for the Coordinator. The alert is recorded on the card as `COORDINATOR ATTENTION:`. The Coordinator reads pending alerts with `roles.py attention` and acknowledges an alert with `roles.py acknowledge-attention CARD_ID EVENT_ID` after recording how it was handled. These operations leave the card's lane in place. The Coordinator uses the existing `NEEDS YOU:` escalation for confirmed operator action.

Use **Relaunch** after resolving a card's blocker. A blocked or scheduled card follows Hermes'
native Ready-drop behavior. It can return to Review or wait in Todo for its parents. A Todo or
Triage card can move to Ready once its parents have finished.

Unsafe mode is a separate opt-in for each role and requires confirmation when saved.
It gives that worker access as the Hermes host user, including host files and the inherited
environment. For Copilot, the card's Unsafe option takes precedence over the profile's host
mode. Copilot still respects administrator device policies that require its sandbox.

### Manage Cron in the dashboard

Open **Workflow → Cron**. On Hermes versions that require plugin opt-in, enable
`hermes-kanban-workflow` in the dashboard's Plugins page and reload Workflow.
Each job shows its five-field schedule and whether that
schedule is inherited or set by the project. The page shows the time zone used by
the proxy, the effective profile and mode, and prompt paths in execution order.
Use the paths at the top of the page to find the installed defaults and the
project's `cron.yaml`.

Use **Edit job** to override cadence or enablement. Use **Edit** or **Add element**
to configure a profile, mode, enablement, and project prompt paths. Fields set to
inherit use the lower-level value. Enter prompt paths relative to the project
workflow checkout, one per line. A replacement discards inherited prompts and
their additions. Open the saved file to commit or share the changes through your
normal project workflow.

Disabling an element keeps its configuration. **Restore** enables a disabled
element with its existing settings or brings back a removed inherited element
with its defaults. Removing a project-only element deletes its entry. Disabling a
job stops all its elements until you enable the job again. Jobs removed by a
project-wide override can be restored by editing the project file with `setup.sh cron edit`.

Dashboard edits are validated before they are saved and apply the next time the
proxy reads the schedule. Reload after a stale-edit refusal. Use **Run once** and
confirm to run one enabled element through its normal profile and tools. The
dashboard reports completion, failure, or refusal. The one-off leaves scheduled
slots, native pause state, and card holds in place. The proxy uses its usual
cadence after the run. The deployment gateway's logs provide details on failures.

### Configure a GitHub App

Interactive `init` offers optional App setup, including when you rerun it on an existing installation. The wizard records the public App ID and slug in the project workflow checkout's Git history. Set repository access in the App's GitHub installation settings and provision the private key on each host. [GitHub App setup](GITHUB_APP.md)

## Initialize and check

From the shared workflow checkout, run the installer interactively or supply the workflow repository and branch.

```sh
./scripts/workflow install init --non-interactive --workflow-repo OWNER/PROMPTS --workflow-branch main
./scripts/workflow install check
cd ../../..
./workflow shell
```

The board uses the slug set by `board` in the workflow checkout's `board.yaml`, with `default` as the default. Hermes assigns a managed scratch directory when a card starts. To queue an actionable card for the Developer through the workflow, run:

```sh
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/roles.py" \
  create 'Implement the approved project increment' --key next-increment \
  --body '## Worker links

- Issue: [Approved increment](https://github.com/owner/repo/issues/123)'
```

Run `./workflow worker view WORKER CARD_ID` from the installation directory to view a named worker’s transcript. Run `./workflow worker take WORKER CARD_ID` to attach interactively or resume the worker’s saved thread with the current project and card permissions. A cleaned-up Codex scratch directory is recreated empty when its original path can be verified. For archived threads, use transcript viewing. Record scope decisions in the linked issue or PR and return the card to Ready after the discussion.

### Configure named workers

The Developer and Reviewer call the worker with their assigned profile name. The optional
`<profile>/worker.yaml` in the project workflow checkout sets its CLI, model, effort and project
prompt. A blank worker model inherits the installed Codex model or Copilot Auto, depending on
the selected CLI. A blank effort lets the CLI resolve its default. Explicit card settings take
precedence over the named preset for the same CLI.

```yaml
agent: codex
model: gpt-6.2-sol
effort: high
prompt: |
  Apply the repository’s integration test requirements before handing off changes.
```

Choose **customize** during guided setup to set the model and effort together. The **keep** path
uses the proposed defaults. On an existing installation, use `./workflow setup worker PROFILE --choose`.
Use the displayed `#` choices or enter exact values manually. Press Enter to accept the shown value
and use `-` to clear an existing override. In the Workflow page, use either Suggestions or the text
field for each value. Erase a field or select its default suggestion to clear it.

```sh
./workflow setup worker developer
./workflow setup worker developer --choose
./workflow setup worker developer --model gpt-6.2-sol --effort high
./workflow setup worker reviewer --agent copilot --model fusion --effort max
./workflow setup worker reviewer --check
./workflow setup worker reviewer --default-model --default-effort
```

For unattended initialization, pass `--worker-model PROFILE MODEL` and
`--worker-effort PROFILE EFFORT` to bootstrap or `./scripts/workflow install init`. Both options can be repeated.
Pass an empty quoted value to clear the respective override and use `--copilot-worker PROFILE` to
choose Copilot during initialization. Changing CLI in setup resets the previous CLI-specific
model and effort unless the command supplies replacement values. Managed Copilot preflight tests
the selected pair before saving. For explicit effort or tier, it also checks the session-start
receipt to detect a substituted value.

**Model and effort discovery.** The Codex adapter uses the app server's `model/list`. The Copilot
adapter uses the CLI's SDK `models.list` RPC, including account routing metadata when available.
The cache follows the executable, version and provider/account scope and refreshes after an hour.
A failed refresh can show stale suggestions for that same scope. Manual entry remains available
and current model-specific metadata can reject a known incompatible pair. A catalog default is
an advertised value. Run settings and the provider can affect the value a request actually uses.

**Copilot routing.** Leave Auto effort blank. Auto chooses its model at runtime, so the routed
model's reasoning effort is determined by the runtime. Choose `fusion` explicitly to request a
Fusion routing tier. Fusion uses the same `effort` setting and passes the following values to
`--model fusion`:

| Stored effort | CLI argument |
| --- | --- |
| Unset | Omit `--fusion-tier` and let Copilot resolve the default |
| `standard` | `--fusion-tier standard` |
| `high` | `--fusion-tier high` |
| `max` | `--fusion-tier max` |

`none`, `minimal`, `low`, `medium` and `xhigh` have no Fusion equivalent. A Fusion tier controls
model selection. Concrete Copilot models continue to use their supported `--reasoning-effort`
values. Copilot makes tier availability account-specific.

Native Hermes profile model and effort settings are edited together under **Workflow → Profiles**.
They write `model.default` and `agent.reasoning_effort` in the profile's own `config.yaml`. The
editor uses Hermes model suggestions where available. Hermes may resolve effort through its
own provider defaults, per-model overrides and session settings. Named workers read their
project presets on dispatch.

[Codex model protocol](https://learn.chatgpt.com/docs/app-server)
· [Copilot CLI model and Fusion options](https://docs.github.com/en/copilot/how-tos/copilot-cli/use-copilot-cli/choose-a-model)
· [Copilot SDK model and routing metadata](https://github.com/microsoft/copilot-sdk/blob/main/docs/features/session-persistence.md)
· [Hermes reasoning configuration](https://hermesagent.com/docs/user-guide/configuration)

#### Managed worker watchdogs and the Long-running warning

Set these integer values in the environment of the gateway that launches the profile. Both managed runners read them on dispatch.

| Environment variable | Default | Range | Behavior |
| --- | ---: | ---: | --- |
| `HERMES_KANBAN_WORKER_STARTUP_SECONDS` | 120 | 10–300 | Time to start the provider and launch each turn. Individual socket, RPC, and CLI prerequisite checks also have shorter limits. |
| `HERMES_KANBAN_WORKER_IDLE_SECONDS` | 600 | 30–1,800 | Time since the turn started or last verified progress. |
| `HERMES_KANBAN_WORKER_LONG_RUNNING_SECONDS` | 2,400 | 0–86,400 | Elapsed time before **Workflow → Cards** displays **Long-running**. Use zero to disable the warning. |

The old `HERMES_KANBAN_WORKER_ABSOLUTE_SECONDS` setting can be removed from gateway environments. The launcher ignores it and ignores old `expires` values on saved continuations. An unused legacy continuation can use the current startup and idle watchdogs on ordinary requeue. A used continuation remains subject to manual recovery. A verified publication on the same candidate can still be handed off without reopening an exhausted provider session.

Codex counts completed command, file-change, and tool items for the current thread and turn, plus completed assistant messages with new content. Copilot marks startup on the new user-message record and counts new assistant messages and successful, matched tool completions. The launcher deduplicates replayed IDs and repeated content or tool inputs. Heartbeats, process liveness, model deltas, and command output do not renew the idle watchdog.

For a tracked shell command, the launcher samples the owned provider's Linux process tree every five seconds. Increased CPU or storage reads in a command descendant provide evidence that a quiet operation is active. The CPU-only allowance lasts up to one hour since the operation started or its last storage read or other distinct completion. This bounds a CPU spin loop while allowing quiet CPU-bound tests. A sleeping or deadlocked process with no observed work is subject to the idle watchdog. Activity in detached or remote jobs is visible only through new provider progress.

The warning shows elapsed time, the last verified progress event and its age. It uses only event categories and timestamps. The card stays in its current lane and the worker keeps its lease. Operators can leave it running, open its saved session from the installation directory, or explicitly choose **Stop worker**. A stop request targets the displayed run and is handled by the launcher at its next watchdog or routing check. The warning clears on completion, accepted stop, or loss of the active claim or launcher lease. Reloading the dashboard reads the active run's progress again.

A caller can receive `pending` while the managed worker still holds its lease. Call the same tool again to read that dispatch's result. Viewing or reconnecting to a live session keeps the existing watchdogs. Restarting a gateway or launcher does not authorize parallel work. Recovery acquires the card lease and rechecks the native claim before resuming or routing. An eligible startup or idle stop allows one continuation via normal requeue on the same card with the same worker, inputs, and checkout. Explicit cancellation stops that dispatch. If the continuation was cancelled, exhausted, or cannot establish the saved inputs, inspect the saved checkout and session before intervening.

After a publication interruption, the Reviewer launcher first checks the existing report binding and the live candidate. It reuses a complete, unambiguous verdict for the same delivery, PR head, and destination commit. Changed candidates require fresh independent review. The Developer's saved verified PR uses the existing handoff recovery route. Without a verified receipt, a continuation checks the saved branches for matching GitHub PRs and reconciles the linked discussions and durable evidence before external writes.

An explicitly authorized Codex session restart on the same checkout starts new watchdogs after the restart workflow checks for a pending publication. It reconciles remote evidence before resuming the task.

### Set up managed Copilot

Install GitHub Copilot CLI 1.0.124 or later and make it available on the Hermes gateway's PATH. The gateway host must support Linux user namespaces and bubblewrap. For a project with outbound tool networking enabled, also install `slirp4netns`, `unshare`, `nsenter`, `iptables`, `ip6tables`, and the corresponding restore binaries, and make `/dev/net/tun` accessible to the gateway user. [GitHub Copilot sandbox requirements](https://docs.github.com/en/copilot/concepts/security-governance-and-network-settings/about-cloud-and-local-sandboxes)

Ask the host administrator to include these keys in `/etc/github-copilot/managed-settings.json`. The file and its parent directories must be root-owned and protected against modification by other users. Copilot loads this policy at startup and blocks the turn if it cannot enforce the sandbox. Workflow setup leaves device policy under administrator control.

```json
{
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowBypass": false
  }
}
```

[Deploy Copilot managed settings](https://docs.github.com/en/copilot/how-tos/administer-copilot/manage-for-enterprise/use-managed-settings/deploy-managed-settings)

Provision a separate Copilot-authorized credential, such as a fine-grained token with the **Copilot Requests** account permission. Use your secret manager to write the raw token to `.hermes-local/kanban-workflow/credentials/copilot-token` under the deployment directory. The credential directory must be owned by the gateway user with mode `0700` and the file with mode `0600`. Keep the deployment credential outside Git. The named worker reads this file even when Hermes starts an assignee gateway on demand. [Authenticating GitHub Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)

The runner also accepts `COPILOT_GITHUB_TOKEN` from the process environment when the file is absent. If using this option, inject the token into the gateway that serves the selected profile and into the setup process. A token in the dispatcher's environment may be filtered when Hermes starts an assignee gateway. Managed turns use a private Copilot home, so an interactive `copilot login` cannot provision them. The GitHub App supplies the GitHub operations identity separately.

When guided installation reports a managed Copilot prerequisite, provision the credential file or have the administrator fix the policy, then choose `recheck`. Choose `defer` if you need to supply a new PATH or environment variable from a new shell, or finish the rest of setup first. Setup keeps all the chosen worker preset changes together, including any Codex choices. Rerun the printed `init` command after fixing the prerequisite. If a worker preset was edited in the meantime, restore the previous preset to apply the deferred choices. To discard all deferred choices, remove `.hermes-local/kanban-workflow/pending-copilot-workers.json` before rerunning `init`.

Run `./workflow setup worker PROFILE --agent copilot` for the chosen profile. Setup uses the managed runner to request a model response and execute a synthetic sandboxed shell command with the project's policy and closed stdin. The command checks that the model credential is absent from the tool environment. Setup saves the preset only after preflight passes. To run the same check without saving, add `--check`, or use `./workflow setup worker PROFILE --check` for an existing Copilot preset.

Worker presets and the deployment credential file are read on the next dispatch. Rotate the file by replacing it atomically with the same ownership and mode. If the gateway's injected environment or PATH changed, arrange a restart after active turns finish. Setup does not restart the gateway.

#### Opt a profile into Copilot host mode

In guided installation, customize the card worker settings, choose `copilot` for the worker, and select `host` when asked for its Copilot mode. The prompt defaults to `sandboxed`. Guided host mode requires the deployment policy selector described below. Ask the administrator for the policy root and launcher permissions, set the selector in this deployment, then recheck. You can defer and resume with the selected mode. Setup saves the preset after the managed policy and authentication checks pass.

`./workflow setup worker PROFILE --agent copilot --host-mode` selects host mode for that profile. Use `--sandboxed` to restore native sandboxing. The preset stores the opt-in as `host_mode: true`. The default for every profile is the native sandbox.

Host mode gives Copilot shell tools the gateway Unix user's filesystem and network access. Enable it only for trusted projects and tasks. It requires a Linux host where the non-root gateway user can run the administrator-approved mount namespace launcher with noninteractive sudo. The administrator provides a root-controlled policy containing `{"sandbox":{"enabled":false}}`. With a deployment selector, it lives at `host/managed-settings.json` under the selected root. The installed setup command also supports the system-managed pair at `/etc/github-copilot/managed-settings.json` and `/etc/github-copilot/hermes-host-settings.json` when there is no selector. At launch, Hermes mounts the policy only in Copilot's private mount namespace, hides process environment files there, and drops privileges before executing Copilot. Ordinary Copilot sessions keep their own settings, login and any existing device or organizational policy.

Host mode uses the same deployment credential and preflight. Preflight checks that the shell runs without the model token in its environment, as a non-root user, and without access to process environment files.

#### Select policies for a deployment

Use deployment-selected policies when deployments on one gateway need different Copilot settings and the administrator needs to keep the machine-wide policy for other callers. The optional selector is `.hermes-local/kanban-workflow/copilot-policy-root` under the deployment directory. It contains one canonical absolute directory path. The deployment operator keeps the runtime path and selector under trusted control. The runner requires the selector to be a regular, single-link file owned by root or the gateway user, and requires the selector and its containing directory to be protected from group and other writes.

The host administrator provisions `host/managed-settings.json` and, if the deployment uses sandboxed Copilot workers, `sandbox/managed-settings.json` under the selected root. Each mode directory contains only its policy file. Use the host policy and native sandbox settings described above. Keep the files, their ancestor directories, and the `/etc/github-copilot` mount point root-owned and protected from group and other writes. The mount point is a directory and can be empty on a host without a global policy. The selector applies to the deployment's managed Copilot launches, with the mode chosen by each worker preset. Account for existing sandboxed workers when provisioning a selector. The administrator controls changes to these paths and coordinates policy replacements between active turns so the file checked by the runner is the one Copilot reads. Keep the selector, policy files, and privilege configuration outside Git.

The selected directory is mounted over `/etc/github-copilot` in the turn's private mount namespace. A missing selector uses the fixed policy locations described above. The administrator is responsible for approving and provisioning the launch permissions, including restricting elevated operations to the required mounts and unprivileged Copilot execution. Validate both configured modes on the target gateway before enabling the selector.

Copilot runs one unattended turn per dispatch and saves its final response for `./workflow worker view`. Use `./workflow worker take` to resume an eligible saved Copilot conversation after dispatch.

Use the card’s Worker links section to point the worker at the current task. Put project-wide worker instructions in the worker preset and requirements for a single task in the linked issue or PR. [Card links and worker results](WORKFLOW.md#card-links-and-worker-results)

## Maintain the installed workflow

Setup asks whether to enable each Field Service direction. Both default to off. If either is enabled, setup installs the `field_service` profile. The schedule proxy runs maintenance every five minutes. Run `./workflow update` from the installation directory to run the enabled operations and synchronize the project branch immediately.

- **Upstream** captures edits to managed profile prompts, skill packages, plugins, and shared code. Field Service uses the configured GitHub App to open or update a draft in `milyin/hermes-kanban-workflow` when the staged candidate has a shareable source diff against current upstream. Independent reviewers review the draft through the normal project workflow.
- **Downstream** captures the installed source and managed runtime edits, then stages the local delta in a clean checkout at the current upstream commit. It keeps compatible changes and tries to combine independent text edits. Before installing a staged update involving local changes, Field Service requires the local behavior verifier even when Git applies every edit cleanly. Missing or failed verification appears on **Workflow → Profiles → Field Service** with the pinned revisions, affected paths, diagnostic, and snapshot ref. The managed updater rechecks the source, runtime edits, upstream, and permissions before switching the installation to the verified tree. Restart the gateway after active runs finish if the refresh calls for it.

To change directions, rerun `.hermes-local/kanban-workflow/source/scripts/workflow install init` from the installation directory. Once the profile is installed, you can also set `upstream` and `downstream` to `true` or `false` in `.hermes-local/kanban-workflow/field-service.yaml`.

With a local behavior verifier installed, choose **Prepare with Field Service** to ask the model to adapt conflicting managed text files to the upstream version. Inspect the verified proposal and use a fresh **Pull** or **Push** preview to confirm the action under the configured direction. For changes that span files or need an operator decision, use the terminal procedure below. Field Service incidents stay on the installation's profile page.

Finish any active source Git operation before running maintenance. To retain installation-specific source files, put their paths or glob patterns in the front matter of `.hermes-kanban-project-workflow/field_service/prompt.md`.

```yaml
---
keep_local:
  - workflow/code/cron-prompts/flow.md
---
```

These files keep their local versions when upstream changes them. Field Service excludes the pinned differences and the installed branch's history from upstream PRs. Keep deployment settings and credentials outside the shared source tree. Any prose after the closing `---` remains the project prompt for the profile. Run `./workflow update` to commit a direct edit to this file and retry staging.

Shared workflow code is installed under `.hermes-local/kanban-workflow/code/`. Field Service captures changes there, including new shared helpers. Each installed managed skill is a complete directory under its Hermes profile. Add scripts, references, or assets inside the skill directory to carry them through updates. The capture excludes credentials, job state, project overrides, and generated bytecode.

To migrate an older installation with a separate shared workflow checkout, run the bootstrap again and select the existing installation directory. The bootstrap preserves the existing checkout history while moving it into the runtime. Future setup runs reuse the checkout. Field Service handles subsequent updates.

### Prepare a verified reconciliation

Use the incident's upstream commit and snapshot ref. The snapshot refs in the managed source repository preserve the original source `head`, runtime `baseline`, and `captured` tree, plus the `installed` and `pending` revisions when present. Inspect `git diff "$snapshot/baseline" "$snapshot/captured"` to see captured runtime edits. To retain a private portable copy, bundle the snapshot refs from the managed source checkout. Restore or inspect the bundle in a disposable checkout. A failed stage leaves the installed source and runtime checkpoint intact. A failed managed refresh continues to use the pending-install checkpoint for retry.

Put a protected executable at `.hermes-local/kanban-workflow/field-service-verify`. The operator maintains this executable and gives it checks for the local behavior at issue. It runs with the staged checkout as its working directory and receives `HERMES_FIELD_SERVICE_LOCAL`, `HERMES_FIELD_SERVICE_CAPTURED`, and `HERMES_FIELD_SERVICE_UPSTREAM` as commit IDs. It must leave the checkout clean and exit zero only when all required behavior passes. A failing check should name the behavior it could not verify. Read `.hermes-local/kanban-workflow/field-service-verifier.log` on the deployment to see the last failure's exit status and up to 64 KiB of verifier output. The dashboard incident points to this private log.

For terminal preparation after a Git conflict or a verification failure, clone the managed source into a separate checkout and check out the incident's exact upstream commit. Inspect the captured edits and the incoming implementation. Record which requirements upstream absorbs, which you adapt, and which you retain. Commit the shareable adaptations in that checkout and review the diff from the pinned upstream commit. Once authorized to apply, run `./workflow update --reconcile-from "$staging_checkout"` from the deployment directory. The updater verifies the committed candidate again in a clean stage, checks the incident's snapshot against the current installation, and reports when upstream has advanced. When upstream already provides every requirement, use its commit as the candidate. A matching source tree produces no draft.

For independent regression verification, use a disposable checkout of the exact PR head. Fetch `main` and `refs/pull/129/head` over the normal configured Git route first so the two pinned replay commits are available locally. Run the fixture with the absolute path of the workflow venv interpreter.

```bash
"$workflow_python" -IB scripts/tests/verify_field_service_reconciliation.py
```

The fixture runs the updater suite, the pinned #160 replay, and the Field Service tests in order. It uses system Git with file-only transport, a temporary home, and only the selected interpreter's dependencies. Each step is bounded and names the test in progress. A failing step reports recent child commands and available stacks, then stops the run. Use the normal configured Git route for remote operations.

### Prepare a candidate after a squash landing

The following standalone procedure remains available for examining legacy reconciliation evidence from a reviewed squash landing.

The command below uses the original independent approval and the reviewed and landed Git trees to prepare a candidate. Get the local commit from the Field Service page or maintenance output. Work from a disposable copy or backup of the clean installed **source** checkout at that exact commit. Confirm the snapshot represents the managed files at capture time. A Git bundle captures committed source, so capture any runtime edits first.

In a checkout of this repository, use Git with `git merge-tree --write-tree` support and a signed-in `gh` with `gh api --paginate --slurp` support. Record the upstream GitHub repository and branch, the reconciliation PR number, the independent maintainer's GitHub review ID, and the full installed, reviewed and landed commit IDs. Use the original PR’s squash commit as the landing even if upstream has advanced. The review ID is the numeric suffix of the approval's `#pullrequestreview-…` link.

```bash
reconciliation_dir=$(mktemp -d)
git -C "$disposable_source" bundle create "$reconciliation_dir/installed.bundle" HEAD
python3 scripts/prepare_field_service_reconciliation.py \
  --repository "$upstream_repository" --branch "$upstream_branch" \
  --pr "$reconciliation_pr" --review "$approval_id" \
  --installed "$installed_sha" --reviewed "$reviewed_sha" --landed "$landed_sha" \
  --snapshot "$reconciliation_dir/installed.bundle" --output "$reconciliation_dir/candidate.bundle"
```

The command checks the exact head, landing and approval against GitHub and checks that the landing is in the fetched upstream history. The approval must predate the landing. At preparation time, GitHub must report effective Write access or higher for the approving account on the upstream repository. The command stops if the permission lookup is unavailable. The [GitHub repository permissions API](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user) requires repository Metadata read access for fine-grained tokens.

The command confirms the original conflict against the landing and requires the installed commit to merge cleanly with the reviewed head, producing the exact tree of both the review and the landing. A different tree, uncovered change or real conflict stops preparation and leaves the relevant Git diagnostics visible. Use ordinary reconciliation for conflicts that still need a content decision.

On success, the command prints the candidate commit, its two parents in order (installed, landed), the tree, the upstream tip tested and the approval link. The bundle contains the candidate commit and requires the installed and landed histories. Keep both bundles in the authorized review workspace. In a separate disposable Git repository containing both histories, the independent reviewer can run `git bundle verify`, fetch `refs/heads/field-service-candidate` from the candidate bundle, and inspect `git show -s --format='%H %P %T' FETCH_HEAD`. Check `git merge-tree --write-tree FETCH_HEAD UPSTREAM_TIP` against the tree of the current upstream tip.

Preparation and review operate on the snapshot and candidate. Applying the candidate to an installation requires separate operator authorization. Before that operation, verify that the installed commit and managed files still match the snapshot and recheck the candidate against the current upstream tip.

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
| `strategic` | 03:05 daily | The `plan` element runs as `architect`. It sets priorities and records scope and acceptance criteria in issues. The memory elements then run for `architect`, `coordinator`, `developer`, and `reviewer` in sequence. |
| `tactical` | 00:05, 06:05, 12:05, 18:05 | The `cards` element runs as `coordinator`. It reconciles prioritized issues and dependencies with the board, reuses existing cards, and creates cards for actionable issues that lack one. |
| `operational` | Every ten minutes | The `keep-flowing` element runs as `coordinator`. It handles stalled cards, escalates exceptions that need the operator, and handles release and archival. |

These are the shipped assignments. A project can change the profile for any element. The Hermes gateway claims and dispatches eligible implementation and review work independently of these scheduled passes.

If a board pass for a profile is already active, the schedule proxy logs the overlapping pass as skipped and continues with any remaining elements. The active pass keeps its private working directory through the role command and removes it during teardown before releasing the profile lock. A role error still causes the proxy to report failure.

An optional `.hermes-kanban-project-workflow/cron.yaml` overrides the system file. A job name identifies its schedule and element mapping. An element name identifies its profile, mode, and prompt list. Set only the fields you want to override. Use `prompts` to replace the inherited list or `append_prompts` to add files after it. Prompt paths are relative to the checkout layer that lists them. Use a new name to add a job or element, `null` or `{}` to remove an inherited entry, or `enabled: false` to pause it. `jobs: {}` clears the entire schedule. `elements: {}` clears every step of that job. Omit a mapping to inherit it.

The default `tactical / cards` element loads `cron-prompts/cards.md` followed by `cron-prompts/issue-sources/github.md` from the installed workflow code. The second file selects `gh` and uses the deployment's GitHub App identity when configured. A project can replace just that file by setting `integration_prompts` to a list of project-relative files. The loader inserts those files between the core instructions and any `append_prompts`. Setting `prompts` replaces the entire inherited list, including any inherited integration.

```yaml
jobs:
  tactical:
    elements:
      cards:
        integration_prompts: [cron-prompts/local-issue-source.md]
```

In the project file, describe how to read the issue source, including its canonical links, current state, priority, discussion, and dependencies.

Run `./workflow setup cron show` to print the project override, or the system defaults when there is no override. Run `./workflow setup cron edit` to open a temporary copy in `VISUAL` or `EDITOR`. When creating an override, the editor starts with an empty YAML mapping. Save and exit successfully to apply valid changes. Quit without changes or exit the editor with an error to cancel.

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

After authenticating, enable the full project gateway from the installation directory.

```sh
./workflow setup service enable
./workflow setup service status
```

This requires Linux with a running systemd user manager and Hermes with `gateway run --external-supervisor` support. The service uses the project's Hermes home and the executable and PATH selected when you enable it. Provide credentials through the project's Hermes configuration or the service environment. On a headless host, have the administrator enable lingering for the deployment user if the user manager needs to start at boot and stay up across logouts. The main Hermes gateway can stay stopped and disabled. A project installed alongside another project has its own gateway and service name.

`status` returns success once the live project gateway owns a recent native heartbeat and successful scheduler tick. It reports separately when the gateway serves sessions only. A successful tick confirms the scheduler ran, and Hermes cron receipts show individual job results. Use `hermes -p default cron list` in the project shell to see the next run and job ID for each schedule.

The service restarts the full gateway after an exit, including if Hermes briefly starts a sessions-only replacement for a chat. It retries after five seconds, with a limit of five starts in two minutes. Use `./workflow setup service status` and `journalctl --user -u UNIT` to investigate a failed service. After active work settles, use `./workflow setup service restart` to reload the gateway. A restart can interrupt project workers because they share the installation's lifetime. Use `./workflow setup service disable` to remove the unattended registration or `./workflow setup service run` for a guarded foreground gateway.

### Directory removal

The project gateway and the dashboard started by the project shell check the installation while running. They tolerate a path that goes away for less than five seconds and returns as the same directory. If the original directories stay missing, the guard force-stops the servers and their local descendants so Hermes shutdown cannot recreate the installation. Allow up to ten seconds on a responsive host. Files a process wrote before the guard detected deletion can remain. For an update that moves the installation for longer, stop the services before moving it and start them after restoring it.

The gateway checks a per-registration file before starting, including on login or boot. A fresh install at the same path gets a new registration when you enable it. After direct deletion, the old systemd unit and enablement link can remain in the user configuration. They are inert because the required file is gone. There are no separate timers or watchers to retire. To remove an inert registration later, use `systemctl --user disable UNIT`, remove its generated unit file from `${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/`, and run `systemctl --user daemon-reload`. Use the project service name shown by `./workflow setup service status` before deletion.

An interactive foreground run alone cannot restore scheduling after a logout or crash. A separate path unit would need its own lifetime and a way to reconcile a deletion that happened while it was offline. Linking a unit from the installation would leave a running process in place and may leave an enabled link pointing at a removed file. The project service uses a startup condition for offline deletion and a runtime guard for active deletion. [systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html) · [Unit conditions and enablement](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html) · [Service restart limits](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) · [Path activation](https://www.freedesktop.org/software/systemd/man/latest/systemd.path.html)

For deployments upgraded from a release that used a manually launched gateway or dashboard, stop those existing processes and retire any custom service pointing at this project's home before switching to the managed commands.

Project updates register the proxy if it is missing. To suspend all project jobs, pause the native proxy. To change one job's cadence or pause it, edit its entry in the project `cron.yaml`.

## Configure command approvals

Keep project-specific instructions and any publication destination in the relevant profile prompt or scheduled job prompt in your project workflow repository. If Hermes requires approval for a command used by that prompt, add its exact text under the profile that runs it in `command-approvals.yaml` at the root of the project workflow repository.

```yaml
architect:
  - 'rsync -a ./reports/ docs.example.org:/srv/project-reports/'
```

Setup reads this file in both guided and unattended installs and displays the installed rules. Only use declarations from a project workflow repository you trust. Use exact command text without glob characters. Setup checks declarations with the installed Hermes launcher and rejects approval categories, aliases, URL userinfo, and text Hermes identifies as credentials before displaying any rules. Keep credentials in the project’s authentication configuration. Leave the file absent when no project commands need exceptions. Authentication and destination access are configured separately by the project.

After editing general command declarations, rerun `install.sh init`. Setup removes obsolete entries it added and preserves operator entries, including an identical entry that was already present when setup first saw the declaration.

### Reconcile project requirements on upgrade

Declare each exact terminal command under the profiles that use it in `command-approvals.yaml`. Keep the publishing instructions and the destination in your project workflow. Field Service compares declarations with local approvals after an upgrade and reports any missing profile or approval. It prints an operator command for each missing approval.

```sh
./workflow update --approve-command='rsync -a ./reports/ docs.example.org:/srv/project-reports/'
```

This opts in to that exact command for its declared profiles on the deployment, including profiles installed later that declare the same command. Field Service preserves existing entries, verifies any change to the saved local allowlist, and reports remote access as unverified. A change to the literal command requires separate consent. Removing a local entry from a previously seen profile or a profile whose rule was applied by setup keeps it revoked on routine upgrades. Run the explicit opt-in again to restore it.

Declare optional host tool prerequisites in the project workflow's `upgrade-prerequisites.yaml`. The updater checks the deployment's executable search path and prints the project's instruction for each missing tool. Instructions are displayed as text for the operator.

```yaml
executables:
  rsync: Install rsync on the Hermes host using the project runbook.
```

## Verify the installed Settings page

Use a runner with a built Hermes dashboard, Node.js, a locally available `playwright-core`
package, Chromium, and Python with PyYAML. Set `NODE_PATH` to the directory containing
`playwright-core` and `WORKFLOW_CHROMIUM` to the Chromium executable. If the Hermes launcher
cannot use its dependency environment from a disposable home, set `WORKFLOW_HERMES_PYTHON`
to a provisioned Hermes Python and `WORKFLOW_HERMES_SOURCE` to its source checkout.

Run the fixture under the deployment's shared heavy-fixture supervisor.

```bash
PYTHONPATH=workflow:scripts python3 /path/to/heavy_fixture.py \
  run --owner developer --timeout 180 -- python3 workflow/tests/dashboard_settings_browser.py
```

The test creates two synthetic installations, starts one native dashboard without a gateway,
and exercises browser edits, reloads, runtime readback, and restoration. Its synthetic running
card verifies the warning and its clearance after a completion receipt or explicit stop.
Pass `--worker-progress-only` to run just the warning and stop checks.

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

## Profile controls

Open **Workflow → Profiles** in the authenticated dashboard and select an installed
profile. **Hermes model** edits `model.default` in the profile's native
`config.yaml`. Use a model ID supported by the configured provider. The **SOUL
prompt** editor writes the adjacent `SOUL.md`. These settings take effect on a
fresh profile turn. Saved SOUL edits stay local to the installation and are
retained through Workflow updates. Use **Reload controls** before retrying an
edit made against an older copy of a source file.

Enter a **One-off prompt** and choose **Run prompt** to start a fresh turn under
the selected Hermes profile's model and configuration. This prompt surface
grants zero model tools. It has no board assignment, review authority, or
scheduled reservation. A concurrent Workflow run can defer the request. If a
scheduled occurrence encounters the manual turn's lease, Cron keeps that
occurrence pending even when another occurrence becomes due. The result links to a report and a local event log under the same turn ID. These
artifacts record the outcome and timestamps. Prompt and response text stay in
native Hermes history. A retried request after a lost response retrieves the
existing receipt.

The Developer and Reviewer profile pages also edit named worker defaults in
the bound project's `<profile>/worker.yaml`. Existing presets without `effort`
or `unsafe` continue with the worker's default effort and managed permissions.
Explicit card values take precedence. Switching agents uses the chosen agent's
defaults for omitted model, effort, and access settings. Confirm Unsafe on each
deployment to grant Hermes host access. A Git-synced Unsafe request uses Managed
access until approved for that preset on the deployment. The local approval lives
in `kanban-workflow/worker-access/<profile>.grant`. Editing the approved preset
or changing its inherited model requires confirmation again. An explicit Managed
card setting overrides profile Unsafe. Live workers retain the permissions of their running process.
New dispatches and reopened Codex workers read the saved configuration.
Copilot presets must pass the managed preflight using the deployment's
credential file. Other worker guidance in `worker.yaml` stays in place.

On the **Field Service** profile, inspect the source and installed revisions,
managed runtime edits, and any source conflicts. Each action requires its
direction in `kanban-workflow/field-service.yaml` and confirmation of a fresh
preview.

- **Pull** fetches and reconciles the configured inbound revision and reads
  back the installed commit. With a prepared reconciliation, confirm the
  preview for its exact candidate and input revisions.
- **Push** uses the deployment GitHub App to publish the managed changes to
  the installation branch and verify a draft pull request. If another writer
  changes the branch after preview, get a fresh preview and confirm again. The draft stays
  subject to independent review in the upstream repository. A matching
  prepared reconciliation can supply the candidate while the local source
  is behind the base. The publication confirmation retains the configured
  GitHub App and remote branch checks.

## Profile turn history

Open **Workflow → Profiles** in the installed dashboard. Select any installed or scheduled
profile, including custom profiles. History stays under the profile name recorded at
execution time. After a rename, select the old name to see its earlier turns.

Expand a year, month, or day to browse the index. Profiles expected to run more than
24 times a day get hour groups. The estimate uses the effective project and system
schedules and the proxy's five-minute polling limit. Day and hour labels use the
deployment's configured timezone or the server's local timezone. Repeated hours on a
clock change display their UTC offsets. Use **Load older turns** for another 50 entries.
Manual turns without a schedule use day groups.

**Report** opens the local turn outcome. **Local log** opens its separate, authenticated
event log. Both views show the same turn ID. The log contains lifecycle timestamps and
outcome codes. Conversation text, command output, raw logs, and credentials are excluded
at collection. A missing artifact is labeled separately. An unavailable outcome means
the turn started but no terminal result was recorded, as can happen after process loss.
A schedule slot, skipped launch, or quota pause does not record a turn. Native chat
turns and named-worker attempts have separate identities. Named-worker retries of the
same board/card/run reuse its entry, including result-format corrections. A new board
run gets a new entry.

The installed role plugin owns native chat receipts. Keep it enabled on the profiles
you want to track. Run the normal Workflow update after adding or renaming a profile
so it receives the hook. The worker launcher owns named-worker receipts. Both write
the local fallback when work begins and update it when they observe a terminal result.
History begins when the hooks or launcher first record a turn. Back up
`.hermes-local/kanban-workflow/profile-history` with the deployment's private state.

For projects with an existing report destination, use its approved publication
procedure. Use the reference supplied in the turn context to check for an existing
copy before republishing. Preserve earlier reports and exclude logs and credentials.
Publish Markdown with the exact heading `## Workflow turn TURN_ID` followed by the
report text. After publication, end the turn with a plain line in this form.

```text
Workflow report: https://github.com/OWNER/REPO/wiki/PAGE#workflow-turn-TURN_ID
```

The index reads the Wiki's default Git branch and checks the named section against
the indexed turn. For GitHub issue or pull request bodies, comments, and reviews,
it reads the corresponding item and checks its URL and report heading. GitHub
destinations must be in `repositories.yaml`. The index stores the verified link,
readback time, and Wiki revision or content digest. An unsuccessful readback shows
**Project publication unverified** and keeps the local report available. Links
recorded before readback was required also display as unverified. A replay of a
verified receipt keeps its original evidence. Projects without an external
destination already have the local receipt.

If a named-worker start could not be indexed, finalization or replay of the saved
result restores the entry from the run's saved profile and timestamps.

Future role controls can be mounted in the shared `ProfilePage` component in
`workflow/dashboard/dashboard/index.js`. It receives the selected configured profile
name and is shared by built-in and custom profiles.
