# Deploy a Hermes Kanban project

## Use an ordinary repository

Choose the GitHub repository and branch that contain the project code, or start with a local Git repository. Fresh installations place its checkout in `.hermes-kanban-project-workspace/` under the installation root. The installer sets the board’s default working directory and the native project’s primary folder to the installed checkout. Hermes creates one linked worktree of the repository per worktree card, at `<repository>/.worktrees/<card-id>/`. The card checkout uses the source revision at the time Hermes creates it. A first commit is necessary for Git to create a worktree.

Use the conventional `AGENTS.md` for repository guidance if you have it. The installer requires no harness-specific files and adds no policy or ignore rules to an existing checkout. A component list is optional. GitHub PR delivery requires a GitHub remote and the relevant authentication. An ordinary checkout alone grants no automated merge authority.

## Proposed per-card scratch directories

Give each new card a Hermes-managed scratch directory. A task that changes code clones the repositories it needs inside that directory, using the target repositories and base branches stated on the card or supplied by project defaults. It reads each checkout's `AGENTS.md` before editing. A task that needs no checkout can start with an empty directory.

### What the installation needs

- **Kanban board.** Keep the shared board for cards, dependencies, and handoffs. Create scratch cards explicitly with `--workspace scratch` and omit the card's `--project` argument. In the deployed Hermes version, an explicit scratch card skips the board's default project, while a card explicitly linked to a project with a primary folder becomes a worktree card.
- **Native Hermes project.** Make registration and board binding optional for scratch-only installations. Existing registrations can stay with installations that still use their project context or worktree cards. The installer and workflow currently depend on the registration, so the scratch-only path needs to get the board identity, installation paths, and delivery policy directly from deployment settings.
- **Project workspace checkout.** Make `.hermes-kanban-project-workspace/` optional when cards clone their sources on demand. A project can keep a local checkout as a source for local-only work. Multi-repository projects can reference the actual repositories from their project workflow without maintaining an umbrella checkout just to seed cards.
- **Project workflow repository.** Keep `.hermes-kanban-project-workflow/` for project goals, prompts, memory, cron, and settings. Move any repository and branch defaults and project-wide rules still needed from the shared checkout here. Keep code-specific rules in the relevant source repository.

### Card lifecycle and tradeoffs

Hermes uses the same scratch path across worker runs for a card and can remove it when the card completes. A retry should reuse existing clones, including in-progress work. Before completing the card, publish the PRs or save the deliverable in durable storage and link it on the card. A local-only card needs a durable destination for any changes or artifacts the operator must keep.

A full per-card clone puts Git metadata inside the worker's writable directory. That removes the dependency on a shared Git repository's worktree metadata and lets a card work in several repositories. Cloning adds disk and network costs. The workflow must supply the intended base branch and handle publishing from each clone. PR review and merge still use GitHub, and credentials are still required for repositories the worker cannot access anonymously.

Start with new cards on a scratch-enabled board. Leave existing cards and their worktrees in place. Before making scratch the default, verify retry with local edits, one- and multi-repository PR handoffs, and completion with a durable non-PR result. Verify that the installer can initialize and update a scratch-only board with no source checkout or native project registration.

## Adapt the roles for this project

The installer places the **project workflow prompts** repository at `.hermes-kanban-project-workflow/` in the installation directory. The shared template lives beside it at `.hermes-kanban-workflow/`. The board’s source repository is `.hermes-kanban-project-workspace/`.

Setup checks for each shipped profile's `prompt.md` and for `codex-sandbox.yaml`. It commits any missing files together and pushes the commit if you chose a GitHub workflow repository. Existing files are preserved. For example, put the project's review criteria in `reviewer/prompt.md` and the Architect's project priorities in `architect/prompt.md`. Keep repository build instructions that apply to everyone in the source checkout's usual `AGENTS.md`.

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

## Optional manifest-based projects

Existing deployments with a pinned manifest keep their multi-repository workflow. For an explicit manifest installation, add `--project-ref refs/remotes/origin/BRANCH` to the initialization command below. In this mode the workspace is a separate project-definition repository and the selected ref supplies the governing documents. The following manifest settings apply to that mode.

### Adopt a trusted manifest on an existing board

