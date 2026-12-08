# Hermes Kanban workflow specification

The workflow uses the standard Hermes dispatcher and one card from development through review. It supports repository work, PRs, and tasks with other deliverables. The read-only template supplies the base profiles, managed skills and shared card workflow. A separate repository for project workflow prompts supplies the project’s adaptations for each role. Each card identifies the work and its deliverables.

## Scratch cards

Hermes creates a scratch directory for each card and launches the assigned worker there. The Developer runs Codex, which clones the repositories the task needs inside that directory and reads their `AGENTS.md` files. Retries reuse the card's directory. The Reviewer checks linked PRs and non-PR deliverables. Before completing the card, preserve results as PRs, attachments, or durable links so Hermes can remove the directory.

## Default profiles

| Hermes profile | Work performed |
| --- | --- |
| `architect` | Reads approved project documents, plans technical work and files Triage cards. |
| `coordinator` | Routes existing cards, resolves or escalates blockers, and handles final merges and archival. |
| `developer` | Implements and tests the card in a dedicated Codex session. |
| `reviewer` | Reviews the deliverable in native Hermes with a fixed model configured on the profile. |

A profile can participate in any workflow step by configuration or card assignment. Each profile receives its committed `<profile>/prompt.md` from the installed project workflow checkout. Those instructions specialize the shared workflow within the role’s existing permissions. For example, the Coordinator can adapt how it handles project-specific blockers and handoffs. Changes to shared responsibilities belong in the template. Commit role adaptations to record them in the workflow checkout’s history. For sandbox or App settings, use the default Hermes profile from the project shell when you want Hermes to make and commit an explicit edit. [Project settings](PROJECT.md#edit-project-settings)

The developer uses its configured Hermes model to manage Codex. When launching a Codex run, the launcher checks for a standalone `model: MODEL` line in the card description, then the operator's latest standalone `model: MODEL` comment, then the Codex default chosen during installation. An empty operator comment containing only `model:` clears the comment override. If Codex rejects an override, the launcher retries once with the configured default.

## Intake and workspace

The operator creates a free-form card in the Kanban dashboard or CLI and assigns a developer. The developer reads the card and checks that it contains a clear task or issue link and enough context to act. Repository work needs an identifiable repository and branch. For a GitHub issue card, the developer identifies the repository from the issue path and checks its default branch if the card gives no starting branch. If the card asks to update a PR, the developer verifies the PR and its actual head repository and branch, including forks. If anything essential is missing, ambiguous, or conflicting, the developer blocks the card with a specific question before starting Codex. The operator can clarify the card and unblock it.

The Developer runs `codex_runner.py run CARD_ID RUN_ID --instruction-file TASK_FILE`, with the task and relevant excerpts in a Markdown file. Describe the expected work and any existing PR, required base, or predecessor in that file. Hermes owns the card's workspace and its cleanup. Codex prepares the needed checkouts inside that workspace and preserves deliverables as card attachments or durable links.

Codex returns its summary, test results, and a list of published PR URLs. A local deliverable has an empty list. The launcher passes the PR links to the Reviewer. The Reviewer examines each live PR head and records the head reviewed. The effective input and run results stay in the card's local run directory.

## Multi-repository work

An approved project can span several repositories. Codex uses the task and project guidance to choose the checkouts and publishes PRs using the project's approved bases. When a GitHub App is configured, the launcher supplies the deployment installation’s credentials to ordinary Git and `gh` commands. The workflow verifies reported PRs against the configured repositories and branches.

Include each PR link in the handoff. The Reviewer can inspect the diff on GitHub or check out the PR locally.

## Codex session and operator access

The launcher starts a Codex app server on a private Unix socket for each Developer run and reopens the card’s saved thread when it exists. The Developer selects verbatim excerpts from the task, governing documents, and feedback. For ordinary rework and session recovery, the launcher reuses the saved plan when the Developer supplies only a Markdown instruction file. A resumed turn receives only new or changed excerpts and any updated checkout instructions. Codex implements, verifies, and publishes the work, then returns the results and PR links to the Developer for the Kanban handoff.

The Coordinator diagnoses stalled runs using card and launcher evidence. It corrects verified configuration problems within project authority, retries temporary failures once the cause has cleared, and uses `hermes_restart_codex_session` when a fresh Developer session can resolve the failure. The Developer supplies the relevant task context, keeps the saved plan and checkout, and verifies the exact candidate before publishing to any existing draft. The original thread and run evidence remain available for inspection.

To open a card’s Codex session, run `./session.sh CARD_ID` from the installation directory. It uses the bound board by default and accepts `--board BOARD`. It connects to the live server when available and resumes the latest saved thread once the worker releases the card lock. After workspace cleanup, the saved conversation opens read-only.

A live connection lets the operator watch, steer, or continue the conversation in the same thread. The launcher delays the handoff until the operator has disconnected and all active turns have finished. It then closes the server before verifying the result. On cancellation the launcher interrupts the active turn. A supervisor stops the Codex process group when the launcher exits, including after a crash, and holds the card lock through cleanup.

## Handoff and review

When a card needs more testing or draft evidence, return it to the Developer through Kanban. For an evidence-only handoff already in flight, review its test receipts against the exact draft head and pinned dependencies.

In a project deployment, Codex uses ordinary `git` and `gh` commands to open or update draft PRs under the GitHub App identity. The launcher supplies authentication and passes along the PR links. The Developer’s native `kanban_request_review` records them in References before handing the card to the Reviewer. The Reviewer checks every published head and uses native `kanban_request_changes` to return a revision directly to the Developer. After review completes, the Coordinator checks the accepted heads and bases and uses `gh pr ready` to mark the drafts ready.

A coordinator merge requires authorization for the repository and final branch, current human approval for the exact reviewed head, mergeability and passing checks. Use `hermes_return_merge_conflict` to return a verified conflict on a Done card to its Developer. After merge, `hermes_archive_delivered_card` verifies that each accepted PR landed on its intended final branch before archiving the card. An operator merge follows the same archive reconciliation. Genuinely local deliverables can finish at review with their evidence attached.

If publishing fails, Codex reports the command and error. The Coordinator fixes the cause or escalates it, records what was learned, and returns the card to the Developer so Codex can publish from its checkout. If only the card’s References writeback fails, address that error before using the `references` command to record the already verified links.

For older runs that saved a tested commit without publishing it, return the card to the Developer with the saved checkout and test evidence. Codex verifies the commit and finishes the draft.

Summarize the result in `kanban_request_review`. Use the card’s review destination or the default in the project workflow’s `board.yaml`. For rework, use the reviewer already recorded on the card. Include the PR links or the local deliverable. If the requested result is missing, block with a concrete reason.

When the worker’s network policy blocks a required host, the Developer names the host and asks the operator to allow it under `network.domains` in the installed project workflow checkout’s `codex-sandbox.yaml`. If outbound access is disabled, the request also specifies `network.enabled: true` and `network.mode: full`. A proxy response that explicitly refuses an HTTP method identifies a proxy policy failure. An HTTP 403 alone needs the original Git or GitHub diagnostic to establish the cause. The next worker launch reads saved policy changes. A running worker keeps its current permissions.

The Reviewer assesses the live PRs or the local deliverable. For PRs, the review records the exact heads accepted in `approved_prs`. The Coordinator checks those heads on GitHub before marking a draft ready or merging.

- **Approved.** Call `kanban_complete`. A PR card is Done once it passes review.
- **Fixable problem.** Call `kanban_request_changes` with specific findings. Hermes returns the card to the developer for a fresh run in the card's scratch directory.
- **Unclear requirement or disputed decision.** Block the card with a specific question for the operator.

### Temporary PR bases

For a stacked PR, include the predecessor in the task and have Codex use `kanban/PREDECESSOR_CARD_ID` as the base. The launcher verifies that the predecessor is a direct dependency with an independently reviewed PR and checks that the child head contains the verified predecessor commit.

The Reviewer may record interim findings on the dependent card. Once it is otherwise acceptable, block it for final retargeting so Hermes keeps the checkout. After the predecessor merges, the Coordinator can use `role_evidence.py resume-stack CARD_ID` to return the blocked card to the Developer. Ask Codex to integrate the final base, retarget the existing draft with `gh pr edit PR_URL --base BRANCH`, and report its URL. The launcher verifies the predecessor merge before the Developer requests a fresh review.

## Installation and updates

Use the [project deployment guide](PROJECT.md) to initialize the Architect, Coordinator, Developer and Reviewer profiles and update the managed role files independently of the project. The operator configures Hermes and Codex authentication separately and supplies repository access when the task requires it.
