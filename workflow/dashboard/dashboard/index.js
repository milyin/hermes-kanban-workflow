(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  const { createElement: h, useEffect, useState } = SDK.React;
  const { Card, CardHeader, CardTitle, CardContent } = SDK.components;

  function table(title, headers, rows, empty) {
    return h(Card, null,
      h(CardHeader, null, h(CardTitle, null, title)),
      h(CardContent, { className: "overflow-x-auto" },
        rows.length === 0 ? h("p", null, empty) :
          h("table", { className: "w-full text-left text-sm", "aria-label": title },
            h("thead", null, h("tr", null, headers.map((header) =>
              h("th", { key: header, scope: "col", className: "px-3 py-2" }, header)))),
            h("tbody", null, rows.map(([key, ...cells]) =>
              h("tr", { key, className: "border-t align-top" }, cells.map((cell, index) =>
                h("td", { key: headers[index], className: "px-3 py-2" }, cell))))))));
  }

  const settingsURL = "/api/plugins/hermes-kanban-workflow/settings";

  function SettingsEdit({ label, setting, profile = null, state, refresh }) {
    const [draft, setDraft] = useState(null);
    const [busy, setBusy] = useState(false);
    const [feedback, setFeedback] = useState(null);
    const local = setting === "soul";
    const prompt = setting === "prompt";
    const soul = setting === "soul";
    const review = setting === "review";
    const multiline = prompt || soul;
    const value = draft?.value ?? state?.value ?? "";
    const edit = (value) => setDraft(value || local ? { value, version: draft?.version || state.version } : null);
    const canApply = draft && (soul || value.trim()) && (!local || value !== (state?.value ?? ""));
    if (!state?.version) return local ? h("p", null, label + " is unavailable.") : null;

    async function apply(next, version) {
      setBusy(true);
      setFeedback(null);
      try {
        const saved = await request(settingsURL, "PUT", { setting, profile, value: next, version });
        await refresh(saved);
        setDraft(null);
        setFeedback({ text: local ? "Saved. The next fresh profile turn reads this setting."
          : prompt ? "Committed locally at " + saved.revision + ". New turns use this revision. Push from the host if needed."
          : "Effective value is " + saved.effective +
            ". New dispatches read the working file. Commit it from the host to save it in project history." });
      } catch {
        setFeedback({ failed: true, text: "The settings update could not be verified. Reload and check the source before retrying." });
      } finally {
        setBusy(false);
      }
    }

    return h("form", { className: "space-y-2", onSubmit: (event) => {
      event.preventDefault();
      if (canApply) apply(value, draft.version);
    } },
      review ? select(label, value, [["", "Choose an installed profile"], ...naturalOptions(state.choices)], edit, busy) :
        h("label", { className: "flex flex-col gap-1 text-sm" }, label,
          h(multiline ? "textarea" : "input", { className: fieldClass, value, disabled: busy, autoComplete: "off",
            maxLength: multiline ? 65536 : 200, rows: multiline ? 6 : undefined, spellCheck: false,
            onChange: (event) => edit(event.target.value) })),
      local && h("p", { className: "text-sm" }, h("code", null, state.source)),
      h("div", { className: "flex flex-wrap gap-2" },
        h("button", { className: buttonClass, disabled: busy || !canApply },
          soul ? "Save SOUL" : prompt ? "Commit project prompt" : "Save default review profile"),
        !local && !prompt && state.override && h("button", { type: "button", className: buttonClass, disabled: busy,
          onClick: () => apply(null, state.version) }, "Restore inherited review profile")),
      feedback && h("p", { role: feedback.failed ? "alert" : "status", className: "break-all text-sm" }, feedback.text));
  }

  function inventoryValue(value) {
    return typeof value === "object" && value !== null
      ? h("dl", null, Object.entries(value).map(([field, detail]) =>
          h(SDK.React.Fragment, { key: field }, h("dt", { className: "font-medium" }, field),
            h("dd", { className: "mb-1" }, String(detail)))))
      : String(value ?? "Unconfigured");
  }

  function Settings() {
    const [data, setData] = useState(null);
    const [failed, setFailed] = useState(false);
    const refresh = async () => setData(await SDK.fetchJSON(settingsURL));
    useEffect(() => {
      let active = true;
      SDK.fetchJSON(settingsURL).then(
        (result) => { if (active) setData(result); },
        () => { if (active) setFailed(true); },
      );
      return () => { active = false; };
    }, []);

    return h("div", { className: "space-y-4" },
      failed ? h("p", { role: "alert" }, "Workflow settings are unavailable. Reload to try again.") :
        !data ? h("p", { role: "status" }, "Loading workflow settings…") :
          h(SDK.React.Fragment, null,
            h("p", null,
              h("a", { href: "#cron", className: "underline" }, "Manage Cron schedules and runs"), " · ",
              h("a", { href: "/cron", className: "underline" }, "Open native Cron for the installed proxy")),
            !data.bound && h("p", { role: "status" }, "The project checkout is unbound or unavailable."),
            h(Card, null, h(CardHeader, null, h(CardTitle, null, "Default review routing")),
              h(CardContent, { className: "space-y-2" }, data.routing
                ? h(SDK.React.Fragment, null,
                    h("p", null, "Effective profile ", h("code", null, data.routing.effective || "Unconfigured"),
                      " · " + (data.routing.override ? "Project override" : "Inherited")),
                    h("p", { className: "text-sm" }, "Project/board.yaml · inherited value " + (data.routing.default || "Unconfigured")),
                    h(SettingsEdit, { label: "Default review profile", setting: "review", state: data.routing, refresh }))
                : h("p", null, "Review routing is unavailable. Inspect Project/board.yaml."))),
            h(Card, null, h(CardHeader, null, h(CardTitle, null, "Profiles")),
              h(CardContent, { className: "space-y-3" },
                h("p", { className: "text-sm break-all" }, "Project prompt commit ", data.revision || "Unavailable"),
                data.profiles.map(({ profile, installed, worker, prompt }) => h("details",
                  { key: profile, className: "space-y-3 rounded border p-3" },
                  h("summary", { className: "cursor-pointer font-medium" }, profile + (installed ? "" : " · Not installed")),
                  installed && h("a", { href: "/config?profile=" + encodeURIComponent(profile),
                    className: "text-sm underline" }, "Open Hermes profile config"),
                  worker && h(ProfileWorker, { profile, state: worker, refresh }),
                  h("p", { className: "text-sm" }, h("code", null, "Project/" + profile + "/prompt.md"),
                    !prompt ? " · Committed state unavailable" : prompt.committed ? " · Committed text redacted" : " · No committed text"),
                  prompt?.version && h("p", { className: "text-sm" },
                    "Paste the complete replacement. To view or restore a previous version, use the project checkout on the host."),
                  h(SettingsEdit, { label: "Project prompt replacement", profile, setting: "prompt", state: prompt, refresh }))))),
            table("Settings inventory", ["Setting", "Scope and source", "Effective value", "Origin", "How to apply"],
              data.inventory.map(({ name, scope, sources, effective, origin, apply }) => [
                scope + "/" + name, name,
                h("div", null, scope, h("ul", null, sources.map((path) =>
                  h("li", { key: path }, h("code", null, path))))),
                inventoryValue(effective), origin,
                h("p", null, apply.split("`").map((part, index) => index % 2 ? h("code", { key: index }, part) : part)),
              ]))));
  }

  const cardsURL = "/api/plugins/hermes-kanban-workflow/cards";
  const fieldClass = "rounded border bg-background px-2 py-1 text-sm";
  const buttonClass = fieldClass + " cursor-pointer disabled:opacity-50";
  const linkLabels = {
    repositories: "Repository",
    issues: "Issue",
    pull_requests: "Pull request",
    wiki_pages: "Wiki",
  };
  const roles = [["developer", "Developer"], ["reviewer", "Reviewer"]];

  function select(label, value, options, change, disabled = false) {
    return h("label", { className: "flex flex-col gap-1 text-sm" }, label,
      h("select", { className: fieldClass, "aria-label": label, value, onChange: (event) => change(event.target.value), disabled },
        options.map(([key, text]) => h("option", { value: key, key }, text))));
  }

  function naturalOptions(entries) {
    return [...new Set(entries)].sort().map((entry) => [entry, entry || "Unassigned"]);
  }

  function request(url, method, data) {
    return SDK.fetchJSON(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
  }

  function effectiveUnsafe(value, defaults) {
    return value.unsafe ?? ((value.agent || defaults.agent) === defaults.agent && defaults.unsafe);
  }

  const unavailableCatalog = { status: "unavailable", models: [], effort_syntax: [] };

  function useWorkerCatalog(agent) {
    const [result, setResult] = useState(null);
    useEffect(() => {
      let active = true;
      SDK.fetchJSON("/api/plugins/hermes-kanban-workflow/model-catalog/" + encodeURIComponent(agent)).then(
        (catalog) => { if (active) setResult({ agent, catalog }); },
        () => { if (active) setResult({ agent, catalog: unavailableCatalog }); },
      );
      return () => { active = false; };
    }, [agent]);
    return result?.agent === agent ? result.catalog : { ...unavailableCatalog, status: "loading" };
  }

  function choiceField(label, value, options, placeholder, change, limit) {
    return h("div", { className: "space-y-1" },
      select(label + " suggestions", "", [
        ["", "Choose a suggestion"], ["clear", placeholder],
        ...options.map(([id, name], index) => ["pick" + index, name || id]),
      ], (choice) => {
        if (choice === "clear") change("");
        else if (choice) change(options[Number(choice.slice(4))][0]);
      }),
      h("label", { className: "flex flex-col gap-1 text-sm" }, label,
        h("input", { className: fieldClass, value: value || "", placeholder, maxLength: limit,
          autoComplete: "off", spellCheck: false, onChange: (event) => change(event.target.value) })));
  }

  function modelSuggestion(entry) {
    return [entry.id, entry.id + (entry.recommended ? " (recommended)" : "")];
  }

  function catalogNotice(status) {
    return {
      loading: "Loading model suggestions…",
      stale: "Model suggestions are stale. Manual entry is available.",
      partial: "Some model or effort capabilities are unavailable.",
      unavailable: "Model discovery is unavailable. Enter values manually.",
    }[status];
  }

  function WorkerFields({ label, value, defaults, effective, codexDefault, change, disabled, profilePreset = false }) {
    const agent = value.agent || defaults.agent;
    const sameAgent = agent === defaults.agent;
    const catalog = useWorkerCatalog(agent);
    const inheritedModel = sameAgent ? defaults.model : agent === "copilot" ? "auto" : codexDefault;
    const inheritedEffort = sameAgent ? defaults.effort : null;
    const model = value.model || inheritedModel;
    const fusion = agent === "copilot" && model?.toLowerCase() === "fusion";
    const auto = agent === "copilot" && model?.toLowerCase() === "auto";
    const match = catalog.models.find((entry) => entry.id === model);
    const levels = fusion ? catalog.fusion_tiers || [] : auto ? [] : match?.efforts ?? catalog.effort_syntax;
    const defaultEffort = !fusion && !auto && catalog.status !== "stale" ? match?.default_effort : null;
    const effortLabel = fusion ? "Fusion routing tier" : "Reasoning effort";
    const effortPlaceholder = inheritedEffort ? "Inherit (" + inheritedEffort + ")" :
      fusion ? "Copilot default routing tier" : "Default effort" + (defaultEffort ? " (" + defaultEffort + " advertised)" : "");
    const access = sameAgent && defaults.unsafe ? "Unsafe" : "Managed";
    function changeAgent(nextAgent) {
      const updated = { ...value, agent: nextAgent || undefined };
      if (profilePreset && (nextAgent || defaults.agent) !== agent) delete updated.unsafe;
      change(updated);
    }
    const savedFusion = effective?.agent === "copilot" && effective.model?.toLowerCase() === "fusion";
    const savedAuto = effective?.agent === "copilot" && effective.model?.toLowerCase() === "auto";
    const savedMatch = effective?.agent === agent && catalog.status !== "stale"
      ? catalog.models.find((entry) => entry.id === effective.model) : null;
    let savedEffort = "Default effort" + (savedMatch?.default_effort ? " (" + savedMatch.default_effort + " advertised)" : "");
    if (savedFusion) savedEffort = effective.effort ? "Fusion routing tier " + effective.effort : "Fusion default routing tier";
    else if (savedAuto && effective.effort) savedEffort = "Configured effort " + effective.effort + " (Auto requires default)";
    else if (effective?.effort) savedEffort = "Requested effort " + effective.effort;

    return h("fieldset", { className: "space-y-2 rounded border p-3", disabled },
      h("legend", { className: "px-1 font-medium" }, label,
        defaults.profile && h("span", { className: "ml-2 text-sm text-muted-foreground" }, defaults.profile)),
      h("div", { className: "flex flex-wrap gap-3" },
        select("Worker", value.agent || "", [
          ["", "Inherit (" + defaults.agent + ")"], ["codex", "Codex"], ["copilot", "Copilot"],
        ], changeAgent),
        choiceField(profilePreset ? "Worker model" : "Model", value.model, catalog.models.map(modelSuggestion),
          "Inherit (" + (inheritedModel || "worker default") + ")", (model) => change({ ...value, model }), 200),
        choiceField(effortLabel, value.effort, levels.map((level) => [level, level]), effortPlaceholder,
          (effort) => change({ ...value, effort }), 64),
        select("Worker access", value.unsafe == null ? "" : String(value.unsafe), [
          ["", profilePreset ? "Default (managed)" : "Inherit (" + access + ")"], ["false", "Managed"],
          ["true", "Unsafe (Hermes host access)"],
        ], (mode) => change({ ...value, unsafe: mode === "" ? undefined : mode === "true" }))),
      catalogNotice(catalog.status) && h("p", { className: "text-sm" }, catalogNotice(catalog.status)),
      fusion && h("p", { className: "text-sm" }, "The routing tier controls model selection. The routed model determines its reasoning effort."),
      auto && h("p", { className: "text-sm" }, "Copilot Auto uses default effort. The routed model determines its reasoning effort.",
        catalog.status !== "stale" && catalog.auto_default_route &&
          " Advertised default Auto preference " + catalog.auto_default_route + "."),
      !fusion && !auto && !match?.efforts && levels.length > 0 &&
        h("p", { className: "text-sm" }, "These are CLI levels. Model-specific support is unavailable."),
      effective && h("p", { className: "text-sm" }, "Effective worker " + effective.agent + " · " +
        (effective.model || "Worker default model") + " · " + savedEffort + " · " +
        (effective.unsafe ? "Unsafe" : "Managed")));
  }

  function workerValues(value) {
    return Object.fromEntries(Object.entries(value).filter(([, field]) => field !== undefined && field !== ""));
  }

  const progressLabels = {
    provider_started: "Provider started", assistant_message: "Assistant message",
    command_completed: "Command completed", file_change: "File change completed",
    tool_completed: "Tool completed", command_active: "Active command verified",
    result_received: "Result received",
  };

  function elapsedTime(seconds) {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor(seconds / 60) % 60;
    return hours ? hours + "h " + minutes + "m" : minutes ? minutes + "m " + seconds % 60 + "s" : seconds + "s";
  }

  function LongRunning({ run, board, card, stop, busy }) {
    const last = run.last_progress;
    return h("div", { className: "space-y-2 rounded border p-3 text-sm" },
      h("p", { className: "font-medium" }, "Long-running · " + elapsedTime(run.elapsed_seconds) + " elapsed"),
      h("p", null, last
        ? "Last verified progress · " + progressLabels[last.kind] + " · " +
          new Date(last.at * 1000).toLocaleTimeString() + " · " + elapsedTime(last.age_seconds) + " ago"
        : "Waiting for verified progress"),
      h("p", null, "You can leave the worker running or view the session from the installation directory."),
      h("code", null, "./session.sh " + card.assignee + " " + card.id + " --board " + board),
      h("div", null, h("button", { type: "button", className: buttonClass, disabled: busy, onClick: stop },
        "Stop worker")));
  }

  function CardConfiguration({ card, board, codexDefault, refresh }) {
    const [edit, setEdit] = useState(null);
    const [busy, setBusy] = useState(false);
    const [message, setMessage] = useState(null);
    const url = cardsURL + "/" + encodeURIComponent(card.id);
    const configuration = edit ? edit.value : card.configuration;
    const changed = edit && JSON.stringify(edit.value) !== JSON.stringify(edit.expected);

    function change(role, settings) {
      const cleaned = workerValues(settings);
      const next = { ...configuration };
      if (Object.keys(cleaned).length) next[role] = cleaned;
      else delete next[role];
      setEdit({ value: next, expected: edit ? edit.expected : card.configuration });
      setMessage(null);
    }

    async function apply(event) {
      event.preventDefault();
      const unsafe = roles.filter(([role]) => effectiveUnsafe(configuration[role] || {}, card.defaults[role]) &&
        JSON.stringify(configuration[role]) !== JSON.stringify(edit.expected[role]));
      const approved = unsafe.length > 0 && window.confirm(
        "Allow " + unsafe.map(([, label]) => label).join(" and ") +
        " to run with Hermes host access on " + card.id + "?");
      if (unsafe.length && !approved) return;
      setBusy(true);
      try {
        await request(url, "PUT", { board, configuration, expected: edit.expected, approve_unsafe: approved });
        await refresh();
        setEdit(null);
        setMessage({ text: "Worker settings apply on the next dispatch. Reopening a stopped Codex thread also uses the current Unsafe setting. Live sessions keep their current permissions." });
      } catch (error) {
        setMessage({ text: error.message, error: true });
      } finally {
        setBusy(false);
      }
    }

    async function relaunch() {
      setBusy(true);
      try {
        const result = await request(url + "/relaunch", "POST", { board, status: card.status });
        await refresh();
        setMessage({ text: "Relaunch accepted. Card moved to " + result.status + "." });
      } catch (error) {
        setMessage({ text: error.message, error: true });
      } finally {
        setBusy(false);
      }
    }

    async function stop() {
      if (!window.confirm("Stop the managed worker for " + card.id + "?")) return;
      setBusy(true);
      try {
        await request(url + "/stop", "POST", { board, run_id: card.long_running.run_id });
        await refresh();
        setMessage({ text: "Worker stop requested." });
      } catch (error) {
        setMessage({ text: error.message, error: true });
      } finally {
        setBusy(false);
      }
    }

    const links = Object.entries(card.links).flatMap(([kind, urls]) => urls.map((url) =>
      h("li", { key: kind + url }, h("a", { href: url, target: "_blank", rel: "noopener noreferrer",
        className: "underline break-all" }, linkLabels[kind] + " · " + url.replace("https://github.com/", "")))));

    return h(Card, null,
      h(CardHeader, null,
        h(CardTitle, null, card.title),
        h("p", { className: "text-sm text-muted-foreground" },
          [card.id, card.status, card.assignee || "Unassigned"].join(" · "))),
      h(CardContent, { className: "space-y-3" },
        card.long_running && h(LongRunning, { run: card.long_running, board, card, busy, stop }),
        links.length > 0 && h("ul", { className: "space-y-1 text-sm" }, links),
        card.reason && h("div", null, h("p", { className: "text-sm font-medium" }, "Block reason"),
          h("pre", { className: "whitespace-pre-wrap break-words rounded border p-2 text-sm" }, card.reason)),
        card.settings_error ? h("p", { role: "alert" }, card.settings_error) :
          h("form", { onSubmit: apply, className: "space-y-3" },
            h("div", { className: "grid gap-3 lg:grid-cols-2" },
              roles.map(([role, label]) => h("div", { key: role },
                h(WorkerFields, { label, value: configuration[role] || {}, defaults: card.defaults[role],
                  effective: card.effective[role], codexDefault, change: (settings) => change(role, settings), disabled: busy })))),
            h("div", { className: "flex flex-wrap gap-2" },
              h("button", { className: buttonClass, disabled: busy || !changed }, "Save worker settings"),
              changed && h("button", { type: "button", className: buttonClass, disabled: busy,
                onClick: () => setEdit(null) }, "Discard edits"))),
        card.can_relaunch && h("button", { type: "button", className: buttonClass, disabled: busy || changed,
          onClick: relaunch }, "Relaunch"),
        message && h("p", { role: message.error ? "alert" : "status", className: "text-sm" }, message.text)));
  }

  function Cards() {
    const [data, setData] = useState(null);
    const [error, setError] = useState(null);
    const [status, setStatus] = useState("");
    const [assignee, setAssignee] = useState("");
    const [needsYou, setNeedsYou] = useState("");
    const [query, setQuery] = useState("");
    const sequence = SDK.React.useRef(0);

    async function refresh() {
      const version = ++sequence.current;
      try {
        const result = await SDK.fetchJSON(cardsURL);
        if (version === sequence.current) {
          setData(result);
          setError(null);
        }
      } catch (error) {
        if (version === sequence.current) setError(error.message);
      }
    }

    useEffect(() => {
      refresh();
      const timer = setInterval(refresh, 15000);
      return () => {
        clearInterval(timer);
        sequence.current++;
      };
    }, []);

    const cards = data?.cards || [];
    const visible = cards.filter((card) =>
      (!status || card.status === status) &&
      (!assignee || (card.assignee || "(unassigned)") === assignee) &&
      (!needsYou || card.needs_you === (needsYou === "yes")) &&
      (card.title + " " + card.id).toLowerCase().includes(query.trim().toLowerCase()));

    return h("div", { className: "space-y-3" },
      h("div", { className: "flex flex-wrap items-end gap-3" },
        select("Status", status, [["", "All statuses"], ...naturalOptions(cards.map((card) => card.status))], setStatus),
        select("Assignee", assignee, [["", "All assignees"],
          ...naturalOptions(cards.map((card) => card.assignee || "(unassigned)"))], setAssignee),
        select("Needs you", needsYou, [["", "All cards"], ["yes", "Needs you"], ["no", "No flag"]], setNeedsYou),
        h("label", { className: "flex flex-col gap-1 text-sm" }, "Find a card",
          h("input", { className: fieldClass, type: "search", value: query,
            onChange: (event) => setQuery(event.target.value) })),
        h("button", { type: "button", className: buttonClass, onClick: refresh }, "Refresh")),
      error && h("p", { role: "alert" }, error),
      data ? h(SDK.React.Fragment, null,
        h("p", { className: "text-sm text-muted-foreground" },
          data.board + " · " + visible.length + " of " + cards.length + " active cards"),
        visible.length ? visible.map((card) =>
          h(CardConfiguration, { key: data.board + "/" + card.id, board: data.board, card, codexDefault: data.codex_default, refresh })
        ) : h("p", null, "No active cards match these filters."))
        : !error && h("p", { role: "status" }, "Loading active cards…"));
  }

  const cronURL = "/api/plugins/hermes-kanban-workflow/cron";

  function useWorkflowAction() {
    const [busy, setBusy] = useState(false);
    const [message, setMessage] = useState(null);
    const pending = SDK.React.useRef(false);

    async function perform(action, success, confirm) {
      if (pending.current || (confirm && !window.confirm(confirm))) return;
      pending.current = true;
      setBusy(true);
      setMessage(null);
      try {
        await action();
        setMessage({ text: success });
      } catch (error) {
        setMessage({ text: error.message, error: true });
      } finally {
        pending.current = false;
        setBusy(false);
      }
    }

    return { busy, perform, feedback: message && h("p", {
      role: message.error ? "alert" : "status", className: "text-sm",
    }, message.text) };
  }

  function actionButton(label, action, disabled = false) {
    return h("button", { type: "button", className: buttonClass, onClick: action, disabled }, label);
  }

  function textField(label, value, change, extra = {}) {
    return h("label", { className: "flex flex-col gap-1 text-sm" }, label,
      h("input", { className: fieldClass, value, onChange: (event) => change(event.target.value), ...extra }));
  }

  function enabledField(value, change) {
    return select("Enabled override", value === undefined ? "" : String(value),
      [["", "Inherit"], ["true", "Enabled"], ["false", "Disabled"]],
      (option) => change(option === "" ? undefined : option === "true"));
  }

  const promptFields = [
    ["prompts", "Replacement prompts"],
    ["integration_prompts", "Integration prompts"],
    ["append_prompts", "Additional prompts"],
  ];

  function CronEditor({ editor, data, busy, save, cancel }) {
    const adding = editor.kind === "add";
    const job = editor.job;
    const element = editor.element;
    const [name, setName] = useState(element?.name || "");
    const [value, setValue] = useState(editor.kind === "job" ? {
      schedule: job.override?.schedule, enabled: job.override?.enabled,
    } : { ...element?.override });

    function change(key, next) {
      setValue((previous) => ({ ...previous, [key]: next }));
    }

    return h("form", { className: "rounded border p-3", onSubmit: (event) => {
      event.preventDefault();
      save(adding ? "add" : editor.kind === "job" ? "job" : "save", job.name, name, value);
    } }, h("fieldset", { disabled: busy, className: "space-y-3" },
      h("legend", { className: "font-medium" }, adding ? "Add element to " + job.name :
        "Edit " + job.name + (element ? " / " + element.name : " job")),
      adding && textField("Element name", name, setName, {
        required: true, pattern: "[a-z][a-z0-9_\\-]*",
      }),
      enabledField(value.enabled, (next) => change("enabled", next)),
      editor.kind === "job" ?
        textField("Schedule override", value.schedule ?? "", (next) => change("schedule", next || undefined),
          { placeholder: job.schedule }) :
        h(SDK.React.Fragment, null,
          select("Profile override", value.profile || "", [
            ["", element ? "Inherit" : "Choose a profile"],
            ...naturalOptions([...data.profiles, ...(value.profile ? [value.profile] : [])]),
          ], (profile) => change("profile", profile || undefined)),
          textField("Mode override", value.mode ?? "", (mode) => change("mode", mode || undefined),
            { placeholder: "Inherit" }),
          h("label", { className: "flex items-center gap-2 text-sm" },
            h("input", { type: "checkbox", checked: value.mode === null,
              onChange: (event) => change("mode", event.target.checked ? null : undefined) }),
            "Use the profile’s default tools"),
          h("p", { className: "text-sm" }, "Enter one path per line, relative to the project checkout. A replacement discards inherited prompts and additions."),
          promptFields.map(([key, label]) => h("div", { key },
            h("label", { className: "flex items-center gap-2 text-sm" },
              h("input", { type: "checkbox", checked: value[key] !== undefined,
                onChange: (event) => change(key, event.target.checked ? [] : undefined) }), "Set " + label.toLowerCase()),
            value[key] !== undefined && h("div", { className: "flex flex-col gap-1 text-sm" },
              h("label", { htmlFor: "cron-" + key }, label),
              h("textarea", { id: "cron-" + key, className: fieldClass, rows: 3, defaultValue: value[key].join("\n"),
                onChange: (event) => change(key, event.target.value.split("\n").map((line) => line.trim()).filter(Boolean)) }))))),
      h("div", { className: "flex gap-2" },
        h("button", { className: buttonClass }, "Save Cron settings"),
        actionButton("Cancel", cancel))));
  }

  function Cron() {
    const [data, setData] = useState(null);
    const [editor, setEditor] = useState(null);
    const { busy, perform, feedback } = useWorkflowAction();

    function reload() {
      perform(async () => {
        setData(await SDK.fetchJSON(cronURL));
        setEditor(null);
      }, "Cron settings loaded.");
    }

    useEffect(reload, []);

    function save(operation, job, element, override, confirmation) {
      perform(async () => {
        setData(await request(cronURL, "PUT", { revision: data.revision, operation, job, element, override }));
        setEditor(null);
      }, "Cron settings saved. The proxy will read them on its next pass.", confirmation);
    }

    function run(job, element) {
      perform(() => request(cronURL + "/run", "POST", {
        revision: data.revision, job, element, confirm: true,
      }), job + " / " + element + " completed.",
      "Run " + job + " / " + element + " once with its configured profile and tools?");
    }

    function edit(kind, job, element) {
      setEditor({ kind, job, element });
    }

    return h("div", { className: "space-y-4", "aria-busy": busy },
      h("h2", { className: "text-xl font-semibold" }, "Cron"),
      actionButton("Reload Cron settings", reload, busy), feedback,
      data && h(SDK.React.Fragment, null,
        h("p", { className: "text-sm" }, "Schedules use " + data.timezone + ". Changes apply on the next proxy pass."),
        h("p", { className: "text-sm break-all" }, "Defaults ", h("code", null, data.system_path),
          " · Project overrides ", h("code", null, data.project_path)),
        data.jobs.map((job) => h(Card, { key: job.name },
          h(CardHeader, null, h(CardTitle, null, job.name),
            h("p", { className: "text-sm" }, job.removed ? "Removed by project configuration" :
              job.schedule + " · " + (job.enabled ? "Enabled" : "Disabled") + " · " +
              (job.override?.schedule ? "Project schedule" : "Inherited schedule"))),
          !job.removed && h(CardContent, { className: "space-y-3" },
            h("div", { className: "flex flex-wrap gap-2" },
              actionButton("Edit job", () => edit("job", job), busy || !!editor),
              actionButton("Add element", () => edit("add", job), busy || !!editor)),
            table(job.name + " elements", ["Element", "State", "Profile and mode", "Prompt order", "Actions"],
              job.elements.map((element) => {
                const state = element.removed ? "Removed" : !element.enabled ? "Disabled" :
                  !job.enabled ? "Job disabled" : "Enabled";
                const source = element.removed || element.override || !element.inherited ? "Project" : "Inherited";
                return [element.name, element.name, state + " · " + source,
                  element.removed ? "—" : element.profile + (element.installed ? "" : " (uninstalled)") +
                    " · " + (element.mode ?? "Profile default") + (element.check_quota ? " · Checks quota" : ""),
                  element.prompts?.length ? h("ol", { className: "list-decimal pl-4 break-all" },
                    element.prompts.map((path, index) => h("li", { key: index }, h("code", null, path)))) : "—",
                  h("div", { className: "flex flex-wrap gap-2" },
                    !element.removed && actionButton("Edit", () => edit("element", job, element), busy || !!editor),
                    !element.removed && actionButton("Remove", () => save("remove", job.name, element.name,
                      undefined, "Remove " + job.name + " / " + element.name + " from Cron?"), busy || !!editor),
                    (element.removed ? element.inherited : !element.enabled) &&
                      actionButton("Restore", () => save("restore", job.name, element.name), busy || !!editor),
                    !element.removed && actionButton("Run once", () => run(job.name, element.name),
                      busy || !!editor || !job.enabled || !element.enabled || !element.installed)),
                ];
              }), "No elements configured."),
            editor?.job.name === job.name && h(CronEditor, {
              editor, data, busy, save, cancel: () => setEditor(null),
            }))))));
  }

  const historyURL = "/api/plugins/hermes-kanban-workflow";
  const historyLabels = {
    manual: "Manual", scheduled: "Scheduled", worker: "Named worker",
    completed: "Completed", failed: "Failed", interrupted: "Interrupted",
    unavailable: "Outcome unavailable", ready: "Ready for review", approved: "Approved",
    changes_requested: "Changes requested", blocked: "Blocked",
    operator_intervened: "Operator intervened", result_format_failure: "Result format failure",
    host_resource_pressure: "Deferred by host resource pressure",
  };
  const historyLink = "underline";
  const profileRoute = (profile) => "#profile/" + encodeURIComponent(profile);
  const historyRoute = () => /^#profile\/([a-z0-9][a-z0-9_-]{0,63})(?:\/([0-9a-f]{32})\/(report|log))?$/
    .exec(window.location.hash);

  function HistoryArtifact({ turn, kind }) {
    const [item, setItem] = useState(null);
    const [failed, setFailed] = useState(false);
    useEffect(() => {
      let active = true;
      SDK.fetchJSON(historyURL + "/turns/" + turn + "/" + kind).then(
        (result) => { if (active) setItem(result); },
        () => { if (active) setFailed(true); },
      );
      return () => { active = false; };
    }, [turn, kind]);
    const title = kind === "report" ? "Turn report" : "Local event log";
    return h("section", { className: "space-y-2 rounded border p-3", "aria-label": title },
      h("h3", { className: "font-medium" }, title),
      failed ? h("p", { role: "alert" }, title + " is unavailable.") :
        !item ? h("p", { role: "status" }, "Loading…") :
          h(SDK.React.Fragment, null,
            h("p", null, item.profile + " · " + historyLabels[item.kind]),
            h("p", { className: "break-all text-sm" }, "Turn ", h("code", null, item.id)),
            kind === "report" ? h("dl", { className: "text-sm" },
              h("dt", null, "Outcome"), h("dd", null, historyLabels[item.outcome]),
              h("dt", null, "Started"), h("dd", null, item.started),
              h("dt", null, "Finished"), h("dd", null, item.finished || "No final outcome recorded")) :
              h("pre", { className: "whitespace-pre-wrap text-sm" },
                item.started + "  Turn started\n" +
                (item.finished ? item.finished + "  " + historyLabels[item.outcome] : "No final event recorded"))));
  }

  function historyRows(turns, hours, profile, depth = 0) {
    if (depth === (hours ? 4 : 3)) {
      return h("ul", { className: "space-y-2 pl-4" }, turns.map((turn) => {
        const route = profileRoute(profile) + "/" + turn.id;
        return h("li", { key: turn.id, className: "flex flex-wrap gap-x-3 gap-y-1 py-1 text-sm" },
          h("time", { dateTime: turn.started }, turn.started.slice(11, 16) + " " + turn.started.slice(19)),
          h("span", null, historyLabels[turn.kind]),
          h("span", null, historyLabels[turn.outcome] || "Outcome unavailable"),
          turn.report ? h("a", { href: route + "/report", className: historyLink }, "Report") : "Report missing",
          turn.log ? h("a", { href: route + "/log", className: historyLink }, "Local log") : "Log missing",
          turn.project_report ? h("a", { href: turn.project_report, className: historyLink,
            target: "_blank", rel: "noopener noreferrer" }, "Project report") :
            turn.publication === "unavailable" && h("span", null, "Project publication unverified"));
      }));
    }
    const groups = new Map();
    for (const turn of turns) {
      const start = turn.started;
      const label = [start.slice(0, 4), start.slice(0, 7), start.slice(0, 10),
        start.slice(11, 13) + ":00 " + start.slice(19)][depth];
      if (!groups.has(label)) groups.set(label, []);
      groups.get(label).push(turn);
    }
    return [...groups].map(([label, entries], index) =>
      h("details", { key: label, open: index === 0, className: "pl-4" },
        h("summary", { className: "cursor-pointer py-1" }, label), historyRows(entries, hours, profile, depth + 1)));
  }

  function ManualTurn({ profile, url, deployment, historyChanged }) {
    const [prompt, setPrompt] = useState("");
    const [requestId, setRequestId] = useState(null);
    const [busy, setBusy] = useState(false);
    const [result, setResult] = useState(null);
    const [error, setError] = useState(null);

    async function run(event) {
      event.preventDefault();
      if (busy || !prompt.trim()) return;
      const id = requestId || Array.from(crypto.getRandomValues(new Uint8Array(16)),
        (byte) => byte.toString(16).padStart(2, "0")).join("");
      setRequestId(id);
      setBusy(true);
      setResult(null);
      setError(null);
      try {
        const next = await request(url + "/run", "POST", { deployment, request: id, prompt });
        setResult(next);
        setRequestId(null);
        if (next.outcome === "completed") setPrompt("");
        await historyChanged();
      } catch (error) {
        setError(error.message);
      } finally {
        setBusy(false);
      }
    }

    const route = result && profileRoute(profile) + "/" + result.turn;
    return h("form", { className: "space-y-2", onSubmit: run },
      h("label", { className: "flex flex-col gap-1 text-sm" }, "One-off prompt",
        h("textarea", { className: fieldClass, value: prompt, disabled: busy, maxLength: 16000, rows: 4,
          onChange: (event) => { setPrompt(event.target.value); setRequestId(null); } })),
      h("button", { className: buttonClass, disabled: busy || !prompt.trim() }, busy ? "Running…" : "Run prompt"),
      error && h("p", { role: "alert" }, error),
      result && h("p", { role: "status", className: "flex flex-wrap gap-3" },
        historyLabels[result.outcome], h("a", { className: historyLink, href: route + "/report" }, "Turn report"),
        h("a", { className: historyLink, href: route + "/log" }, "Local event log")));
  }

  function ProfileWorker({ profile, state, refresh }) {
    const [draft, setDraft] = useState(null);
    const [busy, setBusy] = useState(false);
    const [feedback, setFeedback] = useState(null);
    const value = draft?.value || state.value;
    const defaults = { agent: "codex", model: state.codex_default, unsafe: false };
    const changed = draft && JSON.stringify(value) !== JSON.stringify(state.value);
    const needsApproval = value.unsafe === true && !state.effective.unsafe;

    async function apply(event) {
      event.preventDefault();
      if ((!changed && !needsApproval) || busy) return;
      const approve = value.unsafe === true && window.confirm(
        "Allow new named-worker runs for " + profile + " to use Hermes host access?");
      if (value.unsafe === true && !approve) return;
      setBusy(true);
      setFeedback(null);
      try {
        const saved = await request(settingsURL, "PUT", {
          setting: "worker", profile, version: draft?.version || state.version,
          value: { configuration: Object.fromEntries(["agent", "model", "effort", "unsafe"]
            .map((key) => [key, value[key] ?? null])), approve_unsafe: approve },
        });
        await refresh(saved);
        setDraft(null);
        setFeedback({ text: "Saved worker defaults." });
      } catch (error) {
        setFeedback({ failed: true, text: error.message });
      } finally {
        setBusy(false);
      }
    }

    return h("form", { className: "space-y-2", onSubmit: apply },
      h(WorkerFields, { label: "Named worker defaults", value, defaults, effective: state.effective,
        codexDefault: state.codex_default, profilePreset: true, disabled: busy,
        change: (value) => setDraft({ value: workerValues(value), version: draft?.version || state.version }) }),
      h("p", { className: "text-sm" }, h("code", null, state.source)),
      h("p", { className: "text-sm" }, "New dispatches and reopened Codex workers read these defaults. Explicit card values take precedence."),
      value.unsafe === true && h("p", { className: "text-sm" },
        needsApproval ? "Unsafe requires approval on this deployment. " : "Deployment approval ",
        h("code", null, state.approval_source)),
      h("button", { className: buttonClass, disabled: busy || (!changed && !needsApproval) }, "Save profile worker"),
      feedback && h("p", { role: feedback.failed ? "alert" : "status" }, feedback.text));
  }

  function ChangedPaths({ label, data }) {
    return h("details", null, h("summary", null, label + " (" + data.count + ")"),
      h("ul", { className: "ml-5 list-disc" }, data.paths.map((path) => h("li", { key: path }, h("code", null, path)))),
      data.count > data.paths.length && h("p", null, "Showing the first " + data.paths.length + " paths."));
  }

  function FieldService({ url }) {
    const [state, setState] = useState(null);
    const [preview, setPreview] = useState(null);
    const [result, setResult] = useState(null);
    const [error, setError] = useState(null);
    const [busy, setBusy] = useState(false);
    const target = url + "/field-service";

    async function refresh() {
      try {
        setState(await SDK.fetchJSON(target));
      } catch (error) {
        setError(error.message);
      }
    }

    useEffect(() => { refresh(); }, [url]);

    async function prepare(action) {
      setBusy(true);
      setError(null);
      setResult(null);
      setPreview(null);
      try {
        setPreview(await SDK.fetchJSON(target + "/" + action));
      } catch (error) {
        setError(error.message);
      } finally {
        setBusy(false);
      }
    }

    async function apply() {
      setBusy(true);
      setError(null);
      try {
        const receipt = await request(target + "/" + preview.action, "POST", { version: preview.version, confirmed: true });
        setResult(receipt);
      } catch (error) {
        setError(error.message);
      } finally {
        setPreview(null);
        await refresh();
        setBusy(false);
      }
    }

    async function reconcile() {
      setBusy(true);
      setError(null);
      setResult(null);
      setPreview(null);
      try {
        await request(target + "/reconcile", "POST", { incident: state.incident.id });
      } catch (error) {
        setError(error.message);
      } finally {
        await refresh();
        setBusy(false);
      }
    }

    return h("section", { className: "space-y-2 rounded border p-3", "aria-label": "Field Service" },
      h("h3", { className: "font-medium" }, "Field Service"),
      state && h(SDK.React.Fragment, null,
        h("p", { className: "text-sm" }, h("code", null, state.source), " · ", h("code", null, state.permissions)),
        h("p", { className: "text-sm" }, "Source ", h("code", null, state.head), " · Installed ",
          h("code", null, state.installed || "Unknown")),
        state.pending && h("p", { role: "status" }, "Install pending for " + state.pending),
        state.dirty && h("p", { role: "status" }, "Resolve worktree changes in the source checkout before maintenance."),
        h(ChangedPaths, { label: "Committed source changes", data: state.local }),
        h(ChangedPaths, { label: "Installed runtime edits", data: state.runtime }),
        state.conflicts.count > 0 && h(ChangedPaths, { label: "Conflicts", data: state.conflicts }),
        state.incident && h("div", { className: "space-y-2 rounded border p-3",
          "aria-label": state.incident.verification_failed ? "Field Service verification incident" : "Field Service conflict" },
          h("p", { className: "break-all text-sm" }, "Paused reconciliation between ",
            h("code", null, state.incident.local), " and ", h("code", null, state.incident.incoming)),
          h(ChangedPaths, { label: state.incident.verification_failed ? "Affected files" : "Conflicting files",
            data: state.incident.files }),
          h("a", { className: historyLink,
            href: "https://github.com/milyin/hermes-kanban-workflow/blob/main/doc/PROJECT.md#prepare-a-verified-reconciliation" },
            "Prepare a verified reconciliation"),
          state.incident.problem && h("p", { role: "alert" }, state.incident.problem),
          state.incident.candidate
            ? h(SDK.React.Fragment, null,
              h("p", { role: "status", className: "break-all" }, "Prepared reconciliation ",
                h("code", null, state.incident.candidate.head)),
              [["local", "Changes against local"], ["incoming", "Changes against incoming"]].map(([key, label]) =>
                h("details", { key }, h("summary", null, label),
                  h("pre", { className: "overflow-auto text-xs" }, state.incident.candidate[key] || "No changes in the conflicting files."))))
            : state.incident.can_prepare && h(SDK.React.Fragment, null,
              h("p", { className: "text-sm" }, "Send the conflicting managed files to the Field Service model for a proposal."),
              h("button", { type: "button", className: buttonClass, disabled: busy, onClick: reconcile },
                "Prepare with Field Service")),
          !state.incident.candidate && !state.incident.can_prepare && !state.incident.verification_failed &&
            h("p", { className: "text-sm" }, "Resolve the current source conflict or retry with the current revisions.")),
        h("div", { className: "flex gap-2" }, ["pull", "push"].map((action) =>
          h("button", { key: action, type: "button", className: buttonClass, disabled: busy || !state.allowed[action],
            onClick: () => prepare(action) }, action === "pull" ? "Pull" : "Push")),
          h("button", { type: "button", className: buttonClass, disabled: busy, onClick: refresh }, "Refresh changes")),
        (!state.allowed.pull || !state.allowed.push) && h("p", { className: "text-sm" },
          [!state.allowed.pull && "Pull disabled", !state.allowed.push && "Push disabled"].filter(Boolean).join(" · "))),
      preview && h("div", { className: "space-y-2 rounded border p-3", "aria-label": "Maintenance preview" },
        h("p", null, preview.action === "pull" ? "Install incoming workflow revision" : "Publish a workflow draft"),
        h("p", null, preview.target + " · " + preview.source_branch + " → " + preview.branch),
        h("p", { className: "break-all text-sm" }, "Incoming base ", h("code", null, preview.upstream),
          " · Remote target ", h("code", null, preview.remote_head || "New branch")),
        preview.candidate && h("p", { className: "break-all text-sm" },
          "Uses prepared reconciliation ", h("code", null, preview.candidate)),
        h(ChangedPaths, { label: "Installed runtime edits", data: preview.runtime }),
        h("button", { type: "button", className: buttonClass, disabled: busy, onClick: apply },
          preview.action === "pull" ? "Confirm pull" : "Confirm push"),
        h("button", { type: "button", className: buttonClass, disabled: busy, onClick: () => setPreview(null) }, "Cancel")),
      error && h("p", { role: "alert" }, error),
      result && h("p", { role: "status", className: "break-all" }, result.installed ? "Installed " + result.installed :
        result.draft ? h(SDK.React.Fragment, null, "Verified draft head " + result.head + " · ",
          h("a", { href: result.draft, className: historyLink }, "Open draft")) : "No new draft changes."));
  }

  function HermesModel({ profile, state, refresh }) {
    const [draft, setDraft] = useState(null);
    const [catalog, setCatalog] = useState(null);
    const [busy, setBusy] = useState(false);
    const [feedback, setFeedback] = useState(null);
    const model = draft ? draft.model : state?.value;
    const effort = draft ? draft.effort : state?.effort;
    const version = state?.version;
    const provider = state?.provider;
    const changed = draft && (model !== state.value || effort !== state.effort);

    useEffect(() => {
      if (!version || !provider || provider === "auto") return;
      let active = true;
      SDK.fetchJSON("/api/model/options?profile=" + encodeURIComponent(profile)).then(
        (result) => {
          if (!active) return;
          const rows = result.providers?.filter((row) => row.slug === provider) || [];
          setCatalog({ version, row: rows.length === 1 ? rows[0] : null });
        },
        () => { if (active) setCatalog({ version, row: null }); },
      );
      return () => { active = false; };
    }, [profile, provider, version]);

    if (!version) return h("p", null, "Hermes model settings are unavailable.");
    const row = catalog?.version === version ? catalog.row : null;
    const capability = row?.capabilities?.[model];
    const supported = capability?.reasoning === false ? [] : capability?.reasoning_efforts;
    const levels = supported || state.effort_syntax;
    const edit = (values) => setDraft({ model, effort, version: draft?.version || version, ...values });

    async function apply(event) {
      event.preventDefault();
      if (!changed || busy) return;
      if (effort && ((supported && !supported.includes(effort)) ||
          (effort === "none" && capability?.can_disable_reasoning === false))) {
        setFeedback({ failed: true, text: "Choose an effort supported by this Hermes model or clear the setting." });
        return;
      }
      setBusy(true);
      setFeedback(null);
      try {
        const saved = await request(settingsURL, "PUT", {
          setting: "hermes_model", profile, value: { model, effort }, version: draft.version,
        });
        refresh(saved);
        setDraft(null);
        setFeedback({ text: "Saved. The next fresh Hermes profile turn reads these settings." });
      } catch (error) {
        setFeedback({ failed: true, text: error.message });
      } finally {
        setBusy(false);
      }
    }

    return h("form", { className: "space-y-2", onSubmit: apply },
      h("fieldset", { className: "space-y-2", disabled: busy },
        h("legend", { className: "font-medium" }, "Native Hermes profile"),
        h("div", { className: "flex flex-wrap gap-3" },
          choiceField("Hermes model", model, (row?.models || []).map((name) => [name, name]),
            "Default Hermes model", (model) => edit({ model: model || null }), 200),
          choiceField("Hermes reasoning effort", effort, levels.map((level) => [level, level]),
            "Default Hermes effort", (effort) => edit({ effort: effort || null }), 64)),
        h("p", { className: "text-sm" }, h("code", null, state.source), " · model.default · agent.reasoning_effort"),
        h("p", { className: "text-sm" }, "Hermes provider " + (provider || "resolved by Hermes") + " · " +
          (state.value || "Default model") + " · " + (state.effort ? "Requested effort " + state.effort : "Default effort") +
          (state.model_overrides ? ". Model-specific Hermes overrides may take precedence." : ".")),
        !row && h("p", { className: "text-sm" }, "Native model suggestions are unavailable for this provider."),
        !supported && h("p", { className: "text-sm" }, "Hermes resolves model-specific effort at runtime."),
        h("button", { className: buttonClass, disabled: busy || !changed }, "Save Hermes model and effort")),
      feedback && h("p", { role: feedback.failed ? "alert" : "status" }, feedback.text));
  }

  function ProfileControls({ profile, historyChanged }) {
    const [data, setData] = useState(null);
    const [error, setError] = useState(null);
    const [revision, setRevision] = useState(0);
    const url = historyURL + "/profiles/" + encodeURIComponent(profile);

    async function load() {
      try {
        setData(await SDK.fetchJSON(url + "/controls"));
        setRevision((value) => value + 1);
        setError(null);
      } catch (error) {
        setError(error.message);
      }
    }

    useEffect(() => { load(); }, [url]);

    if (error) return h("p", { role: "alert" }, error);
    if (!data) return h("p", { role: "status" }, "Loading profile controls…");
    if (!data.installed) return h("p", null, "Profile is unavailable for editing.");
    const update = (key) => (saved) => setData((current) => ({ ...current, [key]: saved }));
    return h("section", { className: "space-y-3", "aria-label": "Profile controls" },
      h("button", { type: "button", className: buttonClass, onClick: load }, "Reload controls"),
      h("div", { className: "space-y-3 rounded border p-3", key: revision },
        h(HermesModel, { profile, state: data.model, refresh: update("model") }),
        h(SettingsEdit, { label: "SOUL prompt", setting: "soul", profile, state: data.soul, refresh: update("soul") }),
        h(ManualTurn, { profile, url, deployment: data.deployment, historyChanged }),
        data.worker && h(ProfileWorker, { profile, state: data.worker, refresh: update("worker") })),
      profile === "field_service" && h(FieldService, { url }));
  }

  function ProfilePage({ profile, route }) {
    const [data, setData] = useState(null);
    const [error, setError] = useState(false);
    const [busy, setBusy] = useState(false);
    const version = SDK.React.useRef(0);

    async function load(before) {
      const active = ++version.current;
      setBusy(true);
      setError(false);
      try {
        const url = historyURL + "/profiles/" + encodeURIComponent(profile) + "/turns";
        const result = await SDK.fetchJSON(url + (before ? "?before=" + encodeURIComponent(before) : ""));
        if (active === version.current) {
          setData((current) => before ? { ...result, turns: [...current.turns, ...result.turns] } : result);
        }
      } catch {
        if (active === version.current) setError(true);
      } finally {
        if (active === version.current) setBusy(false);
      }
    }

    useEffect(() => {
      load();
      return () => { version.current++; };
    }, [profile]);

    const turn = route?.[2];
    const artifact = route?.[3];
    return h("section", { className: "space-y-3", "aria-label": profile + " history" },
      h("div", { className: "flex items-center gap-3" },
        h("h2", { className: "text-lg font-medium" }, profile),
        h("button", { type: "button", className: buttonClass, disabled: busy, onClick: () => load() }, "Refresh history")),
      h(ProfileControls, { profile, historyChanged: () => load() }),
      turn && h(HistoryArtifact, { key: turn + "/" + artifact, turn, kind: artifact }),
      error && h("p", { role: "alert" }, "Profile history is unavailable."),
      data ? h(SDK.React.Fragment, null,
        !data.schedule_available && h("p", null, "Schedule unavailable. Showing day groups."),
        data.turns.length ? historyRows(data.turns, data.hour_groups, profile) :
          h("p", null, "No turns have been recorded."),
        data.next && h("button", { type: "button", className: buttonClass, disabled: busy,
          onClick: () => load(data.next) }, "Load older turns"))
        : busy && h("p", { role: "status" }, "Loading profile history…"));
  }

  function Profiles({ route }) {
    const [data, setData] = useState(null);
    const [failed, setFailed] = useState(false);
    useEffect(() => {
      let active = true;
      SDK.fetchJSON(historyURL + "/profiles").then(
        (result) => { if (active) setData(result); },
        () => { if (active) setFailed(true); },
      );
      return () => { active = false; };
    }, []);
    if (failed) return h("p", { role: "alert" }, "Profiles are unavailable.");
    if (!data) return h("p", { role: "status" }, "Loading profiles…");
    const profile = route?.[1] || data.profiles[0];
    const names = [...new Set([...data.profiles, ...(profile ? [profile] : [])])].sort();
    return profile ? h("div", { className: "space-y-3" },
      select("Profile", profile, names.map((name) => [name, name]), (name) => { window.location.hash = profileRoute(name); }),
      h(ProfilePage, { key: profile, profile, route })) : h("p", null, "No profiles are configured.");
  }

  const graphURL = "/api/plugins/hermes-kanban-workflow/graphs";
  const graphRanges = [["1h", "Last hour"], ["6h", "Last 6 hours"], ["24h", "Last 24 hours"],
    ["3d", "Last 3 days"], ["7d", "Last 7 days"]];
  const graphStates = {
    queued: ["Queued", "#64748b"], claimed: ["Claimed", "#2563eb"], running: ["Provider running", "#15803d"],
    deferred: ["Deferred", "#c2410c"], blocked: ["Blocked", "#b91c1c"], hold: ["Operator hold", "#a21caf"],
    review: ["Review", "#7c3aed"], done: ["Done", "#0f766e"], stopped: ["Attempt stopped", "#93334b"],
    archived: ["Archived", "#737373"],
  };
  const hostTracks = [
    { label: "Memory (MiB)", series: [["available_mib", "Available RAM", "#2563eb"], ["swap_mib", "Swap used", "#7c3aed"]] },
    { label: "Memory pressure (%)", series: [["memory_psi_some_avg10", "PSI some avg10", "#c2410c"]] },
    { label: "CPU busy (%)", limit: 100, series: [["cpu_busy_percent", "CPU busy", "#15803d"]] },
    { label: "Load average (1 min)", series: [["load_1", "Load average", "#0f766e"]] },
  ];
  const refusalReasons = {
    available_mib: "Available memory below the admission floor",
    memory_psi_some_avg10: "Memory pressure above the admission limit",
    concurrent_startups: "Another provider startup was in progress",
    seconds_since_startup: "Startup settling interval",
    adaptive_concurrency: "Adaptive concurrency limit",
    adaptive_concurrency_lease: "Admission lease unavailable",
  };
  const graphLayout = { left: 152, right: 24, axis: 32, track: 64, lane: 28, lanes: 16 };

  function graphTime(at, zone, detailed = false) {
    return new Intl.DateTimeFormat(undefined, {
      timeZone: zone === "utc" ? "UTC" : undefined, month: "short", day: "numeric",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
      ...(detailed ? { second: "2-digit", timeZoneName: "short" } : {}),
    }).format(at * 1000);
  }

  function graphNumber(value) {
    return value == null ? "—" : value.toLocaleString(undefined, { maximumFractionDigits: 2 });
  }

  function drawTimeline(canvas, width, height, data, lanes, zone) {
    const { left, right, axis, track, lane } = graphLayout;
    const plotWidth = width - left - right;
    const x = (at) => left + (at - data.start) * plotWidth / (data.end - data.start);
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    const ink = getComputedStyle(canvas).color;
    ctx.font = "12px system-ui, sans-serif";
    ctx.textBaseline = "middle";
    ctx.fillStyle = ink;

    function line(fromX, fromY, toX, toY, color = ink, opacity = 0.18) {
      ctx.globalAlpha = opacity;
      ctx.strokeStyle = color;
      ctx.beginPath();
      ctx.moveTo(fromX, fromY);
      ctx.lineTo(toX, toY);
      ctx.stroke();
      ctx.globalAlpha = 1;
    }

    const ticks = width < 800 ? 4 : 6;
    for (let tick = 0; tick <= ticks; tick++) {
      const at = data.start + tick * (data.end - data.start) / ticks;
      const pixel = x(at);
      line(pixel, axis, pixel, height);
      ctx.textAlign = tick === ticks ? "right" : tick === 0 ? "left" : "center";
      ctx.fillText(graphTime(at, zone), pixel, axis / 2);
    }
    ctx.textAlign = "left";

    const { samples, cadence_seconds: cadence } = data.host;
    const { events, tasks } = data.board_history;
    const refusals = events.filter((event) => event.admission);
    const floor = data.current_floor_mib;
    hostTracks.forEach(({ label, series, limit }, idx) => {
      const top = axis + idx * track;
      const bottom = top + track - 10;
      let largest = idx === 0 ? (floor || 1) : 1;
      for (const [field] of series) {
        for (const point of samples) largest = Math.max(largest, point[field] ?? 0);
        for (const event of refusals) largest = Math.max(largest, event.admission[field] ?? 0);
      }
      const ceiling = limit ?? Math.ceil(largest * 1.08);
      const y = (value) => bottom - value * (track - 20) / ceiling;
      ctx.fillStyle = ink;
      ctx.fillText(label, 6, top + 12, left - 12);
      ctx.fillText(graphNumber(ceiling), 6, top + 29);
      ctx.fillText("0", 6, bottom);
      line(left, bottom, width - right, bottom);

      if (idx === 0 && floor != null) {
        ctx.setLineDash([5, 3]);
        line(left, y(floor), width - right, y(floor), "#b91c1c", 1);
        ctx.setLineDash([]);
      }
      for (const [field, , color] of series) {
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        let previous = null;
        for (const sample of samples) {
          const value = sample[field];
          if (value == null) {
            previous = null;
            continue;
          }
          if (previous == null || (cadence && sample.at - previous > cadence * 1.5)) {
            ctx.moveTo(x(sample.at) - 0.75, y(value));
          }
          ctx.lineTo(x(sample.at), y(value));
          previous = sample.at;
        }
        ctx.stroke();
        ctx.lineWidth = 1;
      }
      const field = idx === 0 ? "available_mib" : idx === 1 ? "memory_psi_some_avg10" : null;
      if (field) {
        ctx.fillStyle = graphStates.deferred[1];
        for (const event of refusals) {
          const value = event.admission[field];
          if (value == null) continue;
          const px = x(event.at);
          const py = y(value);
          ctx.beginPath();
          ctx.moveTo(px, py - 5);
          ctx.lineTo(px + 5, py + 4);
          ctx.lineTo(px - 5, py + 4);
          ctx.fill();
        }
      }
    });

    lanes.forEach((card, idx) => {
      const y = axis + hostTracks.length * track + idx * lane + lane / 2;
      ctx.fillStyle = ink;
      const title = tasks[card];
      ctx.fillText(title.length > 23 ? title.slice(0, 22) + "…" : title, 6, y, left - 12);
      line(left, y, width - right, y);
      for (const event of events) {
        if (event.card !== card) continue;
        ctx.fillStyle = graphStates[event.state][1];
        ctx.beginPath();
        if (event.state === "hold") ctx.rect(x(event.at) - 4, y - 4, 8, 8);
        else ctx.arc(x(event.at), y, 4, 0, Math.PI * 2);
        ctx.fill();
      }
    });
  }

  function eventDetails(event, data, zone) {
    const { admission: refusal } = event;
    const fields = [graphTime(event.at, zone, true), data.board_history.tasks[event.card],
      graphStates[event.state][0], event.run == null ? null : "Run " + event.run];
    if (refusal) {
      fields.push(refusalReasons[refusal.metric] || "Host resource pressure");
      if (refusal.available_mib != null) fields.push(graphNumber(refusal.available_mib) + " MiB available");
      if (refusal.memory_psi_some_avg10 != null) fields.push("PSI avg10 " + graphNumber(refusal.memory_psi_some_avg10) + "%");
      if (refusal.seconds_since_startup != null) fields.push(graphNumber(refusal.seconds_since_startup) + " s since startup");
      if (typeof refusal.limit === "number") {
        const unit = { available_mib: " MiB", memory_psi_some_avg10: "%", seconds_since_startup: " s" }[refusal.metric] || "";
        fields.push(refusal.rule + " " + graphNumber(refusal.limit) + unit);
      }
    } else if (!["created", "status", "provider_started", "operator_intervened"].includes(event.kind)) {
      fields.push(event.kind.replaceAll("_", " "));
    }
    return fields.filter(Boolean).join(" · ");
  }

  function Timeline({ data, zone }) {
    const canvas = SDK.React.useRef(null);
    const [active, setActive] = useState(null);
    const [width, setWidth] = useState(0);
    const { left, right, axis, track, lane } = graphLayout;
    const { tasks, events } = data.board_history;
    const cards = [...new Set([...events].reverse().map((event) => event.card))];
    const lanes = cards.slice(0, graphLayout.lanes);
    const height = axis + track * hostTracks.length + lane * lanes.length + 8;
    const hostHeight = axis + track * hostTracks.length;

    useEffect(() => {
      const element = canvas.current;
      function redraw() {
        const nextWidth = element.clientWidth;
        if (!nextWidth) return;
        drawTimeline(element, nextWidth, height, data, lanes, zone);
        setWidth(nextWidth);
      }
      const observer = new ResizeObserver(redraw);
      observer.observe(element);
      redraw();
      return () => observer.disconnect();
    }, [data, zone]);

    const at = active?.at;
    const plotWidth = width - left - right;
    const activeX = (at - data.start) * plotWidth / (data.end - data.start) + left;
    const nearest = at == null ? null : data.host.samples.reduce((best, sample) =>
      best == null || Math.abs(sample.at - at) < Math.abs(best.at - at) ? sample : best, null);
    const sample = nearest && Math.abs(nearest.at - at) <= (data.host.cadence_seconds || 60) / 2 ? nearest : null;

    function cursor(event) {
      const { left: origin, top } = event.currentTarget.getBoundingClientRect();
      const pixel = event.clientX - origin;
      if (pixel < left || pixel > width - right || plotWidth <= 0) {
        setActive(null);
        return;
      }
      const time = data.start + (pixel - left) * (data.end - data.start) / plotWidth;
      const laneIndex = Math.floor((event.clientY - top - hostHeight) / lane);
      const tolerance = 8 * (data.end - data.start) / plotWidth;
      const nearby = events.filter((entry) => Math.abs(entry.at - time) <= tolerance &&
        (laneIndex < 0 ? entry.admission : entry.card === lanes[laneIndex]));
      nearby.sort((a, b) => Math.abs(a.at - time) - Math.abs(b.at - time));
      setActive({ at: nearby[0]?.at ?? time, events: nearby.slice(0, 5) });
    }

    return h("div", { className: "space-y-3" },
      h("div", { className: "overflow-x-auto rounded-md border" },
        h("div", { className: "relative", style: { minWidth: 680 } },
          h("canvas", { ref: canvas, "aria-label": "Host samples and task events on a shared timeline",
            role: "img", style: { display: "block", width: "100%", height },
            onPointerMove: cursor, onPointerLeave: () => setActive(null) }),
          at != null && h("div", { "aria-hidden": true, className: "pointer-events-none absolute border-l",
            style: { left: activeX, top: axis, bottom: 0, borderColor: "currentColor" } }))),
      h("div", { role: "region", "aria-label": "Timeline details", className: "min-h-16 rounded-md border px-3 py-2 text-sm" },
        at != null ? h(SDK.React.Fragment, null,
          h("p", null, graphTime(at, zone, true)),
          h("p", null, sample ? hostTracks.flatMap(({ series }) => series.map(([key, label]) =>
            label + " " + graphNumber(sample[key]))).join(" · ") + " · Sample " +
            graphTime(sample.at, zone, true) : "No recorded host sample near this time."),
          active.events.map((event) => h("p", { key: event.id }, eventDetails(event, data, zone))))
          : h("p", null, "Hover over the timeline or select a task event below.")),
      cards.length > lanes.length && h("p", { className: "text-sm" },
        "Showing the " + lanes.length + " most recently active lanes. Select a task to view its lane."),
      events.length > 0 && h("label", { className: "block text-sm" }, "Inspect a task event",
        h("select", { "aria-label": "Inspect a task event", className: "mt-1 block max-w-full rounded border px-2 py-1",
          value: active?.selected ?? "", onChange: (event) => {
            const entry = events.find((item) => String(item.id) === event.target.value);
            setActive(entry ? { selected: entry.id, at: entry.at, events: [entry] } : null);
          } },
        h("option", { value: "" }, "Select an event"),
        [...events].reverse().map((event) => h("option", { key: event.id, value: event.id }, eventDetails(event, data, zone))))),
      h("p", { className: "text-sm" }, "Host samples and task events share a time axis. Timing alone does not identify what caused resource pressure."));
  }

  function Graphs() {
    const [range, setRange] = useState("24h");
    const [card, setCard] = useState("");
    const [zone, setZone] = useState("utc");
    const [data, setData] = useState(null);
    const [tasks, setTasks] = useState({});
    const [error, setError] = useState(false);
    const [version, setVersion] = useState(0);
    const query = new URLSearchParams({ window: range, card }).toString();
    useEffect(() => {
      let current = true;
      setError(false);
      SDK.fetchJSON(graphURL + "?" + query).then((result) => {
        if (!current) return;
        setData({ query, version, result });
        if (!card) setTasks(result.board_history.tasks);
      }).catch(() => { if (current) setError(true); });
      return () => { current = false; };
    }, [query, version]);

    const result = data?.query === query && data.version === version ? data.result : null;
    const entries = Object.entries(tasks).sort((a, b) => a[1].localeCompare(b[1]));
    if (card && !Object.hasOwn(tasks, card)) entries.unshift([card, card]);
    return h(Card, null,
      h(CardHeader, null, h(CardTitle, null, "Host and task timeline")),
      h(CardContent, { className: "space-y-3" },
        h("div", { className: "flex flex-wrap items-end gap-3" },
          select("Time range", range, graphRanges, (next) => { setRange(next); setCard(""); }),
          select("Task", card, [["", "All tasks"], ...entries.map(([id, title]) => [id, title + " (" + id + ")"])], setCard),
          select("Time zone", zone, [["utc", "UTC"], ["local", "Browser local time"]], setZone),
          actionButton("Refresh timeline", () => setVersion(version + 1))),
        error ? h("p", { role: "alert" }, "Workflow graph data is unavailable.") :
          result ? h(SDK.React.Fragment, null,
            h("div", { className: "flex flex-wrap gap-x-4 gap-y-1 text-sm", "aria-label": "Host series" },
              hostTracks.flatMap(({ series }) => series.map(([key, label, color]) =>
                h("span", { key }, h("span", { "aria-hidden": true, style: { color } }, "━ "), label))),
              result.current_floor_mib != null && h("span", null,
                h("span", { "aria-hidden": true, style: { color: "#b91c1c" } }, "┄ "), "Current RAM floor " +
                graphNumber(result.current_floor_mib) + " MiB"),
              h("span", null, h("span", { "aria-hidden": true, style: { color: graphStates.deferred[1] } }, "▲ "), "Exact admission reading")),
            h("div", { className: "flex flex-wrap gap-x-4 gap-y-1 text-sm", "aria-label": "Task events" },
              Object.entries(graphStates).map(([key, [label, color]]) =>
                h("span", { key }, h("span", { "aria-hidden": true, style: { color } }, key === "hold" ? "■ " : "● "), label))),
            result.host.samples.length === 0 && h("p", { role: "status" }, "No readable sysstat samples for this time range."),
            result.host.limited && h("p", { role: "status" }, "Some host samples are unavailable or outside the display limit."),
            result.board_history.events.length === 0 && h("p", { role: "status" }, "No recorded lifecycle events in this range."),
            result.board_history.limited && h("p", { role: "status" }, "Some task events are outside the display limit. Narrow the time range or select a task."),
            h(Timeline, { key: query + ":" + version, data: result, zone }))
            : h("p", { role: "status" }, "Loading timeline…")));
  }

  const tabs = [["settings", "Settings", Settings], ["cards", "Cards", Cards], ["cron", "Cron", Cron],
    ["profiles", "Profiles", Profiles], ["graphs", "Graphs", Graphs]];

  function currentTab(route) {
    if (route) return "profiles";
    const name = window.location.hash.slice(1);
    return tabs.some(([key]) => key === name) ? name : "settings";
  }

  function Workflow() {
    const [route, setRoute] = useState(historyRoute);
    const [tab, setTab] = useState(() => currentTab(historyRoute()));
    useEffect(() => {
      function sync() {
        const next = historyRoute();
        setRoute(next);
        setTab(currentTab(next));
      }
      window.addEventListener("hashchange", sync);
      return () => window.removeEventListener("hashchange", sync);
    }, []);

    function open(name) {
      if (name !== "profiles" || !route) {
        window.location.hash = name;
        setRoute(null);
      }
      setTab(name);
    }

    function activate(event, index) {
      const target = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0, End: tabs.length - 1,
      }[event.key];
      if (target === undefined) return;
      event.preventDefault();
      const name = tabs[target][0];
      open(name);
      document.getElementById("workflow-" + name + "-tab").focus();
    }

    const Page = tabs.find(([name]) => name === tab)[2];
    return h("section", { className: "space-y-4 p-4" },
      h("h1", { className: "text-2xl font-semibold" }, "Workflow"),
      h("div", { role: "tablist", "aria-label": "Workflow", className: "flex gap-2" },
        tabs.map(([name, label], index) => h("button", {
          type: "button", role: "tab", id: "workflow-" + name + "-tab", key: name,
          className: buttonClass + (tab === name ? " font-semibold underline" : ""),
          "aria-selected": tab === name, tabIndex: tab === name ? 0 : -1,
          "aria-controls": "workflow-" + name + "-panel",
          onClick: () => open(name), onKeyDown: (event) => activate(event, index),
        }, label))),
      h("div", { id: "workflow-" + tab + "-panel", role: "tabpanel", "aria-labelledby": "workflow-" + tab + "-tab" },
        h(Page, { route })));
  }

  window.__HERMES_PLUGINS__.register("hermes-kanban-workflow", Workflow);
})();
