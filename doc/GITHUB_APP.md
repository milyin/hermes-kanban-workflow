# Use the deployment GitHub App

When an App is configured, every installed profile uses it for ordinary `gh` and GitHub HTTPS `git` commands in the local Hermes terminal, including scheduled runs. Use HTTPS remotes such as `https://github.com/example/service.git`. The host obtains short-lived credentials for these commands and supplies an installation token when launching managed Codex. The PEM stays on the Hermes host. If authentication fails, the command reports the error and stops. GitHub attributes authenticated actions to the App bot. Git commits retain their recorded author and committer.

## Set up the installation

During interactive installation, choose to create an App, configure an existing App, or skip. If the workflow checkout already has App settings, choose `import` to supply a PEM without reentering them. Rerun `./install.sh init` in the installed template checkout to add or change an App later. Skipping keeps an existing configuration. Basic Kanban cards work without an App. The wizard guides you through GitHub in your browser. Updates and non-interactive installs skip the wizard.

1. Register an App under your account or organization, or open the settings for an existing App. Leave webhooks inactive for this workflow. Grant repository **Contents** and **Pull requests** read/write for draft PR publication. Grant **Workflows** write if the App publishes changes under `.github/workflows/`. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
2. In the App settings, choose **Install App** and **Only select repositories**. Select the repositories the workflow will publish to. [Install your own GitHub App](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app)
3. Generate or locate a PEM private key for the App. In the current GitHub interface, open **Credentials** → **Key pairs** and choose **New key**. Your GitHub account handles registration and installation in the browser. At runtime, the Hermes host uses the key to sign a JWT and request short-lived installation tokens. [Manage App private keys](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps) · [Authenticate as an App installation](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)
4. Return to the wizard and enter the App ID, slug and allowed repositories. Give it the path to a PEM already on the Hermes host, or defer key setup. If your browser downloaded the PEM to another machine, transfer it to the host before importing it. Keep the key outside Git and enter only its path. App publication becomes available once the host has a valid key and GitHub grants access.

The wizard saves only the public settings to `github-app.yaml` at the root of the installed `.hermes-kanban-project-workflow/` checkout and pushes the commit to the installation branch when a remote is configured. The slug omits the `[bot]` suffix.

```yaml
app_id: "123456"
slug: example-project-app
repositories: [example/service, example/component]
```

The runtime reads the current `github-app.yaml` when it authenticates. Commit edits to record them in Git. Ordinary commands use the installation’s full GitHub permissions and repository access. Repository-specific Git operations use the installation for the HTTPS remote. For `gh`, use `--repo OWNER/REPO` to choose a repository explicitly, especially from outside its checkout. Set the optional numeric `installation_id` to select the default for commands without a repository. Otherwise the first configured repository in alphabetical order selects the default. Managed Codex can use installations for the owners represented in `repositories`. The same list scopes review handoff and managed merge checks. [Project settings](PROJECT.md#edit-project-settings)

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

Give the App access to a disposable private repository. Run these read-only commands inside a fresh managed Codex run. After the app server stops, use `./session.sh CARD_ID` from the installation directory to reopen the same thread and repeat the commands inside Codex.

```sh
gh api --paginate /installation/repositories --jq '.repositories[].full_name'
git ls-remote --exit-code https://github.com/example/private-probe.git HEAD
```

In each session, verify that the installation repository list includes the private repository and Git returns its HEAD. A saved thread that requires the App reports an authentication error if the App is unavailable. These probes check managed Codex authentication.

## Configure Architect Wiki reporting

Enter the explicit HTTPS Wiki clone URL and the Wiki’s branch in the setup wizard, or pass `--wiki-url` and `--wiki-branch` to `install.sh init --non-interactive`. Setup stores these two public values in the local deployment and adds the literal command to Architect’s Hermes `command_allowlist`. Architect receives the command in its project context for scheduled and interactive sessions. The workflow loads it from the host at runtime, so Field Service can capture edits to the shared Architect prompt without capturing the deployment’s Wiki destination.

```sh
git push -- https://github.com/example/service.wiki.git HEAD:master
```

Use the command on its own from the Wiki checkout. The GitHub wrapper checks the destination again after Git applies URL rewrites. Setup displays the exact rule, reports missing App configuration or credentials separately, and leaves remote access for a live check. The Wiki’s source repository must be listed in the App settings and the App must have Contents write permission where you publish.

Rerun setup to keep or change the values. Enter `off` at the Wiki URL prompt or pass `--wiki-url off` to disable the feature. Setup removes the obsolete rule it added and preserves existing operator entries, including an identical rule already present when the feature was first configured. If you previously used the all-profile `approve-writes` command, remove its old entries from the profiles where you no longer want them using Hermes configuration. [Hermes approval configuration](https://hermes-agent.nousresearch.com/docs/user-guide/security#permanent-allowlist)

## Verify an Architect Wiki write

Use an explicitly authorized disposable repository and branch with an initialized Wiki and scoped GitHub App access. Ask the scheduled Architect run to clone the Wiki over HTTPS, commit a uniquely named report, push with its configured command, and read the report back from a fresh clone. Record any Hermes refusal before the command runs separately from a GitHub response returned by the Git transport. [GitHub App installation authentication](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-an-app-installation)

## Draft pull requests

For GitHub publication through the Codex proxy, set `network.enabled: true` and allow `github.com` and `api.github.com` under `network.domains` in the project policy. Git pushes and PR creation use HTTP POST, which the proxy permits on allowed hosts. Codex puts the test commands and results under `## Verification` in each draft, then reports those results and the draft links. The launcher checks the open draft and recorded evidence before review. The Developer passes the links to the Reviewer, who opens each PR on GitHub and records the head reviewed.

If a push or draft update fails, Codex reports the exact error on the card. The Coordinator fixes the cause or escalates it and returns the card to the Developer. Codex can resume the same checkout and finish publishing the draft and its test evidence. After review completes, the Coordinator verifies the accepted heads and marks drafts ready with `gh pr ready`.