Use `migrate` to adopt a project definition while keeping the existing Hermes project ID, local project slug, board, cards, and native worktrees. The trusted manifest must name the existing board and match the workspace checkout's GitHub origin. Its declared slug may differ from the installed slug. The deployment pins both values so existing project state and role sessions remain discoverable under their original slug.

Fetch the governing branch without switching the workspace checkout. Ensure Git ignores `/.worktrees/` and all manifest component directories from the workspace checkout. `.git/info/exclude` is suitable for local-only patterns. Run the migration with no active card claims, manual dispatch, or role operations. An idle gateway can stay running if it started with `kanban.dispatch_in_gateway=false`.

```sh
git -C ../.hermes-kanban-project-workspace fetch origin refs/heads/project-definition:refs/remotes/origin/project-definition
./install.sh update ../.hermes-kanban-project-workspace
./install.sh migrate ../.hermes-kanban-project-workspace --project-ref refs/remotes/origin/project-definition
./install.sh check ../.hermes-kanban-project-workspace
```

Pass `--clone-components` to clone missing components from their configured source repositories. The installer verifies the origins of existing component checkouts. If adoption is interrupted, retry the same migration command. The installer continues using the original registration until it has registered the component folders and written the trusted ref and source pins.


## Commit the project manifest

Add `hermes-project.json` to the workspace repository’s governing branch. The example uses an upstream component checkout for development and a fork as the destination for pull requests.

```json
{
  "version": 1,
  "slug": "example-project",
  "name": "Example Project",
  "board": "example-project",
  "description": "Workspace policy and implementation coordination",
  "workspace": {
    "url": "example/workspace",
    "base_branch": "main",
    "final_branch": "main",
    "approvers": ["example-maintainer"]
  },
  "repositories": [
    {
      "path": "component",
      "source_url": "upstream/component",
      "url": "example/component",
      "base_branch": "main",
      "final_branch": "main",
      "approvers": ["example-maintainer"],
      "required_checks": ["Component CI"]
    }
  ],
  "operator": "example-maintainer",
  "quota_limit_id": "codex",
  "quota_policy": "exhaustion",
  "authoritative_docs": ["AGENTS.md", "doc/acceptance.md"]
}
```

- `version`, `slug`, `name`, `board`, and `workspace.url` are required. The slug identifies the board's linked Hermes project. The board is the internal Hermes board ID.
- `workspace.url` and component `url` values identify GitHub publication targets. Use `owner/repo`, an HTTPS GitHub clone URL, or an SSH GitHub clone URL. An optional `source_url` identifies the checkout's expected `origin` and defaults to `url`. Keep authentication in the machine's Git and GitHub configuration.
- Each `repositories` entry names a workspace-relative checkout path. The installer clones missing checkouts from the source URL and verifies existing origins. Existing component branches and work are preserved. Set `base_branch` for the working PR base, `final_branch` for the final target, and `approvers` to authorize GitHub review. List mandatory GitHub check names in `required_checks` when the project relies on named CI jobs. Set `operator` to the operator's GitHub login.
- `authoritative_docs` lists tracked text files in the workspace repository. `quota_limit_id` selects which Codex usage limit governs scheduling and defaults to `codex`. With `quota_policy: "exhaustion"` (default), the cron quota check holds a run when an applicable window is exhausted. Use `"paced"` to also hold the run when usage exceeds elapsed time. An unreadable allowance prevents a scheduled run with quota checking enabled. The workspace root, checkout paths, and documents have the same relative layout on every machine.

Run `./quota.sh` from the installation directory to see usage, remaining allowance, elapsed percentage, and UTC reset and catch-up times for the configured Codex quota. For JSON output, run `bash "$HERMES_HOME/scripts/hermes-kanban-proxy.sh" --quota`. Both commands read account metadata without running scheduled jobs or making model calls. It reports `catches_up_at` for each window and the latest of those times for the account. `catches_up_at` and `resets_at` are integer Unix seconds. Their `catches_up_at_utc` and `resets_at_utc` counterparts are readable ISO 8601 times in UTC. Fractional timestamps round up for display, while paced admission uses the exact threshold. A catch-up time is when the elapsed percentage reaches the observed usage percentage, assuming usage stays at its current level. A window at 100% catches up at its reset. The calculator reads Codex account rate-limit metadata and computes the result locally.

