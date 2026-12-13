(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  const { createElement: h, useEffect, useState } = SDK.React;
  const { Card, CardHeader, CardTitle, CardContent } = SDK.components;

  function source(path, absent) {
    return path ? h("code", null, path) : absent;
  }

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

  function coreList(paths) {
    return h("ul", null, paths.map((path) => h("li", { key: path }, h("code", null, path))));
  }

  function Settings() {
    const [data, setData] = useState(null);
    const [failed, setFailed] = useState(false);
    useEffect(() => {
      let active = true;
      SDK.fetchJSON("/api/plugins/hermes-kanban-workflow/settings").then(
        (result) => { if (active) setData(result); },
        () => { if (active) setFailed(true); },
      );
      return () => { active = false; };
    }, []);

    return h("div", { className: "space-y-4" },
      failed ? h("p", { role: "alert" }, "Workflow settings are unavailable. Reload to try again.") :
        !data ? h("p", { role: "status" }, "Loading workflow settings…") :
          h(SDK.React.Fragment, null,
            h("p", null, "Board ", h("code", null, data.board)),
            table("Card routing", ["Assignment", "Profile", "Core worker prompts"],
              data.assignments.map(({ name, profile, core }) =>
                [name, name, profile || "Unconfigured", coreList(core)])),
            table("Scheduled roles", ["Schedule element", "Profile", "Prompt sources"],
              data.schedules.map(({ name, profile, prompts }) => [
                name, name, profile,
                h("ol", null, prompts.map(({ kind, path }, index) =>
                  h("li", { key: index }, kind + " ", h("code", null, path)))),
              ]), "No enabled schedule elements."),
            h("p", null, data.revision ? "Project prompt commit " : "No project prompt repository is bound.",
              data.revision && h("code", { className: "break-all" }, data.revision)),
            table("Profile prompt sources", ["Profile", "Hermes identity", "Committed project prompt", "Worker preset prompt"],
              data.profiles.map(({ profile, soul, project, worker }) => [
                profile, profile, source(soul, "No profile SOUL.md"),
                source(project, "No project override"), source(worker, "No project override"),
              ]), "No profiles are configured.")));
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
      const target = { ArrowLeft: 1 - index, ArrowRight: 1 - index, Home: 0, End: 1 }[event.key];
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
