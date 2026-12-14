# Use the deployment GitHub App

When an App is configured, every installed profile uses it for ordinary `gh` and GitHub HTTPS `git` commands in the local Hermes terminal, including scheduled runs. Use HTTPS remotes such as `https://github.com/example/service.git`. The host obtains short-lived credentials for these commands and supplies an installation token when launching managed Codex. The PEM stays on the Hermes host. If authentication fails, the command reports the error and stops. GitHub attributes authenticated actions to the App bot. Git commits retain their recorded author and committer.

## Profile attribution

Profiles and named workers sign the GitHub issues, pull requests, comments, and reviews they write. When the model and reasoning effort are available, the body includes a line such as `— Hermes · Host: release-host · Profile: review-local · Model: gpt-6.2-sol, xHigh`. To use an installation name, set `HERMES_INSTALLATION_NAME` in the workflow host environment. It defaults to the system hostname. The name is visible wherever the profile publishes.

Codex uses the model ID and reasoning effort reported when the thread opens or resumes. A per-card effort takes precedence for the dispatched turn. Copilot uses the selected model and includes any explicitly selected effort. It keeps `auto` when the resolved model ID is unavailable. Hermes supplies the active turn's model ID. Field Service reads the model from the completed turn's one-shot usage report and falls back to the model resolved by Hermes configuration. The attribution shows the model alone when effort is unavailable and uses `unknown` when no model ID is available.

## Set up the installation

During interactive installation, choose to create an App, configure an existing App, or skip. The initial project checkout and branch synchronization use the Git access already configured for bootstrap. The App provides the identity for later managed GitHub actions. If the policy checkout already has App settings, choose `import` to supply a PEM without reentering them. Rerun `./install.sh init` in the installed template checkout to add or change an App later. Skipping keeps an existing configuration. Skipping without an App or deferring a missing key leaves App publication unavailable, including upstream Field Service drafts. Basic Kanban cards work without an App. Updates and non-interactive installs skip the wizard.

