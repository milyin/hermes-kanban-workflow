# Card Workflow API v1

Proposed contract for independent design review. The current workflow still
uses the native and administrative interfaces listed below.

## Scope and existing clients

The workflow routes work. The native Hermes gateway initially dispatches it and the
native board stores it. A card identifies linked work. Requirements, decisions and
evidence stay in the linked records, where the people responsible for them can read
and verify their provenance.

| Existing operation | v1 client and operation |
| --- | --- |
| Tactical intake and duplicate checks | Coordinator uses `list_cards`, `create_card`, `assign_profile`, `set_priority`, and `add_dependency`. Include archived cards when checking for previous work. |
| Strategic planning and status checks | Planning profiles use `list_cards` or `get_card` and read the linked records. Project memory remains separate. |
| Native claim and result settlement | The trusted adapter observes claims. The runner submits `request_review`, `record_review`, or `record_wait` against its own active dispatch. |
| Operational board pass | Coordinator reads cards and typed waits, acknowledges attention, and resolves waits whose wake conditions were verified. |
| Operator decision | Coordinator requests an operator action and records the resolution against linked evidence. Operators retain independent native administration. |
| Stalled worker and review | Coordinator diagnoses and recovers one settled dispatch using the scoped recovery interface. |
| Stack continuation and authorized PR rework | Coordinator uses `resume_stack` or `return_for_rework` after existing publication, provenance and approval checks. |
| Accepted PR, external merge or local-only delivery | Coordinator uses `deliver_reviewed`, `record_delivery`, and `archive_delivered`. The current release checks and merge receipts remain authoritative. |

The old board-list, board-show, edit, comment, attach, native CLI and arbitrary
status operations provide no routine API capability. There is no general board
query. A project can add a command when it can name the workflow, authorized
actor and transition.

## Requests and responses

[The v1 JSON Schema](card-workflow-v1.schema.json) defines the closed request
and response envelopes. The transition and authorization rules below apply
after schema validation. Where a command takes a `verification` token, the
trusted transport resolves it to verified evidence for the card, command,
candidate and principal. A caller cannot turn a report URL or an arbitrary
token into a verified receipt.

The adapter issues opaque persistent card IDs. Existing native IDs may remain
as opaque legacy IDs. Clients must store the exact value and must not parse it.
A card belongs to one project. Lookups and parents are scoped to that project.
`profile` is a configured canonical profile identifier.

A request has this structure.

```json
{
  "version": 1,
  "command": "assign_profile",
  "card": "t_01234567",
  "revision": "opaque-revision",
  "key": "opaque-client-request-key",
  "input": {"profile": "dev-a"}
}
```

All fields are closed. Unknown fields, unsupported command values, incorrectly
typed values and out-of-scope references fail validation. `create_card` omits
`card` and `revision`. Queries omit `key` and `revision`. A successful
mutation returns `version` and a typed receipt with the card identity, resulting
revision and state. A replay returns the original receipt. Read current state
with `get_card`.

A status contains `id`, `revision`, `state`, `implementer`, `assignee`,
`reviewer`, `dependencies`, `sources`, `wait`, `attention` and
`review`. Unset singular fields are null. Dependencies are card IDs. Sources
are objects with `kind` and a canonical `url`, with kinds `repository`,
`issue`, `pull_request` and `wiki_page`. Source URL validation follows the
existing Worker links policy and rejects comment permalinks. A review names
`verdict`, `reviewer`, `evidence` and the candidate. A candidate is a set of
PR pins with URL, full head SHA, target branch and full base SHA, or an issue-only
delivery bound to a verified implementation receipt. Evidence references point
to verified reports and may include comment permalinks as typed references.
`list_cards` returns the same projection using an opaque cursor and optional
state and source filters. It never includes native bodies, comments, attachments,
events, run summaries or free-text explanations.

`reconciliation_required` is a nondispatchable state for a retained card with
ambiguous routing or evidence. The Coordinator can open attention on it and
request scoped recovery. New writes that would depend on the missing evidence
fail until the card reconciles.

`wait` contains a code, a return phase, and a typed wake condition where known.
Examples include a predecessor card, a UTC retry time and pending evidence.
`attention` identifies an open notice with a routing code or an operator
request. Internal notices can coexist with a wait. Only an operator request
projects as `operator_action_required`. An explanation is optional input on
wait, attention, recovery or escalation commands. It is bounded, write-only
through the API, stored in the operator-only record and kept out of native
comments, responses, logs accessible to clients and diagnostics. The escalation
also requires an action code and a typed reference to the concrete request in a
linked source. Explanations have no effect on transitions, filtering or routing.

