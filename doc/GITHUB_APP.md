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

The runtime reads the current `github-app.yaml` when it authenticates. Commit edits to record them in Git. Ordinary commands use the installation’s full GitHub permissions and repository access. Set the optional numeric `installation_id` to select the deployment’s installation explicitly. Older configurations use the installation for the first repository in the alphabetically sorted list. The `repositories` list also scopes the workflow’s review handoff and managed merge checks. [Project settings](PROJECT.md#edit-project-settings)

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

In each session, verify that the installation repository list includes the private repository and Git returns its HEAD. A saved thread that requires the App reports an authentication error if the App is unavailable. These probes are independent of the unattended GitHub write opt-in.

## Opt in to unattended GitHub writes

From the project shell, the deployment operator can add Hermes’ Git and GitHub write approval rules to all installed profiles.

```sh
"$HERMES_KANBAN_HOME/workflow-venv/bin/python" \
  "$HERMES_KANBAN_HOME/kanban-workflow/profile_github.py" approve-writes
```

This adds rule names to each profile’s `command_allowlist`, preserving existing entries and approval modes. It covers the scheduled Wiki push `git push origin HEAD:master` and other Git and GitHub writes that Hermes flags. Hermes matches Git push rules by command and ref, so the rules also apply when a remote such as `origin` points to another Git host. GitHub repository permissions and branch rules still apply. Remove the added entries from the deployment’s profile configs to revoke the approvals. After adding a profile directly in Hermes, refresh the workflow to install its terminal setup and repeat the opt-in if the new profile should receive the approvals. [Hermes approval configuration](https://hermes-agent.nousresearch.com/docs/user-guide/security#permanent-allowlist)

## Verify an Architect Wiki write

Use a disposable repository with Issues enabled and an initialized Wiki. Give the deployment App Issues write and Contents write on that repository. From an Architect run, create an issue or comment and check its author for the App’s `[bot]` login. `gh api /installation/repositories --jq '.repositories[].full_name'` can also confirm the installation’s repository access.

Run a scheduled Architect test that clones the disposable Wiki over HTTPS, commits a uniquely named report, pushes to the Wiki’s current default branch, and reads the report back from a fresh clone. Record any Hermes refusal before the command runs separately from a GitHub response returned by the Git transport. GitHub documents installation tokens for HTTPS Git access. Wiki write support remains unverified by this workflow’s live tests. [GitHub App installation authentication](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)

## Draft pull requests

Allow `github.com` and `api.github.com` in the project’s Codex network policy so `git` and `gh` can publish. Codex reports the draft links in its result. The Developer passes those links to the Reviewer, who opens each PR on GitHub and records the head reviewed.

If a push or draft update fails, Codex reports the exact error on the card. The Coordinator fixes the cause or escalates it and returns the card to the Developer. Codex can resume the same checkout and finish publishing the draft and its test evidence. After review completes, the Coordinator verifies the accepted heads and marks drafts ready with `gh pr ready`.
