"""Allowlisted Workflow configuration inventory. Private values stay on the host."""

import os
import stat

from board_settings import board_settings
from command_approvals import OWNERSHIP, SETTINGS as APPROVALS, desired_approvals, read_allowlist, read_owned_approvals
from copilot_runner import HOST_SETTINGS, LOGIN_TOKEN, MANAGED_SETTINGS, TOKEN_PATH
from deployment import configured_board
from field_service_settings import SETTINGS as FIELD_SERVICE, directions
from github_app import PROJECT_KEY, read_project_config
from github_signature import INSTALLATION_NAME_ENV
from hermes_dashboard import AUTOSTART_ENV, PORT_ENV, dashboard_autostart, parse_port, read_dashboard_settings
from profile_github import scratch_repository
from profile_names import profile_directory
from project_policy import project_repositories, read_yaml
from roles import DEFAULT_IMPLEMENTER
from runtime_packages import check_parents, info, read_file
from upgrade_configuration import AUTHORIZATION, PREREQUISITES, read_upgrade_authorization
from worker import worker_prompt_paths
from worker_sandbox import DEFAULT_POLICY, POLICY_PATH, validate_policy
from worker_settings import CODEX_MODEL_FILE, read_worker, resolve_worker
from workprompts import WORKPROMPTS_ROOT_FILE, filename


PRIVATE = "Configured (redacted)"


def presence(path):
    details = info(path)
    return PRIVATE if details else "Absent"


def protected(read):
    try:
        return read()
    except (OSError, ValueError):
        return "Unavailable. Inspect the source on the host."


def inherited(exists, default="Inherited"):
    return "Override" if exists else default


def app_key_state(home):
    # Report local file metadata without opening the PEM or testing remote access.
    path = home / PROJECT_KEY
    check_parents(home, path)
    details = info(path)
    if details is None:
        return "Absent"
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid()
            or details.st_mode & 0o077 or details.st_nlink != 1):
        return "Present with invalid file metadata. Inspect on the host."
    return "Present (redacted). Key validity unverified."


def allowlist_state(home, profile, installed, declarations):
    entries = read_allowlist(home, profile) if installed else None
    if entries is None:
        effective = "Profile not installed"
    else:
        effective = f"{len(entries)} entries (redacted)" if entries else "Empty"
    if declarations is None:
        coverage = "Declarations unavailable"
    elif not declarations.get(profile):
        coverage = "No commands declared for this profile"
    elif entries is None:
        coverage = "Unavailable until the profile is installed"
    else:
        declared = declarations[profile]
        matched = len(set(declared).intersection(entries))
        coverage = f"{matched} of {len(declared)} declared commands present (redacted)"
    return {"native allowlist": effective, "declared command coverage": coverage}, "Native profile config"


