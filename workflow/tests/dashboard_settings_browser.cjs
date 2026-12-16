const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { readFileSync, existsSync, writeFileSync, unlinkSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright-core");

const fixture = JSON.parse(readFileSync(process.argv[2], "utf8"));
const endpoint = "/api/plugins/hermes-kanban-workflow/settings";

function resolve() {
  const script = [
    "from roles import configured_review_target",
    "from kanban import workprompt_snapshot",
    "import json",
    "print(json.dumps([configured_review_target(), workprompt_snapshot('developer')['text']]))",
  ].join("\n");
  return JSON.parse(execFileSync(fixture.python, ["-B", "-c", script],
    { cwd: join(fixture.home, "kanban-workflow/code"), encoding: "utf8" }));
}

async function verifyWorkerWarning(page) {
  await page.getByRole("tab", { name: "Cards" }).click();
  const warning = page.getByText(/^Long-running · .* elapsed$/);
  await warning.waitFor();
  await page.getByText(/Last verified progress · Active command verified · .* ago/).waitFor();
  await page.getByText("t_142 · running · developer", { exact: true }).waitFor();
  const cardEndpoint = endpoint.replace(/settings$/, "cards");
  const cards = await page.evaluate((url) => window.__HERMES_PLUGIN_SDK__.fetchJSON(url), cardEndpoint);
  assert.ok(!JSON.stringify(cards).includes(fixture.secret));
  assert.ok(cards.cards[0].long_running.elapsed_seconds >= 2400);
  assert.equal(cards.cards[0].reason, null);
  await page.reload();
  await warning.waitFor();
  const resultPath = join(fixture.runDir, "worker-result.json");
  writeFileSync(resultPath, '{"status":"ready"}');
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await warning.waitFor({ state: "hidden" });
  unlinkSync(resultPath);
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await warning.waitFor();
  const stopPath = join(fixture.runDir, "worker-stop.json");
  const stale = await page.evaluate(async ({ url, runId }) => {
    const result = await window.__HERMES_PLUGIN_SDK__.authedFetch(url + "/t_142/stop", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ board: "default", run_id: runId + 1 }),
    });
    return result.status;
  }, { url: cardEndpoint, runId: fixture.runId });
  assert.equal(stale, 409);
  assert.equal(existsSync(stopPath), false);
  const stop = page.getByRole("button", { name: "Stop worker" });
  page.once("dialog", (dialog) => dialog.dismiss());
  await stop.click({ timeout: 30000 });
  assert.equal(existsSync(stopPath), false);
  page.once("dialog", (dialog) => dialog.accept());
  await stop.click({ timeout: 30000 });
  await page.getByText("Worker stop requested.").waitFor({ timeout: 30000 });
  await warning.waitFor({ state: "hidden" });
  assert.ok(existsSync(stopPath));
}