Ignore `/.worktrees/` and each component checkout in the workspace repository. If you also use the legacy in-checkout runtime, ignore `/.hermes-local/` there as well.

```gitignore
/.hermes-local/
/.worktrees/
/component/
```

Push the manifest, ignore patterns, and documents to the governing branch and fetch the branch on the Hermes host. The installer stores the selected origin ref in its local deployment. Policy and authoritative documents come from the same commit at that ref. Local edits and commits leave the approved policy unchanged until they reach the trusted origin branch and are fetched.

## Initialize and check

Run the [guided installer](../INSTALLATION.md) and enter a GitHub repository or press Enter to start with local Git for each checkout. Both branch prompts default to `main`. For unattended setup from a template checkout, pass a GitHub repository name or an empty string for each repository flag.

```sh
./install.sh init --non-interactive \
  --workspace-repo OWNER/SOURCE --workspace-branch main \
  --workflow-repo OWNER/PROMPTS --workflow-branch main
./install.sh check ../.hermes-kanban-project-workspace
cd ..
./env.sh
```

`init` can adopt an existing deployment under the workspace checkout's `.hermes-local/` directory. Choose the existing board ID in the manifest to preserve its cards. A new named board is created if needed. Initialization creates missing role profiles, adds declared folders to the board's linked project, and checks that the board points back to the same project and workspace. An archived project or a board already linked to a different project requires an explicit operator decision. Run `init` again after committing and fetching changes to the set of project checkouts.

`check` verifies the installed profiles, checkout origins, project registry, board project ID, and workdir. In the project shell, inspect the same project and board using:

```sh
hermes project show example-project
hermes kanban boards list --json
```

Use the Hermes profile that owns the board's linked project to inspect it or file a card through the native CLI. New installations register the project in the deployment's default profile. Existing board links retain their project owner. To create a card through the workflow, run:

```sh
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/roles.py" \
  create 'Plan the next approved project increment' --key next-increment \
  --body 'Read the project plan and identify the next deliverable.'
```

Run `./env.sh` in the installation parent. The shell opens there with the board and profiles of the bound workspace. Existing deployments with an in-workspace home keep their original location. Dashboard settings, conversation logs, Codex state, credential stores, and Kanban databases stay under `.hermes-local/`. From the installation directory, run `./session.sh CARD_ID` to attach to a live developer session or resume the latest saved thread. The bound board is the default. Pass `--board BOARD` to select a board explicitly. If Hermes has cleaned up the original workspace, the saved conversation opens read-only.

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

`update` refreshes the installed workflow and distribution-owned role files. It preserves profile memory, local settings, credentials, the project registry, checkouts, and card history. Use `init` to create missing profiles or register added folders.

On Hermes versions with `curator lock`, the installer locks the template skill `hermes-kanban-reviewer` in the Reviewer profile. Hermes keeps the skill readable while preventing agent edits and curator archival. The installer can refresh it and preserves its usage records. On older Hermes versions, installation completes with a message. Upgrade Hermes and rerun the installer to enable the locks.

To refresh an older standalone deployment, point the new template at its original checkout, for example `./install.sh update ../old-kanban-checkout`. This preserves the existing home, board, and saved session paths and installs missing role definitions. Project-bound planning and orchestration require a workspace manifest and project initialization. A new workspace installed alongside an older deployment starts with its own board and sessions. Keep using the original installation for its in-flight cards until their handoffs are complete.

## Run scheduled workflow jobs

Project initialization turns off the gateway's automatic Kanban dispatch so the Coordinator controls when cards dispatch. Set `kanban.max_spawn` in the installation's `.hermes-local/config.yaml` to cap the number of running workers per board. If you adopted a deployment with a running gateway, restart that workspace gateway to load its new setting.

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

Cron runs default to `check_quota: false`. Set `check_quota: true` at the top level of the project `cron.yaml` to check the Codex allowance before each scheduled run. An element's explicit `check_quota` value takes precedence over that default. The cron proxy applies the configured quota policy before launching the profile. Scheduled board runs refresh the configured branch for manifest-based projects. Their tools are selected by the configured mode.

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