1. Register an App under your account or organization, or open the settings for an existing App. Leave webhooks inactive for this workflow. Grant repository **Contents** and **Pull requests** read/write for draft PR publication. Grant **Workflows** write if the App publishes changes under `.github/workflows/`. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
2. In the App settings, choose **Install App** and **Only select repositories**. Select the repositories the workflow will publish to. [Install your own GitHub App](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app)
3. Generate or locate a PEM private key for the App. In the current GitHub interface, open **Credentials** → **Key pairs** and choose **New key**. Your GitHub account handles registration and installation in the browser. At runtime, the Hermes host uses the key to sign a JWT and request short-lived installation tokens. [Manage App private keys](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps) · [Authenticate as an App installation](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)
4. Open **Settings** → **Developer settings** → **GitHub Apps** for the account or organization that owns the App. Select **Edit** beside its name and copy the numeric **App ID** from the settings page. Enter it in the wizard along with the slug from `https://github.com/apps/SLUG`. Give the wizard the path to a PEM already on the Hermes host, or defer key setup. Keep the PEM outside Git. App publication becomes available once the host has a valid key and GitHub grants access. [Find your App settings](https://docs.github.com/en/apps/maintaining-github-apps/modifying-a-github-app-registration#navigating-to-your-github-app-settings)

The wizard saves only the public settings to `github-app.yaml` at the root of the installed `.hermes-kanban-project-workflow/` checkout and pushes the commit to the installation branch when a remote is configured. The slug omits the `[bot]` suffix.

```yaml
app_id: "123456"
slug: example-project-app
```

The runtime reads `github-app.yaml` when it authenticates. GitHub installations supply the account, repository access, and permissions for ordinary commands. HTTPS Git uses the remote's repository. For `gh`, use `--repo OWNER/REPO` to choose a repository explicitly, especially from outside its checkout. Managed workers can use the App's active installations by repository owner. Set the optional numeric `installation_id` as the default for commands without a repository. Otherwise the lowest active installation ID is the default. [List GitHub App installations](https://docs.github.com/en/rest/apps/apps#list-installations-for-the-authenticated-app)

An existing `repositories` entry keeps its prior routing and limits for review handoff and managed publication. Its first repository in alphabetical order selects the default when `installation_id` is absent. To switch an existing deployment to GitHub installation grants for repository access, remove that entry from `github-app.yaml` and commit the change. [Project settings](PROJECT.md#edit-project-settings)

If you deferred the key, rerun interactive `init` and choose `import`. You can also provision it manually from a local PEM in the project shell. The installer stores imported keys in the same private host directory (mode `0700`) with file mode `0600`.

```sh
install -d -m 0700 "$HERMES_KANBAN_HOME/kanban-workflow/credentials"
install -m 0600 /path/to/app.pem "$HERMES_KANBAN_HOME/kanban-workflow/credentials/github-app.pem"
```

From a Hermes profile’s terminal, list the repositories the installation can access.

```sh
gh api --paginate /installation/repositories --jq '.repositories[].full_name'
```

Use `gh issue`, `gh pr`, and `gh api` directly in profiles that previously used the workflow’s GitHub command helpers.

## Verify App access after reopening Codex

Give the App access to a disposable private repository. Run these read-only commands inside a fresh managed Codex run. After the app server stops, use `./session.sh developer CARD_ID --take` from the installation directory to reopen the same thread and repeat the commands inside Codex. Repeat after scratch cleanup on the disposable card to verify App access from the recreated directory.

```sh
gh api --paginate /installation/repositories --jq '.repositories[].full_name'
git ls-remote --exit-code https://github.com/example/private-probe.git HEAD
```

In each session, verify that the installation repository list includes the private repository and Git returns its HEAD. A saved thread that requires the App reports an authentication error if the App is unavailable. These probes check managed Codex authentication.

For unattended GitHub commands that require Hermes approval, declare the exact command under the profile that runs it. Setup applies the project’s declared approvals. GitHub App access and repository permissions are checked when the command runs. See [Project command approvals](PROJECT.md#configure-command-approvals).

## Draft pull requests

Field Service uses a repository-scoped token from the deployment App to push the workflow installation branch and create or update its pull request. This applies to scheduled maintenance and manual `./update.sh` runs when upstream publication is enabled. Grant the App installation access to the workflow repository with **Contents** and **Pull requests** write permissions. Changes under `.github/workflows/` also require **Workflows** write access. If the App cannot obtain those grants, Field Service stops upstream publication before pushing the branch.
When upstream publication is enabled, Field Service also uses the App to push any pending project workflow overrides. Grant the installation **Contents** write access to that checkout's GitHub repository. Field Service can fetch project settings before authentication, and checks the App grants for both pending publications before pushing either branch.

For GitHub publication through the Codex proxy, set `network.enabled: true` and allow `github.com` and `api.github.com` under `network.domains` in the project policy. Git pushes and PR creation use HTTP POST, which the proxy permits on allowed hosts. Codex puts the test commands and results under `## Verification` in each draft and includes the draft URLs in its named links. The launcher checks the open drafts and evidence before review. The Reviewer worker opens each PR and the launcher records the heads verified during review.

If a push or draft update fails, Codex reports the exact error on the card. The Coordinator fixes the cause or escalates it and returns the card to the Developer. Codex can resume the same checkout and finish publishing the draft and its test evidence. After review completes, the Coordinator verifies the accepted heads and marks drafts ready with `gh pr ready`.

## Optional repository-scoped test credentials

For an isolated repository accessible to the App, set `repository: OWNER/REPOSITORY` in the project workflow's `scratch-credentials.yaml`. On a named-worker card, put that repository in Worker links as the sole repository target. The launch environment gives managed HTTPS Git and `gh` a token limited to that repository, without alternate installation tokens. An explicit profile GitHub destination for that repository, including its `.wiki.git` remote, also uses a scoped token. Other destinations retain their existing credential behavior. Verify the App's GitHub permissions and the profile's shell command approvals before unattended writes.

### Run an ephemeral Hermes test with a worker credential

Start from a managed worker session with access to the disposable test repository. Use a fresh installation directory outside any Git checkout and install the candidate workflow normally, including the project schedule and command declarations. Keep the candidate checkout separate from the installation directory. Configure Hermes model access for the test profile and leave the deployment App wizard unused.

From the candidate checkout, start the test gateway with the session's managed credential.

```bash
python3 scripts/scratch_session.py \
  --home /path/to/isolated-test/.hermes-local \
  --repository OWNER/SCRATCH-REPOSITORY \
  -- hermes gateway run
```

The launcher uses the installation token already supplied as `GH_TOKEN` and verifies that the requested repository is on its GitHub installation list. The launcher writes the short-lived token to an owner-only file in the test home and removes it when the gateway exits. The installed wrapper uses it for HTTPS Git to the named repository and its Wiki. Use a trusted test home and trusted job content because the token retains its GitHub grants. Command approval, GitHub write permissions, and model authentication still apply.

Let the due job run, record its scheduler result, and use a fresh clone to verify any committed synthetic Wiki content. Stop the test gateway after collecting the result.
