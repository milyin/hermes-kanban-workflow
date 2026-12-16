# Hermes Kanban workflow specification

Hermes dispatches work, tracks assignments and dependencies, and moves one card through development and review. Linked issues, PRs, Wiki pages, and explicitly designated artifacts guide what workers implement and review. Workers pass task information through those records. Kanban tracks routing and delivery receipts.

## Roles

| Default profile | Work performed |
| --- | --- |
| `architect` | Runs strategic planning, setting priorities and recording scope and acceptance criteria in issues. |
| `developer` | Calls the named worker to implement, verify, and publish the task. |
| `reviewer` | Calls its own named worker to independently review the current deliverable. |
| `coordinator` | Runs tactical issue-to-card reconciliation and operational exception recovery, escalation, release, and archival. |

The configured tactical `cards` element reconciles prioritized issues and dependencies with the board. It updates existing cards and uses the workflow intake command to queue actionable issues that lack a card, with named links to the source records. Projects can assign the element to a different profile.

The Developer and Reviewer each run the worker named after their assigned profile. The launcher gets the agent, model, and prompt from that profile’s project settings and applies system defaults for omitted values. [Worker settings](PROJECT.md#configure-named-workers)

## Shared workflow maintenance

The project board and its roles own project work. Field Service owns maintenance of the installed workflow and publication to the shared workflow repository. Field Service records maintenance conflicts and proposals in its deployment-local state and requests operator action through its profile page. The shared upstream PR is the review record for a published maintenance draft. [Field Service operations](PROJECT.md#maintain-the-installed-workflow)

## Card links and worker results

The Hermes gateway claims and dispatches eligible Developer cards and Reviewer handoffs. Hermes waits for prerequisites, and Triage stays parked until an operator explicitly moves a card.

Summarize the intended outcome in the card title. In `## Worker links`, supply at least one typed Markdown link bullet. Repeat a type as needed and omit unused types (`Repository`, `Issue`, `Pull request`, `Wiki page`). Those links are both clickable in the card and the source of the worker’s structured input. The managed intake and edit commands write only canonical Worker links in the card body. Historical content remains available.

```markdown
## Worker links

- Repository: [example/service](https://github.com/example/service)
- Issue: [example/service#42](https://github.com/example/service/issues/42)
```

Worker links in card descriptions use Markdown only. Worker results returned to the launcher still use structured JSON.

The worker receives the configured prompt and current named links. The prompts define the purposes of those links. Use the linked issue or PR for scope and acceptance criteria. The Developer publishes drafts with ordinary Git and `gh`, includes test evidence in `## Verification`, and returns new draft links in its result. For other deliverables, publish the result or a durable reference in the linked issue or Wiki page before returning `ready`. Hermes can clean up scratch files when the card completes.

Before requeueing an older card, put its current scope in the linked issue or PR and add the Worker links section. The named worker starts its own session on its first dispatch and can reuse the card’s existing checkout.

The launcher validates the worker's JSON. Use `links: null` to keep the current links or provide a complete replacement on implementation handoff. A blocked result carries its exact diagnostic in the private run directory. The board receives a stable routing message.

- Developer `ready` records the verified draft, head, base, and Verification reference. Work without a PR uses a signed report on a linked issue or Wiki page.
- Reviewers publish signed reports with the supplied handoff heading and stamp. For PR work they leave a conversation comment on each reviewed PR. For other work they report on a linked issue or Wiki page. A stamp binds the verdict to the candidate, including the PR head, base branch and base commit. The launcher checks those values before and after the review and reads back the matching report before routing.
- Reviewer `approve_to_merge` and `approve_to_human_review` complete the card with the exact verdict, evidence reference, and reviewed heads. The runner restores the implementer association. `decline` verifies the published findings, records a receipt on the review run, and returns the card to the implementer through the native changes-requested transition. A verified interim stack stays blocked until retargeting.

### Worker and routing boundary

Named workers own substantive work in the linked records. The Developer implements or verifies the existing deliverable and returns `ready` with evidence, including for an unchanged draft. A verified Developer handoff proceeds independently of prior review recovery. The Reviewer worker independently assesses the exact candidate and publishes the project verdict. The Reviewer and Developer profiles and the runner perform administrative routing and must preserve that verdict. A worker returns `blocked` for a concrete task or execution obstacle and gives the specific decision or error.

The Hermes profiles and managed runner own administrative actions. The runner validates the result and linked evidence, then uses the native transition to send a verified `ready` handoff to independent review on the same card and PR. The gateway claims that work from Review. The runner applies verified Reviewer verdicts and returns requested changes to the recorded Developer. Ordinary handoffs proceed automatically. The surrounding profiles handle routing exceptions, recovery, and escalation. When an earlier correction belongs to a superseded delivery, the runner starts fresh review and preserves the published reports and run history. The separate release and merge checks still apply.

### Enforcement and recovery

The shared constraint applies to role prompts, named worker prompts, project overrides, and maintenance and recovery tools. Workflow design and review must check that every supported write preserves it. Keep routing codes, links, run IDs and candidate receipts in the board. Put project decisions and requests in the linked source, then use the managed transition. Use `roles.py alert CARD routing|publication|review` to flag a routing problem.

If publication or readback fails, retain the draft in the private worker session. A saved result is checked again on redispatch and the worker searches for the same report heading before publishing. Until readback succeeds, the card has a routing hold without a verdict. A receipt preceding a native changes-requested or stack transition proves only that the report was verified. The native run event establishes whether routing happened. Recovery cannot infer a verdict from historical board prose. Existing review history is retained.

The installed role plugin blocks direct native completion, changes requests, review requests, and free-text board writes through its tool hook. The managed launcher uses native transitions after verification. Direct native CLI, dashboard/API, other profiles without the plugin, automated native lifecycle events, and direct database access bypass that hook. Hermes core would need a board-level policy to cover those surfaces. In particular, privileged operators can still force native state changes.

For open PRs, the launcher reads the destination branch ref in the target repository before and after review. The reviewer checks the comparison between the pinned base and head commits. If the ref moves, preserve the existing report and request a fresh independent review of the new comparison.

The Reviewer worker uses `approve_to_merge` only after verifying that a documented human review accepted the prior candidate and confirming that every subsequent change is purely mechanical and preserves the reviewed behavior. The report links the human review and records the comparison. Managed release requires that verdict and separate operator approval. The Coordinator can mark a candidate with `approve_to_human_review` or a historical generic approval ready for human review. The destination branch ref must be readable and match the report at release verification and again just before merge. GitHub's merge request pins the head commit. The destination can still advance between the final ref read and GitHub processing the merge request. For a merged PR, closeout checks the reviewed head, target branch, and confirmed landing.

For release-branch integration, the Coordinator returns the same draft to the recorded Developer and pins the previous independent review and operator approval. The Reviewer compares the old head and base, changes in the new base, and the integrated candidate. The signed PR report binds that conclusion to the new head and base. A mechanical comparison can retain the original GitHub approval. A material finding authorizes dismissal of only the pinned approval, with the finding linked from the GitHub dismissal. If GitHub already dismissed it, the Coordinator records that disposition. An inconclusive finding holds release for investigation or fresh review and leaves approval history intact. After either hold is resolved, the next release needs fresh independent review and operator approval. Further integrations still require an approval issued after the finding.

Managed integration landing also verifies that the head contains the reviewed base and that GitHub enforces up-to-date required checks on a protected, non-rewritable release branch. The workflow holds the landing if it cannot verify that protection. It requests a direct merge of the verified head so the candidate cannot wait in a queue against a later base. The same GitHub review requirements and merge authorization still apply.


Card acceptance belongs to the independent Reviewer. Workflow cards use the native `local-only` contract even when they deliver a PR. Keep the candidate and reviewed head in the worker handoff. Do not treat repository CI as a second board acceptance gate; the Reviewer still checks explicit task requirements. Release and merge policy is separate.

For existing cards with a native repository or PR contract, the deployment operator can run `roles.py migrate-review-contracts CARD_ID [CARD_ID ...]`. Select only cards owned by this workflow. The command refuses active runs and audits the old contract without changing the card's lane, links, or review evidence.

## Managed worker admission

Codex and Copilot share a startup lock across boards and workflow installations run by the same Linux user. The launcher checks memory before launching a provider, including retries, saved-thread resumes, and Unsafe runs. It holds the lock through startup and leaves a five-second settling window before another startup can sample the host. Existing turns and the heavy-fixture lease operate independently.

Set these variables in the Hermes dispatcher environment to override the Linux defaults.

| Variable | Default | Admission check |
| --- | --- | --- |
| `HERMES_KANBAN_MIN_AVAILABLE_MIB` | `1024` | Defer below this amount of `MemAvailable` in `/proc/meminfo`. |
| `HERMES_KANBAN_MAX_MEMORY_PSI_AVG10` | `20` | Defer above this percentage in the `some avg10` field of `/proc/pressure/memory`. It measures time with at least one task stalled on memory. |

When one metric is unavailable or malformed, the launcher uses the other. When both are missing, the shared startup lock and settling window still apply. Swap occupancy does not affect admission.

A refusal returns `host_resource_pressure` with the measurements and the failed threshold. The launcher releases the card back to its claim lane and preserves the assignment, saved work, and failure budget. Hermes retries through its native infrastructure cooldown, which defaults to 300 seconds and uses `HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS`. Keep that cooldown positive for automatic retries under sustained pressure.

### Adaptive concurrency

On a file-config deployment with no existing administrator-managed config layer, set `HERMES_MANAGED_DIR="$HERMES_HOME/kanban-workflow/admission"` in the gateway's host environment before starting it. Use a Hermes version whose gateway reloads `kanban.max_in_progress` and the managed config overlay on each dispatch tick. The Schedule Proxy and named worker launchers inherit that host environment. Keep the directory exclusive to Workflow admission. Deployments with their own managed layer can continue to use the provider memory guard.

Set the healthy-host ceiling in the deployment's user config, for example `kanban.max_in_progress: 2`. A refusal on available memory or memory PSI applies a temporary cap of one across the deployment's boards through the native managed overlay. Startup-lock contention, startup spacing, and provider errors leave the policy alone. Hermes applies the overlay before making its next claims. A pair already claimed by Hermes can still reach the provider guard, and running work can finish. Named Workflow turns use a run lease to enforce the reduced cap while Hermes catches up. If the launcher cannot acquire or track the lease, it defers the turn through the same infrastructure cooldown without recording a memory refusal.

The Schedule Proxy checks recovery every five minutes. Restoring the configured ceiling requires ten minutes since the latest refusal, a successful solo named turn, and at least five minutes of healthy samples between proxy wakes. A Developer result of `ready` or a Reviewer verdict of `approve_to_merge`, `approve_to_human_review`, or `decline` qualifies after the launcher checks the result and any required handoff evidence. Healthy samples require both available memory at least 256 MiB above the admission floor and PSI at most half the refusal threshold. Missing samples or a gap longer than ten minutes restart the headroom check. Restoring the configured ceiling opens a 15-minute trial. Another refusal during the trial requires 30 quiet minutes before the next restoration.

Workflow writes only its private overlay. User config edits remain on disk and apply when the overlay lifts. Hermes treats the overlaid key as managed during that interval, so edit the user config file to change the ceiling while the temporary limit is active. The native `kanban.max_spawn` limit, including zero to pause claims, continues to apply during recovery. Disable the feature at the next gateway start by removing the deployment's `HERMES_MANAGED_DIR` override.

From the same host environment, run `"$HERMES_HOME/workflow-venv/bin/python" "$HERMES_HOME/kanban-workflow/code/host_admission.py" status` to see the phase, temporary limit, and observations. Use `tick` in place of `status` for a fresh recovery sample. Host scripts can import `AdmissionPolicy` from the installed `admission_policy.py` to use the same lock and report a refusal, sample recovery, or read the decision. Observation times are Unix seconds and must be fresh. The policy decision and native overlay publish together in one atomic replacement.

Result corrections and Copilot preflight wait up to 15 seconds for admission, within their existing timeout. If a correction is deferred, the launcher records the pending format correction and keeps the original provider session available for the automatic retry. On redispatch it resumes that session with the correction prompt. For Copilot, the resumed prompt has shell access denied and uses the model credential without publication credentials.

The launcher saves valid corrected output before handoff verification. If verification or routing fails, a requeued worker uses that output and checks the current handoff evidence again. The saved output is retired after the native board accepts the handoff. A newly verified Developer handoff also retires any correction checkpoint from an earlier delivery, so the reviewer starts a fresh review. If admission defers that fresh review, the old Codex transcript stays viewable until the replacement thread starts.

## Operator sessions

Run `./session.sh WORKER CARD_ID` from the installation directory. The launcher selects the named worker on the bound board or the board passed with `--board BOARD`.

For Codex, the launcher displays persisted user and assistant messages and follows new messages during a live run. Multiple viewers can connect at once without taking a lease or affecting handoff. Press Ctrl-C to leave a live view. A finished transcript exits after display. If history is missing, verify the board, card, and worker and check the deployment’s Codex history.

For Codex, add `--take` to give one operator exclusive interactive control until they exit. Live attachment keeps the running worker's permissions. Reopening a stopped worker's thread uses the current project sandbox, the card's Unsafe setting for the recorded role, and the same GitHub App credential scope as a dispatch. The launcher checks the active Codex permissions and approval policy before opening the terminal. If Hermes cleaned up the scratch directory, the launcher recreates it empty at the verified card path. Recover any needed checkouts from the linked repositories or draft PRs. If the saved thread is archived or the workspace cannot be verified, `--take` reports why it is unavailable. Use the command without `--take` to read the transcript. Connections submit no automatic message. Start the dialogue by entering your own message.

Both worker prompts require the worker to record agreed changes to scope and acceptance criteria in the linked issue or PR during the dialogue. After an operator attaches to an active run, the launcher waits until the operator disconnects and the thread is idle. It parks the card for operator routing and discards the automated verdict. The operator moves the card to Ready after the discussion. The next Developer run reads the updated external context. A standalone conversation leaves routing with the operator.

For Copilot, the launcher displays the saved final response from the most recent dispatch once it completes. Interactive control with `--take` is available only for Codex.

## Publication and closeout

After review reaches Done, the Coordinator checks the accepted heads and bases and uses `gh pr ready` to mark drafts ready. Managed merges require operator authorization for the target branch, human approval of the exact reviewed head, mergeability, and passing checks. After merge, the Coordinator verifies delivery and archives the card. Local deliverables can finish at review once their results are durable.

The named worker owns publication. If publishing fails, keep the failing command and exact error in the saved run. The Coordinator resolves or routes the cause on the same card. The Developer can reuse its checkout and existing draft.

For stacked work, record the approved branch, base, and predecessor in the linked issue or PR. The workflow verifies the internal review and exact predecessor commit. After the predecessor merges, the Developer integrates the final base, retargets the existing draft, and returns `ready` after verifying it. The runner routes the verified handoff for fresh review.