| Error | Meaning |
| --- | --- |
| `unsupported_version` | Select a supported version. |
| `invalid_request` | Validate request shape and field values. |
| `forbidden` | The trusted caller lacks the capability. |
| `card_unavailable` | No card visible under this identity. |
| `stale_revision` | Read current state before deciding on a new command. |
| `idempotency_conflict` | A command key was reused for different inputs. |
| `invalid_transition` | The state, ownership or wake condition precludes this command. |
| `evidence_required` | Existing evidence checks did not verify the required record. |
| `reconciliation_required` | A recorded effect is ambiguous or an administration action changed a protected field. |
| `temporarily_unavailable` | The backend is unavailable. Retry with the same key. |

An error returns the version and a fixed code. It can name a schema field from
the contract. It never interpolates user input or native diagnostics.

## Actors and transitions

The transport supplies the principal. A profile string in a request does not
grant authority. Trust the installed role mapping at execution time, the
dispatcher-provided claim inside the runner, and the operator identity inside
the administrative path. An ordinary Developer or Reviewer can inspect their
assigned work and return a result to the runner. Only the runner invokes
claim-bound transitions on a verified result.

| Actor | Capability |
| --- | --- |
| Coordinator profile | Project projection, intake, assignment, wait and attention management, operator requests, verified delivery operations. |
| Planning profile | Project projection. |
| Developer and Reviewer profiles | Assigned-card projection and managed dispatch. The named worker submits a result and linked evidence to its runner. |
| Managed runner | Read the dispatch scope and settle only its current claim. |
| Coordinator recovery session | Inspect and execute a single scoped stalled-card recovery. |
| Operator | Independent administration and linked decisions. Use recovery reconciliation to reflect manual changes in the workflow. |

An accepted review and an authorized release are distinct. A Reviewer owns the
verdict. The runner verifies the linked report against the exact implementation
receipt or head and destination-branch commit before submission.

| Command or backend event | Preconditions | Effect |
| --- | --- | --- |
| `create_card` | Coordinator supplies a short label, a work source and a stable intake key. All dependencies exist in this project. | Create one `pending_assignment` card or return the existing receipt. |
| `assign_profile` | Coordinator selects a configured implementation profile for a settled implementation card. | Record the implementer and assignee. Use `queued` or `waiting` according to dependency readiness. |
| `set_priority`, `add_dependency` | Coordinator edits settled backlog. A dependency must be same-project and acyclic. | Update routing priority or re-evaluate the dependency wait. |
| Adapter claim | Eligible `queued` or `awaiting_review` card. | Move to `implementing` or `reviewing`, bound to the exact claim and assigned profile. |
| `request_review` | Runner owns the `implementing` claim, verified delivery exists, and a distinct configured Reviewer can take it. | Set `awaiting_review`, keep the implementer and temporarily assign the Reviewer. |
| `record_review` | Runner owns the `reviewing` claim and verifies the Reviewer and exact candidate. | `changes_requested` restores the implementer and dependency gating. `approved` restores the implementer and sets `accepted`. A verified stacked acceptance enters a prerequisite wait for explicit stack continuation. |
| `record_wait` | Runner settles its own claim, or Coordinator manages a settled unfinished card. | Set `waiting` with typed reason, wake condition and resume phase. Keep the assignee for that phase. |
| `raise_attention`, `acknowledge_attention` | Runner or Coordinator records a known attention code. Coordinator acknowledges the recorded notice. | Update the internal notice only. |
| `resume_wait` | Coordinator verifies wake condition on a settled wait. | Restore eligible phase. Keep dependency holds and resume review with the recorded Reviewer. |
| `request_operator_action` | Coordinator records a linked concrete request on a settled unfinished card. | Set `operator_action_required` with a saved return phase. |
| `resolve_operator_action` | Coordinator verifies the linked operator resolution. | Clear the request and re-evaluate the saved phase and prerequisites. |
| `resume_stack`, `return_for_rework` | Existing stack or rework checks verify predecessor, exact candidate and any required operator authorization. | Resume the recorded implementer on the same candidate. Retain historical review; obtain fresh review for any changed candidate. |
| `deliver_reviewed`, `record_delivery` | Existing release or external-delivery verification confirms the exact reviewed candidate, fresh operator authorization where required, and current destination. | Record the verified delivery. |
| `archive_delivered` | All required delivery and dependency checks pass, or Coordinator verifies a settled obsolete backlog disposition in its linked source. | Set `archived` and retain evidence. |
| `reconcile_recovery` | Scoped recovery receipt matches the card and diagnosed condition. | Reproject the resulting workflow state and close the recovery. Preserve review history and block ambiguous changes for reconciliation. |

Transitions outside their listed preconditions fail, including a direct status
write, a verdict from an implementation claim, an assignment during a live
claim, a self-review and a release without operator authorization. An adapter
observation can reflect that a backend claim ended, but it cannot invent a
delivery, verdict or operator decision.

## Concurrency and recovery

Scope idempotency keys to project and principal. Use a digest of the normalized
command and all inputs including revision and explanation. Record the digest and
receipt durably, and resolve replays before the revision check. Keep stable
intake keys across principals and archive boundaries. Serialize decisions
affecting the same card. An operation that changes dependencies also obtains
the adapter's graph transaction. Revisions must advance after any change that
affects preconditions, including native claims or changes in parent readiness.

