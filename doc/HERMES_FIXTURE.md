# Test a native Hermes installation with a local model

Use the fixture to check that an installed workflow can reach the native gateway and that the native scheduler can deliver an Architect prompt. The synthetic OpenAI-compatible provider and Hermes processes start from one command so they share the local network environment. The provider advertises a 64,000-token context window, Hermes' minimum, and answers with deterministic text. It never requests terminal calls.

## Prepare an installation

Install the workflow revision under test into a new directory outside any Git checkout. Use a local project workflow repository with no remote, select the local dashboard, and leave GitHub App setup unused. Use a runner with native Hermes and the workflow dependencies already provisioned, or with access to their dependency sources. The fixture uses the workflow virtual environment's Python and PyYAML.

After install or update, explicitly set `kanban.dispatch_in_gateway: false` in the fixture’s default profile config, and leave messaging adapters and Field Service publication disabled. Pause the one installed **Kanban Schedule Proxy** with `hermes -p default cron pause JOB_ID` in the fixture shell. Use `hermes -p default cron list` to see the ID. Stop any gateway already serving that fixture.

Invoke the harness from the workflow checkout containing `scripts/hermes_fixture.py`.

```bash
fixture=/absolute/path/to/fixture
"$fixture/.hermes-local/workflow-venv/bin/python" scripts/hermes_fixture.py \
  --home "$fixture/.hermes-local"
```

By default this runs one Architect chat and exits after receiving `Synthetic provider reachable.` Use `--hermes /path/to/launcher` if Hermes is outside `PATH`. If your provisioned launcher requires `HERMES_INSTALL_STATE_DIR`, set it to an absolute path dedicated to the fixture. The harness supplies a temporary user home, omits inherited API and GitHub credentials, and binds the provider to loopback. The runner must permit the fixture's Unix control socket and loopback TCP connections.

## Exercise the installed scheduler

In the fixture project workflow checkout, create `fixture-architect.md` containing this line.

```text
HERMES_FIXTURE_SCHEDULE
```

Create or replace the fixture project's `cron.yaml` with the following override. It keeps the shipped Strategic Plan element enabled and gives it a synthetic marker. The installed native proxy retains its regular five-minute cadence.

```yaml
jobs:
  strategic:
    schedule: "* * * * *"
    elements:
      plan:
        append_prompts: [fixture-architect.md]
      architect-memory: {enabled: false}
      coordinator-memory: {enabled: false}
      developer-memory: {enabled: false}
      reviewer-memory: {enabled: false}
  tactical: {enabled: false}
  operational: {enabled: false}
```

Commit these files to the local fixture project. Run the same command with `--scheduled`. After the direct connectivity probe passes, the harness resumes the native proxy, waits for a due Architect request bearing the marker, and checks the scheduler's recorded outcome. It prints the job ID and completion time, pauses the proxy, stops the gateway, and restores the original Architect configuration. On failure, inspect `hermes-fixture-gateway.log` in the deployment directory and the native receipt under `.hermes-local/cron/output/`.

The fixture is a local connectivity and scheduled-delivery check. A scratch Wiki write requires a separate publication test with the project-specific approval and an explicitly authorized GitHub credential.

## Exercise the installed Cron dashboard

Run this check on a fixture host with a provisioned native Hermes virtual
environment, Node.js, Chromium, and the `playwright-core` package. Point
`--chromium` at the browser executable and `--playwright` at the Node package
directory. Run the entire command through your project's fixture supervisor.

```bash
python3 scripts/cron_dashboard_fixture.py \
  --chromium /path/to/chrome \
  --playwright /path/to/node_modules/playwright-core
```

The check installs the workflow runtime package into disposable homes, starts
a loopback dashboard, gateway and synthetic model, and drives the Workflow UI
in Chromium. It verifies the one-off receipt, untouched scheduler bookkeeping,
and the next real proxy pass. The fixture uses local prompts and deletes the
temporary deployments at exit.

## Exercise project service deletion and cron recovery

Use the native Hermes Python environment with the Workflow requirements. The
fixture creates two disposable installations and schedules a script-only job
in each. It checks that a sessions-only gateway reports cron off, that a full
gateway produces successful ticks and job receipts after a forced exit, and
that removing one live installation stops its gateway and dashboard while the
other installation keeps scheduling.

```bash
python3 "$fixture_supervisor" run --owner developer --timeout 620 -- \
  "$hermes_python" scripts/tests/project_service_fixture.py
```

In a disposable Linux VM with a working systemd user manager and the main
Hermes gateway inactive and disabled, add `--systemd` to the fixture command.
That mode uses the real project service, waits for automatic crash recovery,
and verifies that the registered units skip fresh activation after deletion
while running and while stopped. The foreground mode uses the same service
entry point and starts the replacement explicitly. For a login or reboot
check, use a disposable deployment with the user manager configured for the
intended login or boot behavior. Record its unit name before deletion, then
check that the unit has no main PID, the registration marker stays absent,
and no jobs run after the user manager starts again.

## Exercise the installed profile history dashboard

Use a native Hermes launcher, Chromium, and a Python environment with the Workflow
requirements. The test deploys the current checkout into disposable state, runs a
local synthetic provider and gateway, and opens the installed dashboard in headless
Chromium. It exercises native turn hooks and seeded evidence across a date boundary,
including a Wiki receipt verified against a controlled snapshot and another turn's
unverified receipt. The lightweight Workflow suite also reads the report from a
real disposable Git repository through a controlled Wiki transport.

```bash
python3 scripts/tests/profile_history_browser.py \
  --hermes /absolute/path/to/hermes \
  --chromium /absolute/path/to/chrome
```

On managed test hosts, run that command through the project fixture supervisor so it
holds the shared slot for the full gateway, dashboard, and browser lifecycle.

## Replay a managed Codex takeover

Use the native Hermes Python environment and Codex CLI on the fixture host. The
source runtime must have a bound project with `codex-sandbox.yaml`,
`scratch-credentials.yaml`, and the deployment GitHub App configured. The Linux
host must allow native Unix sockets and loopback TCP. Choose an existing writable
state directory outside Git and `/tmp` so the outside-workspace write probe runs
outside Codex's writable temporary directories.

Run from the workflow checkout. Set `expected_head` to the full commit SHA shown
in the draft's verification and `replay_python` to the installed Hermes interpreter.

```bash
deployment=/absolute/path/to/managed/deployment
replay_python=/absolute/path/to/hermes/python
expected_head=TESTED_COMMIT_SHA
python3 "$deployment/.hermes-kanban-project-workflow/scripts/heavy_fixture.py" \
  run --owner developer --timeout 260 -- \
  "$replay_python" scripts/codex_takeover_fixture.py \
  --home "$deployment/.hermes-local" \
  --state-dir "$deployment/.hermes-local" \
  --expected-head "$expected_head"
```

The harness deploys the checkout into a private, disposable runtime and removes
it on exit. It creates a synthetic card with one scratch repository link, uses
the deployment App scoped to that repository, and checks GitHub with read-only
commands. A loopback model drives the same fixed probes during dispatch and both
takeovers. The replay verifies the original conversation, managed workspace and
networking, `never` approvals, transcript viewing during takeover, and exclusive
control before and after the scratch directory is removed. Each stage reports
its results and the command exits nonzero on a failure.