async function verifyGraphs(page) {
  const url = endpoint.replace(/settings$/, "graphs");
  assert.equal((await fetch(fixture.url + url)).status, 401);
  await page.getByRole("tab", { name: "Graphs" }).click();
  const timeline = page.getByRole("img", { name: "Host samples and task events on a shared timeline" });
  await timeline.waitFor();
  const data = await page.evaluate((path) => window.__HERMES_PLUGIN_SDK__.fetchJSON(path), url);
  assert.ok(!JSON.stringify(data).includes(fixture.secret));
  const replay = data.board_history.events.filter((event) => event.card === "t_207");
  assert.deepEqual(replay.map((event) => event.state), ["queued", "claimed", "deferred", "claimed", "deferred", "hold"]);
  assert.deepEqual(replay.filter((event) => event.admission).map((event) =>
    [event.at, event.admission.available_mib, event.admission.limit]), [
    [fixture.replayNow - 1900, 605.75, 1024],
    [fixture.replayNow - 1300, 811.04, 1024],
  ]);
  assert.equal(replay.at(-1).at, fixture.replayNow - 300);

  await page.getByLabel("Time range", { exact: true }).selectOption("1h");
  await timeline.waitFor();
  await page.getByLabel("Task", { exact: true }).selectOption("t_207");
  const inspect = page.getByLabel("Inspect a task event");
  const refusal = replay.findLast((event) => event.admission);
  await inspect.selectOption(String(refusal.id));
  const detailPanel = page.getByRole("region", { name: "Timeline details" });
  const details = detailPanel.getByText(/Available memory below the admission floor.*811\.04 MiB available/);
  await details.waitFor();
  const utc = await details.textContent();
  await page.getByLabel("Time zone", { exact: true }).selectOption("local");
  await details.waitFor();
  assert.notEqual(await details.textContent(), utc);
  await inspect.selectOption(String(replay.at(-1).id));
  await detailPanel.getByText(/Synthetic #207 replay · Operator hold/).waitFor();
  assert.equal(await inspect.locator("option").filter({ hasText: "Synthetic completed task" }).count(), 0);

  const filtered = await page.evaluate((path) => window.__HERMES_PLUGIN_SDK__.fetchJSON(path), url + "?window=1h&card=t_207");
  const secondRefusal = filtered.board_history.events.find((event) => event.id === refusal.id);
  const position = await timeline.boundingBox();
  const x = 152 + (secondRefusal.at - filtered.start) * (position.width - 176) / (filtered.end - filtered.start);
  await timeline.hover({ position: { x, y: 300 } });
  await details.waitFor();
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.argv[3] });
  try {
    const page = await browser.newPage({ timezoneId: fixture.graphsOnly ? "America/New_York" : undefined });
    page.on("pageerror", (error) => console.error("Page error", error.message));
    page.on("response", async (response) => {
      if (response.url().includes("/api/plugins/hermes-kanban-workflow/") && response.status() >= 500) {
        console.error("Settings endpoint failure", response.status(), await response.text());
      }
    });
    page.setDefaultTimeout(15000);
    assert.equal((await fetch(fixture.url + endpoint)).status, 401);
    const unauth = await fetch(fixture.url + endpoint, { method: "PUT", body: "{}" });
    assert.equal(unauth.status, 401);
    if (fixture.launch) {
      await page.goto(fixture.launch).catch(() => { throw new Error("Native dashboard launch failed"); });
      await page.waitForURL((url) => url.pathname === "/").catch(() => {
        throw new Error("Native dashboard did not redeem its launch link");
      });
    }
    await page.goto(fixture.url + "/workflow");
    if (fixture.graphsOnly) {
      await verifyGraphs(page);
      return;
    }
    await verifyWorkerWarning(page);
    if (fixture.workerProgressOnly) return;
    await page.getByRole("tab", { name: "Settings" }).click();
    await page.getByRole("table", { name: "Settings inventory" }).waitFor().catch(async (error) => {
      console.error((await page.locator("body").innerText()).slice(0, 2500));
      throw error;
    });
    await page.getByText("Project/board.yaml · inherited value reviewer").waitFor();
    await page.getByText("Installed code/board.yaml · review_profile", { exact: true }).waitFor();
    await page.getByRole("row", { name: /Dashboard launch and access/ })
      .getByText("On when a port is configured", { exact: true }).waitFor();
    await page.getByRole("row", { name: /GitHub App publication and key/ })
      .getByText("local key", { exact: true }).waitFor();
    await page.getByRole("row", { name: /Native command allowlist Profile · reviewer/ })
      .getByText("No commands declared for this profile", { exact: true }).waitFor();
    await page.getByRole("row", { name: /Publication attribution/ })
      .getByText("System hostname (redacted)", { exact: true }).waitFor();
    assert.match(readFileSync(join(fixture.home, "kanban-workflow/code/board.yaml"), "utf8"),
      /^review_profile: reviewer$/m);
    assert.equal(existsSync(join(fixture.checkout, "board.yaml")), false);
    const initial = await page.evaluate(async (endpoint) =>
      window.__HERMES_PLUGIN_SDK__.fetchJSON(endpoint), endpoint);
    const payload = { setting: "review", profile: null, version: initial.routing.version, value: "coordinator" };
    const request = async (data) => page.evaluate(async ({ endpoint, data }) => {
      const result = await window.__HERMES_PLUGIN_SDK__.authedFetch(endpoint,
        { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
      return [result.status, await result.text()];
    }, { endpoint, data });
    assert.equal((await request({ ...payload, version: fixture.foreignVersion }))[0], 409);
    const invalid = await request({ ...payload, value: fixture.secret });
    assert.equal(invalid[0], 400);
    assert.ok(!invalid[1].includes(fixture.secret));
    assert.deepEqual(resolve(), ["reviewer", fixture.originalPrompt]);

    await page.getByRole("combobox", { name: /Default review profile/ }).selectOption("coordinator");
    await page.getByRole("button", { name: "Save default review profile" }).click();
    await page.getByText(/Effective value is coordinator/).waitFor();
    assert.equal((await request(payload))[0], 409);
    assert.match(readFileSync(join(fixture.checkout, "board.yaml"), "utf8"), /review_profile: coordinator/);

    await page.locator("summary").filter({ hasText: /^developer$/ }).click();
    await page.getByText("Project/developer/prompt.md", { exact: true }).first().waitFor();
    const settings = page.locator("details").filter({ has: page.locator("summary", { hasText: /^developer$/ }) });
    const suggestions = settings.getByRole("combobox", { name: "Worker model suggestions", exact: true });
    const workerModel = settings.getByRole("textbox", { name: "Worker model", exact: true });
    const workerEffort = settings.getByRole("textbox", { name: "Reasoning effort", exact: true });
    const saveWorker = settings.getByRole("button", { name: "Save profile worker" });
    await suggestions.selectOption({ label: "listed-codex (recommended)" });
    await settings.getByRole("combobox", { name: "Reasoning effort suggestions", exact: true }).selectOption({ label: "high" });
    await saveWorker.click();
    await settings.getByText(/Effective worker codex · listed-codex · Requested effort high/).waitFor();
    const path = join(fixture.checkout, "developer/worker.yaml");
    const fromPickers = readFileSync(path, "utf8");
    await workerModel.fill("omitted-model");
    await workerEffort.fill("omitted-effort");
    await saveWorker.click();
    await settings.getByText(/Effective worker codex · omitted-model · Requested effort omitted-effort/).waitFor();
    await workerModel.fill("listed-codex");
    await workerEffort.fill("high");
    await saveWorker.click();
    await settings.getByText(/Effective worker codex · listed-codex · Requested effort high/).waitFor();
    assert.equal(readFileSync(path, "utf8"), fromPickers);
    await workerEffort.fill("unsupported-effort");
    await saveWorker.click();
    await settings.getByRole("alert").getByText(/Choose a supported level/).waitFor();
    assert.equal(readFileSync(path, "utf8"), fromPickers);
    await workerModel.fill("");
    await workerEffort.fill("");
    await saveWorker.click();
    await settings.getByText(/Effective worker codex · fixture-default · Default effort/).waitFor();
    await page.getByRole("textbox", { name: "Project prompt replacement", exact: true }).fill(fixture.replacement);
    await page.getByRole("button", { name: "Commit project prompt" }).click();
    await page.getByText(/Committed locally at/).waitFor();
    await page.reload();
    await page.getByRole("button", { name: "Restore inherited review profile" }).waitFor();
    assert.deepEqual(resolve(), ["coordinator", fixture.replacement]);
    assert.equal(readFileSync(join(fixture.checkout, "developer/prompt.md"), "utf8"), fixture.replacement);
    const after = await page.evaluate((endpoint) => window.__HERMES_PLUGIN_SDK__.fetchJSON(endpoint), endpoint);
    assert.ok(!JSON.stringify([initial, after]).includes(fixture.secret));
    assert.ok(!JSON.stringify(after).includes(fixture.replacement.trim()));

    await page.getByRole("button", { name: "Restore inherited review profile" }).click();
    await page.getByText(/Effective value is reviewer/).waitFor();
    await page.locator("summary").filter({ hasText: /^developer$/ }).click();
    await page.getByRole("textbox", { name: "Project prompt replacement", exact: true }).fill(fixture.originalPrompt);
    await page.getByRole("button", { name: "Commit project prompt" }).click();
    await page.getByText(/Committed locally at/).waitFor();
    await page.reload();
    await page.getByText("Project/board.yaml · inherited value reviewer").waitFor();
    assert.deepEqual(resolve(), ["reviewer", fixture.originalPrompt]);
    assert.equal(existsSync(join(fixture.checkout, "board.yaml")), false);

    await page.getByRole("tab", { name: "Cards" }).click();
    await page.getByText("Synthetic active turn", { exact: true }).waitFor();
    const developer = page.getByRole("group", { name: /Developer/ });
    await developer.getByRole("textbox", { name: "Model", exact: true }).fill("card-manual");
    await developer.getByRole("textbox", { name: "Reasoning effort", exact: true }).fill("card-effort");
    await page.getByRole("button", { name: "Save worker settings" }).click();
    await developer.getByText(/Effective worker codex · card-manual · Requested effort card-effort/).waitFor();
    await developer.getByRole("textbox", { name: "Model", exact: true }).fill("");
    await developer.getByRole("textbox", { name: "Reasoning effort", exact: true }).fill("");
    await page.getByRole("button", { name: "Save worker settings" }).click();
    await developer.getByText(/Effective worker codex · fixture-default · Default effort/).waitFor();

    await page.getByRole("tab", { name: "Profiles" }).click();
    await page.getByRole("combobox", { name: "Profile", exact: true }).selectOption("developer");
    const nativeModel = page.getByRole("textbox", { name: "Hermes model", exact: true });
    const nativeEffort = page.getByRole("textbox", { name: "Hermes reasoning effort", exact: true });
    const saveNative = page.getByRole("button", { name: "Save Hermes model and effort" });
    await nativeModel.fill("native-only-model").catch(async (error) => {
      console.error((await page.locator("body").innerText()).slice(0, 2500));
      throw error;
    });
    await nativeEffort.fill("manual-provider-tier");
    await saveNative.click();
    await page.getByText(/native-only-model · Requested effort manual-provider-tier/).waitFor();
    assert.doesNotMatch(readFileSync(path, "utf8"), /native-only-model|manual-provider-tier/);
    await nativeEffort.fill("");
    await nativeModel.fill("synthetic");
    await saveNative.click();
    await page.getByText(/synthetic · Default effort/).waitFor();
  } finally {
    await browser.close();
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