def inventory(home, checkout, profiles):
    rows = []

    def add(name, scope, sources, apply, read):
        value, origin = protected(read), "See source"
        if isinstance(value, tuple):
            value, origin = value
        rows.append({"name": name, "scope": scope, "sources": sources, "effective": value,
                     "origin": origin, "apply": apply})

    def project_file(name):
        return read_yaml(checkout / name) if checkout else None

    def project_group(name, validate):
        if project_file(name) is None:
            return "Not configured", "Default"
        return (PRIVATE if validate(home) else "Empty"), "Override"

    def local_file(path):
        path = home / path
        check_parents(home, path)
        if info(path) is None:
            return False
        read_file(path)
        return True

    def sandbox():
        configured = project_file(POLICY_PATH)
        policy = validate_policy(DEFAULT_POLICY if configured is None else configured)
        network = policy["network"]
        return {"version": policy["version"], "filesystem": policy["filesystem"],
                **{key: network[key] for key in ("enabled", "direct", "allow_local_binding")},
                "domains": PRIVATE if network["domains"] else "Empty"}, inherited(configured is not None, "Runtime default")

    add("Project checkout and installation branch", "Installation",
        [f"Runtime/{WORKPROMPTS_ROOT_FILE}", "Runtime/kanban-workflow/installation-id", "Project/.git/config"],
        "Bind a new installation with `./scripts/workflow install init` from the retained workflow checkout. "
        "Use `git branch --show-current` in the project checkout to inspect its branch.",
        lambda: (PRIVATE, "Installation binding") if checkout else ("Unbound or unavailable", "No usable binding"))
    add("Board and scratch workspace routing", "Installation",
        ["Project/board.yaml · board", "Runtime/kanban/boards/<board>/board.json"],
        "Set board in Project/board.yaml and run `./workflow update` from the installation root. "
        "Restart the gateway and dashboard after active turns finish.",
        lambda: (configured_board(home), inherited("board" in (project_file("board.yaml") or {}))))
    add("New-card and default review routing", "Project",
        ["Installed code/roles.py · DEFAULT_IMPLEMENTER", "Installed code/board.yaml · review_profile",
         "Project/board.yaml · review_profile"],
        "Use Default review profile above. New review requests read the working override. "
        "Existing review assignments keep their recorded profile. To persist it in project history, commit Project/board.yaml.",
        lambda: ({"new card": DEFAULT_IMPLEMENTER, "default review": board_settings(checkout).get("review_profile")},
                 inherited("review_profile" in (project_file("board.yaml") or {}))))
    add("Legacy model override comment authors", "Project",
        ["Installed code/board.yaml · model_override_comment_authors", "Project/board.yaml · model_override_comment_authors"],
        "Edit model_override_comment_authors in Project/board.yaml on the host. Review the trust list before committing. "
        "The legacy comment model reader checks it on the next dispatch.",
        lambda: (PRIVATE if board_settings(checkout).get("model_override_comment_authors") else "Empty",
                 inherited("model_override_comment_authors" in (project_file("board.yaml") or {}))))
    add("Worker filesystem and network policy", "Project",
        ["Project/codex-sandbox.yaml", "Installed code/worker_sandbox.py · DEFAULT_POLICY"],
        "Review and edit Project/codex-sandbox.yaml on the host. Commit the reviewed policy. "
        "New worker launches read the working policy. Inspect profile and card controls for any explicit Unsafe override.",
        sandbox)
    add("Repository routing and release gates", "Project",
        ["Project/repositories.yaml · operator, repositories (path, source_url, base_branch, final_branch, approvers, required_checks)"],
        "Edit Project/repositories.yaml on the host and run `./workflow install check` from the installation directory. "
        "Confirm branch protections and access in GitHub separately.",
        lambda: project_group("repositories.yaml", lambda runtime: any(project_repositories(runtime).values())))
    def app():
        if checkout:
            config = protected(lambda: PRIVATE if read_project_config(home) is not None else "Not configured")
            return {"App configuration": config, "local key": protected(lambda: app_key_state(home))}, "Project binding"
        legacy = home / "kanban-workflow/github-app.yaml"
        if info(legacy) is None:
            return {"App configuration": "Absent", "local key": "Absent"}, "No project binding"
        return {"App configuration": PRIVATE, "local key": "Inspect private_key in the legacy configuration on the host"}, "Legacy installation"

    add("GitHub App publication and key", "Project and host",
        ["Project/github-app.yaml · app_id, slug, installation_id",
         f"Runtime/{PROJECT_KEY}", "Runtime/kanban-workflow/github-app.yaml (legacy without project binding)"],
        "Follow doc/GITHUB_APP.md. Have the administrator install the App on the authorized repositories "
        "and provision the key using `./scripts/workflow install init` from the retained checkout. "
        "Verify installation access in GitHub.",
        app)
    add("Publication attribution", "Publishing process",
        [f"Workflow host environment · {INSTALLATION_NAME_ENV}", "System hostname (fallback)"],
        f"Run `printenv {INSTALLATION_NAME_ENV}` in the shell that launches the publisher. Set "
        f"`export {INSTALLATION_NAME_ENV}=YOUR_PUBLIC_NAME` there or add the variable to the gateway service environment. "
        "Relaunch publishing processes and restart the gateway after active turns finish. Leave the variable "
        "unset or blank to use the system hostname. The chosen name appears in GitHub publications.",
        lambda: ({"default": "System hostname (redacted)",
                  "publishing environment override": "Unknown. The dashboard cannot inspect the publisher environment."},
                 "Workflow host environment, then system hostname"))
    add("Synthetic scratch credential scope", "Project", ["Project/scratch-credentials.yaml · repository"],
        "Have the host administrator configure the authorized scratch repository in scratch-credentials.yaml. "
        "Limit the credential to that repository and use synthetic data.",
        lambda: project_group("scratch-credentials.yaml", scratch_repository))
    def approval_record(path, read):
        if info(home / path) is None:
            return "Absent"
        return protected(lambda: PRIVATE if read(home) else "Empty")

    declarations = protected(lambda: desired_approvals(home) if checkout else {})
    if not isinstance(declarations, dict):
        declarations = None
    add("Command approvals and upgrade authorization", "Project and installation",
        [f"Project/{APPROVALS}", f"Runtime/{OWNERSHIP}", f"Runtime/{AUTHORIZATION}"],
        "Declare exact commands in Project/command-approvals.yaml. For an explicit upgrade opt-in, run "
        "`./workflow update --approve-command='EXACT COMMAND'` from the installation root. Verify remote access separately.",
        lambda: ({"declarations": "Unavailable" if declarations is None else PRIVATE if declarations else "None declared",
                  "setup records": approval_record(OWNERSHIP, read_owned_approvals),
                  "upgrade consent": approval_record(AUTHORIZATION, read_upgrade_authorization)},
                 "Project declarations and installation-local records"))
    installed_profiles = {entry["profile"] for entry in profiles if entry["installed"]}
    for profile in sorted(installed_profiles | (declarations or {}).keys()):
        native = profile_directory(home, profile).relative_to(home) / "config.yaml"
        add("Native command allowlist", f"Profile · {profile}",
            [f"Runtime/{native.as_posix()} · command_allowlist", f"Project/{APPROVALS} · {profile}"],
            f"On the host run `hermes -p {profile} config get command_allowlist --json` to inspect native entries. "
            "Project declarations and consent records are separate. Verify remote access separately.",
            lambda: allowlist_state(home, profile, profile in installed_profiles, declarations))
    add("Upgrade executable prerequisites", "Project", [f"Project/{PREREQUISITES} · executables"],
        "Declare executable names and administrator instructions in upgrade-prerequisites.yaml. "
        "Run `./workflow update` from the installation root to report missing executables using the deployment PATH.",
        lambda: (PRIVATE, "Override") if project_file(PREREQUISITES) is not None else ("None declared", "Default"))
    add("Field Service directions", "Installation", [f"Runtime/{FIELD_SERVICE} · upstream, downstream",
                                                       "Installed source/.git/config · hermes.templateUpstream"],
        "Review `./scripts/workflow install init --help` in the retained workflow checkout. Use its explicit Field Service "
        "direction flags and restart the gateway after active turns finish. See doc/WORKFLOW.md for upstream setup.",
        lambda: (directions(home), inherited(info(home / FIELD_SERVICE) is not None, "Both disabled by default")))

    def dashboard():
        saved = read_dashboard_settings(home / "dashboard.env") if local_file("dashboard.env") else {}
        return ({"port": parse_port(saved[PORT_ENV]) if PORT_ENV in saved else "Unset (autostart skipped)",
                "saved autostart": "On" if dashboard_autostart(saved) else "Off",
                "autostart default": "On when a port is configured",
                "autostart source": "Saved override" if AUTOSTART_ENV in saved else "Default",
                "launch environment override": "Unknown. Check the launching shell.",
                "access": "Local" if saved.get("HERMES_DASHBOARD_ACCESS") == "local" else "SSH",
                "SSH host, user and ports": PRIVATE if any(key.startswith("HERMES_DASHBOARD_SSH_")
                                                          or key == "HERMES_DASHBOARD_FORWARD_PORT"
                                                          for key in saved) else "Inherited from the launching shell"},
                "Saved settings. Launch environment can override these.")
    add("Dashboard launch and access", "Installation and launch shell",
        ["Runtime/dashboard.env · HERMES_DASHBOARD_PORT, _ACCESS, _SSH_HOST, _SSH_USER, _SSH_PORT, _FORWARD_PORT",
         f"Runtime/dashboard.env · {AUTOSTART_ENV}",
         f"Launch shell · {AUTOSTART_ENV}, other HERMES_DASHBOARD_* settings, SSH_CONNECTION"],
        "Edit Runtime/dashboard.env from the host, exit the running dashboard, and re-enter the installation shell. "
        f"Run `printenv {AUTOSTART_ENV}` in the shell that launches Hermes before it loads the saved settings. "
        "Set the value to 0 to disable autostart or 1 to enable it. "
        "Use the SSH forwarding command printed by env.sh.",
        dashboard)

    def native_dispatch():
        path = home / "config.yaml"
        settings = (read_yaml(path) or {}).get("kanban", {}) if local_file("config.yaml") else {}
        if not isinstance(settings, dict):
            raise ValueError
        return {key: settings[key] if type(settings.get(key)) is bool else "Inspect with Hermes config get"
                for key in ("auto_decompose", "review_dispatch", "dispatch_in_gateway")}, "Installed config and native defaults"
    add("Native Kanban dispatch", "Default Hermes profile",
        ["Runtime/config.yaml · kanban.auto_decompose, kanban.review_dispatch, kanban.dispatch_in_gateway"],
        "Run `hermes -p default config get kanban.dispatch_in_gateway --json` in the installation shell "
        "to check the native value. Run `./workflow update` to reconcile Workflow-managed dispatch, then restart the gateway.",
        native_dispatch)
    add("Deployment Codex default model", "Installation", [f"Runtime/kanban-workflow/{CODEX_MODEL_FILE}"],
        "Edit the single model ID in this file on the host. Named workers without an override resolve it on the next dispatch.",
        lambda: (read_file(home / "kanban-workflow" / CODEX_MODEL_FILE)[0].decode().strip(), "Installed default")
        if local_file(f"kanban-workflow/{CODEX_MODEL_FILE}") else ("Missing. Run setup.", "Unavailable"))
    add("Provider credentials and worker CLI configuration", "Host and profile",
        ["Runtime/.env, auth.json, credentials/, profiles/<profile>/.env and auth.json",
         "Runtime/codex/config.toml and auth.json", f"Runtime/{TOKEN_PATH} or gateway {LOGIN_TOKEN}",
         str(MANAGED_SETTINGS), str(HOST_SETTINGS)],
        "Manage Hermes and Codex login from the installation shell. For Copilot, provision the deployment "
        "credential on the host and run `./workflow setup worker PROFILE --check`. Restart the gateway after environment changes.",
        lambda: ("Redacted. Inspect readiness using the host tools.", "Host and profile configuration"))
    add("Shared worker instructions", "Installed code",
        [f"Installed code/worker-prompts/{p.name}" for p in (worker_prompt_paths("developer")[0],
            worker_prompt_paths("developer")[1], worker_prompt_paths("reviewer")[1])],
        "Submit shared prompt changes through the workflow repository and run `./workflow update` to install them.",
        lambda: ("Contents redacted", "Shipped defaults"))

    for entry in profiles:
        profile = entry["profile"]
        location = profile_directory(home, profile).relative_to(home)
        native = f"Runtime/{(location / 'config.yaml').as_posix()}"
        soul = f"Runtime/{(location / 'SOUL.md').as_posix()}"
        section = f"Profile · {profile}"
        add("Native Hermes model, provider, tools and adapters", section, [native, soul],
            f"Use the native Hermes profile settings or `hermes -p {profile} config get model --json` to inspect the model. "
            "Edit SOUL.md on the host. Restart long-running profile processes if their configuration changed.",
            lambda: ({"profile": "Installed" if entry["installed"] else "Not installed",
                      "config": PRIVATE if entry["installed"] else "Absent",
                      "SOUL.md": presence(home / location / "SOUL.md")}, "Profile settings"))
        add("Named worker agent, model, host mode and extra prompt", section,
            [f"Project/{profile}/worker.yaml · agent, model, host_mode, prompt",
             f"Runtime/kanban-workflow/{CODEX_MODEL_FILE}"],
            f"Use the Codex model control above or run `./workflow setup worker {profile} --agent AGENT --model MODEL` "
            f"from the installation root. Use `./workflow setup worker {profile} --check` to validate an existing Copilot preset. "
            "For extra instructions, edit the prompt field in Project/<profile>/worker.yaml on the host. "
            "Changes apply to new dispatches. Commit worker.yaml to persist it in project history.",
            lambda: worker_value(home, checkout, profile))
        add("Committed project prompt", section, [f"Project/{filename(profile)} at HEAD"],
            "Use the profile's Commit project prompt control above. The commit is local. "
            "New turns resolve it from HEAD. Use the host checkout to inspect or publish history.",
            lambda: ("Unavailable", "Unavailable") if entry["prompt"] is None else
            (PRIVATE, "Committed project override") if entry["prompt"]["committed"] else ("No prompt", "Default"))
    return rows


def worker_value(home, checkout, profile):
    settings = read_worker(checkout, profile)
    try:
        if settings.get("agent", "codex") == "codex" and "model" not in settings:
            default = home / "kanban-workflow" / CODEX_MODEL_FILE
            if info(default) is None:
                raise FileNotFoundError
            read_file(default)
        agent, model, _, host_mode = resolve_worker(home, profile)
    except FileNotFoundError:
        agent, model, host_mode = settings.get("agent", "codex"), "Codex default file missing", False
    return {"agent": agent, "model": model, "host_mode": host_mode,
            "prompt": PRIVATE if settings.get("prompt") else "No extra prompt",
            "model source": inherited("model" in settings)}, inherited(bool(settings))
