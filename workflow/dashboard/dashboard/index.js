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
    const value = draft?.value || "";
    const edit = (value) => setDraft(value ? { value, version: draft?.version || state.version } : null);
    const [busy, setBusy] = useState(false);
    const [feedback, setFeedback] = useState(null);
    if (!state?.version) return null;
    const prompt = setting === "prompt";
    const review = setting === "review";

    async function apply(next, version) {
      setBusy(true);
      setFeedback(null);
      try {
        const saved = await request(settingsURL, "PUT", { setting, profile, value: next, version });
        setDraft(null);
        setFeedback({ text: prompt
          ? "Committed locally at " + saved.revision + ". New turns use this revision. Push from the host if needed."
          : "Effective value is " + saved.effective +
            ". New dispatches read the working file. Commit it from the host to save it in project history." });
        await refresh();
      } catch {
        setFeedback({ failed: true, text: "The settings update could not be verified. Reload and check the source before retrying." });
      } finally {
        setBusy(false);
      }
    }

    return h("form", { className: "space-y-2", onSubmit: (event) => {
      event.preventDefault();
      if (value.trim()) apply(value, draft.version);
    } },
      review ? select(label, value, [["", "Choose an installed profile"], ...naturalOptions(state.choices)], edit, busy) :
        h("label", { className: "flex flex-col gap-1 text-sm" }, label,
          h(prompt ? "textarea" : "input", { className: fieldClass, value, disabled: busy, autoComplete: "off",
            maxLength: prompt ? 65536 : 200, rows: prompt ? 6 : undefined, spellCheck: false,
            onChange: (event) => edit(event.target.value) })),
      h("div", { className: "flex flex-wrap gap-2" },
        h("button", { className: buttonClass, disabled: busy || !value.trim() },
          prompt ? "Commit project prompt" : review ? "Save default review profile" : "Save Codex model"),
        !prompt && state.override && h("button", { type: "button", className: buttonClass, disabled: busy,
          onClick: () => apply(null, state.version) }, review ? "Restore inherited review profile" : "Restore inherited model")),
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
            h("p", null, "For schedules, use the native Cron page for the installed proxy. ",
              h("a", { href: "/cron", className: "underline" }, "Open Cron"), " · ",
              h("a", { href: "https://github.com/milyin/hermes-kanban-workflow/issues/140",
                className: "underline" }, "Workflow Cron settings")),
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
                data.profiles.map(({ profile, installed, model, prompt }) => h("details",
                  { key: profile, className: "space-y-3 rounded border p-3" },
                  h("summary", { className: "cursor-pointer font-medium" }, profile + (installed ? "" : " · Not installed")),
                  installed && h("a", { href: "/config?profile=" + encodeURIComponent(profile),
                    className: "text-sm underline" }, "Open Hermes profile config"),
                  h("p", { className: "text-sm" }, h("code", null, "Project/" + profile + "/worker.yaml"),
                    !model ? " · Model unavailable" : model.override ? " · Model override" : " · Model inherited"),
                  h(SettingsEdit, { label: "Codex model", profile, setting: "model", state: model, refresh }),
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
      h("select", { className: fieldClass, value, onChange: (event) => change(event.target.value), disabled },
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

  function workerFields(label, value, defaults, efforts, change, disabled) {
    const agent = value.agent || defaults.agent;
    const model = agent === defaults.agent ? defaults.model : agent === "copilot" ? "auto" : "Codex default";
    function changeAgent(nextAgent) {
      const updated = { ...value, agent: nextAgent || undefined };
      if (!efforts[nextAgent || defaults.agent].includes(value.effort)) delete updated.effort;
      change(updated);
    }
    return h("fieldset", { className: "space-y-2 rounded border p-3", disabled },
      h("legend", { className: "px-1 font-medium" }, label,
        defaults.profile && h("span", { className: "ml-2 text-sm text-muted-foreground" }, defaults.profile)),
      h("div", { className: "flex flex-wrap gap-3" },
        select("Worker", value.agent || "", [
          ["", "Inherit (" + defaults.agent + ")"], ["codex", "Codex"], ["copilot", "Copilot"],
        ], changeAgent),
        h("label", { className: "flex flex-col gap-1 text-sm" }, "Model",
          h("input", { className: fieldClass, value: value.model || "", placeholder: model || "Worker default",
            onChange: (event) => change({ ...value, model: event.target.value }) })),
        select("Reasoning effort", value.effort || "", [
          ["", "Worker default"], ...naturalOptions(efforts[agent]),
        ], (effort) => change({ ...value, effort: effort || undefined }))),
      h("label", { className: "flex items-center gap-2 text-sm" },
        h("input", { type: "checkbox", checked: value.unsafe === true,
          onChange: (event) => change({ ...value, unsafe: event.target.checked || undefined }) }),
        "Unsafe mode (Hermes host access)"));
  }

  function CardConfiguration({ card, board, efforts, refresh }) {
    const [edit, setEdit] = useState(null);
    const [busy, setBusy] = useState(false);
    const [message, setMessage] = useState(null);
    const url = cardsURL + "/" + encodeURIComponent(card.id);
    const configuration = edit ? edit.value : card.configuration;
    const changed = edit && JSON.stringify(edit.value) !== JSON.stringify(edit.expected);

    function change(role, settings) {
      const cleaned = Object.fromEntries(Object.entries(settings).filter(([, value]) => value));
      const next = { ...configuration };
      if (Object.keys(cleaned).length) next[role] = cleaned;
      else delete next[role];
      setEdit({ value: next, expected: edit ? edit.expected : card.configuration });
      setMessage(null);
    }

    async function apply(event) {
      event.preventDefault();
      const unsafe = roles.filter(([role]) => configuration[role]?.unsafe &&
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

    const links = Object.entries(card.links).flatMap(([kind, urls]) => urls.map((url) =>
      h("li", { key: kind + url }, h("a", { href: url, target: "_blank", rel: "noopener noreferrer",
        className: "underline break-all" }, linkLabels[kind] + " · " + url.replace("https://github.com/", "")))));

    return h(Card, null,
      h(CardHeader, null,
        h(CardTitle, null, card.title),
        h("p", { className: "text-sm text-muted-foreground" },
          [card.id, card.status, card.assignee || "Unassigned"].join(" · "))),
      h(CardContent, { className: "space-y-3" },
        links.length > 0 && h("ul", { className: "space-y-1 text-sm" }, links),
        card.reason && h("div", null, h("p", { className: "text-sm font-medium" }, "Block reason"),
          h("pre", { className: "whitespace-pre-wrap break-words rounded border p-2 text-sm" }, card.reason)),
        card.settings_error ? h("p", { role: "alert" }, card.settings_error) :
          h("form", { onSubmit: apply, className: "space-y-3" },
            h("div", { className: "grid gap-3 lg:grid-cols-2" },
              roles.map(([role, label]) => h("div", { key: role },
                workerFields(label, configuration[role] || {}, card.defaults[role], efforts,
                  (settings) => change(role, settings), busy)))),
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
          h(CardConfiguration, { key: data.board + "/" + card.id, board: data.board, card, efforts: data.efforts, refresh })
        ) : h("p", null, "No active cards match these filters."))
        : !error && h("p", { role: "status" }, "Loading active cards…"));
  }

  function Workflow() {
    const [tab, setTab] = useState("settings");
    const tabs = [["settings", "Settings"], ["cards", "Cards"]];
    function activate(event, index) {
      const target = { ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1 }[event.key];
      if (target === undefined) return;
      event.preventDefault();
      setTab(tabs[target][0]);
      document.getElementById("workflow-" + tabs[target][0] + "-tab").focus();
    }
    return h("section", { className: "space-y-4 p-4" },
      h("h1", { className: "text-2xl font-semibold" }, "Workflow"),
      h("div", { role: "tablist", "aria-label": "Workflow", className: "flex gap-2" },
        tabs.map(([name, label], index) => h("button", {
          type: "button", role: "tab", id: "workflow-" + name + "-tab", key: name,
          className: buttonClass + (tab === name ? " font-semibold underline" : ""),
          "aria-selected": tab === name, tabIndex: tab === name ? 0 : -1,
          "aria-controls": "workflow-" + name + "-panel",
          onClick: () => setTab(name), onKeyDown: (event) => activate(event, index),
        }, label))),
      tab === "cards" ? h("div", { id: "workflow-cards-panel", role: "tabpanel", "aria-labelledby": "workflow-cards-tab" }, h(Cards)) :
        h("div", { id: "workflow-settings-panel", role: "tabpanel", "aria-labelledby": "workflow-settings-tab" },
          h(Settings)));
  }

  window.__HERMES_PLUGINS__.register("hermes-kanban-workflow", Workflow);
})();
