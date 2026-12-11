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

  function Workflow() {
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

    return h("section", { className: "space-y-4 p-4" },
      h("h1", { className: "text-2xl font-semibold" }, "Workflow"),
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

  window.__HERMES_PLUGINS__.register("hermes-kanban-workflow", Workflow);
})();
