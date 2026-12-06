# Publish project work as a GitHub App

Codex uses ordinary `git` and `gh` commands to publish tested work and open or update the card’s draft pull requests. The launcher supplies temporary App authentication for the card’s writable repositories. GitHub attributes those actions to the App bot. Pushing a Git commit preserves its recorded author and committer.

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

The publisher reads the current `github-app.yaml` when it runs. Commit edits to record them in Git. The App’s GitHub installation grants, repository allowlist and project delivery rules all apply. [Project settings](PROJECT.md#edit-project-settings)

If you deferred the key, rerun interactive `init` and choose `import`. You can also provision it manually from a local PEM in the project shell. The installer stores imported keys in the same private host directory (mode `0700`) with file mode `0600`.

```sh
install -d -m 0700 "$HERMES_KANBAN_HOME/kanban-workflow/credentials"
install -m 0600 /path/to/app.pem "$HERMES_KANBAN_HOME/kanban-workflow/credentials/github-app.pem"
```

From the project shell, check the installation on each PR publication target.

```sh
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/github_app.py" check example/service
"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/github_app.py" check example/component
```

The check requests a short-lived installation token with Contents and Pull requests write access scoped to one repository. Publication uses the configured App and stops if App authentication fails.

## Draft pull requests

The Developer run receives short-lived App installation tokens for the approved PR repositories. The App private key stays in the launcher. Allow `github.com` and `api.github.com` in the project’s Codex network policy so `git` and `gh` can publish. Codex reports the draft links in its result. The Developer passes those links to the Reviewer, who opens each PR on GitHub and records the head reviewed.

If a push succeeds but draft creation is interrupted, Codex can resume the same checkout and finish the draft. If draft evidence needs repair, the Coordinator can return the card through Kanban so the Developer can verify the published head and update the draft. Review completion makes accepted heads ready for the human operator.