For native writes that support composition, commit the effect and receipt in
the same SQLite write transaction. Native completion helpers have post-commit
side effects and own their transactions. Use a durable intent for these
operations and provide their native claim precondition. After a crash, inspect
the exact run, outcome and evidence before committing the receipt. An unchanged
precondition permits a retry. A proven effect permits receipt reconstruction.
An ambiguous effect requires reconciliation. Never retry by forcing an
unmatched claim or copy a previous verdict onto a new candidate.

Separate operator administration from agent execution. An installation using
same-user host terminal tools or host-mode workers needs a separate isolation
layer. A protected deployment runs the adapter and the operator interface on
the trusted side. Routine profiles use mediated tools for project work and
never receive a privileged shell, a gateway credential or a native dashboard
credential. When a named worker needs shell access, launch it with filesystem,
process and network restrictions enforced outside model-controlled code.
The scratch checkout and linked-source access remain available through the
managed worker policy. An installed host-mode or Unsafe preset requires migration
to a compatible sandbox or an isolated host-mode identity before cutover.

Restrict the installed profiles, schedules, per-turn overrides and delegated
tools at runtime. Test native tool invocation, filesystem and CLI access to all
boards, gateway control sockets, dashboard routes and the ability to spawn a
second Hermes client. A dashboard or API available to the operator must
independently authenticate that identity. Enforce these controls at runtime.

For explicit stalled-card recovery, bind native inspection and allowlisted
actions to one card, the observed native revision and the recovery reason code.
Authorize only a trusted Coordinator recovery session, expire and consume its
capability, and record entry, the actor, action and resulting revision. Reject
claims that have moved or resumed since inspection. Reconciliation must come
through the workflow API and retain the same card identity, linked evidence and
historical verdicts. Ordinary and scheduled turns have no direct native access.
They can record internal attention and use typed status or wait operations.

The recovery grant belongs to the protected launcher and cannot be requested
from an ordinary turn or selected with a command-line role argument. Store the
native diagnostics in the protected audit record and return a typed recovery
receipt. Operator explanations remain outside the API in recovery as well.

## Examples

An intake turn supplies an issue and repository reference in `create_card`, then
assigns an implementation profile against the returned revision. The gateway
claims it from the implementation queue. When the runner reads back the
Developer's signed, candidate-bound evidence, it requests independent review.
The Reviewer claims and publishes a verified changes-requested report. The runner
submits the verdict against that review claim, routing back to the original
Developer. The second handoff and review bind to the new candidate. Approval
sets `accepted`, pending any separately authorized release.

A scheduler observes a settled review waiting on publication. The Coordinator
reads the linked evidence and records internal attention if the evidence is
missing. If a valid publication exists but the native dispatch stalled, an
explicit recovery session inspects that card and the settled claim. Recovery
rechecks that the evidence and candidate match, applies only the scoped repair,
then reconciles the receipt. A changed claim aborts the recovery. If only the
operator can act, the Coordinator records the specific request in the linked
source and uses `request_operator_action` with its reference.

```json
{
  "version": 1,
  "command": "reconcile_recovery",
  "card": "t_01234567",
  "revision": "pending-recovery-revision",
  "key": "reconcile-request-1",
  "input": {"recovery": "verified-recovery-receipt"}
}
```

An optional operator explanation includes a PR comment permalink. The operator
can inspect the explanation from the private administrative record. The receipt,
typed status and history contain no explanation, and the native task comments
contain no explanation or permalink. The native dispatch guard has no
explanation-derived input.

## Cutover and rollback

1. Inventory all managed profiles and schedules, dormant legacy cards, active
   claims, pending publications, review candidates and operator holds. Check the
   installed confinement and operator access before changing dispatch.
2. Pause new claims and scheduled writes. Let active claims complete against
   their existing runner. Export a consistent board backup plus protected
   workflow receipts, evidence, workspaces and project configuration. Leave the
   existing native card IDs, rows, links and historical events in place.
3. Build projections of retained cards from their native routing fields and
   typed evidence. Recover demonstrable assignment and review provenance.
   Treat ambiguous cards as reconciliation cases and preserve existing holds.
   Never import unstructured comments as explanations, wait codes or review
   evidence. Compare assignments, dependencies, distinct Reviewer identities,
   current claims and review pins before admitting a new write.
4. Switch all normal entry points together. Verify effective tool access using
   ordinary and scheduled turns, then enable claims and schedules. A failed
   boundary check keeps dispatch closed. Preserve access for the operator and
   verify scoped recovery before enabling it.
5. For rollback, pause claims and settle active work again. Retain native writes
   and their evidence made since cutover. Roll back the installed client and
   adapter only after preserving routing effects and reapplying any managed
   holds that the previous version cannot read. Restoring a pre-cutover database
   in place would lose newer activity. Hold the backed-up copy separately and
   use it to reconcile discrepancies.
