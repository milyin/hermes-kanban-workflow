const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { readFileSync, existsSync } = require("node:fs");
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

async function checkCards(page) {
  await page.getByRole("tab", { name: "Cards" }).click();
  await page.getByText("Synthetic active turn", { exact: true }).waitFor();
  const attention = page.getByRole("combobox", { name: "Attention", exact: true });
  const technical = page.getByText("COORDINATOR ATTENTION: Synthetic recovery", { exact: true });
  const operator = page.getByText("NEEDS YOU: Synthetic policy choice", { exact: true });
  await attention.selectOption("coordinator");
  await technical.waitFor();
  await page.getByText("Synthetic fixture unavailable", { exact: true }).waitFor();
  await page.getByRole("button", { name: "Relaunch", exact: true }).waitFor();
  assert.equal(await operator.count(), 0);
  await attention.selectOption("operator");
  await operator.waitFor();
  await page.getByText("Select a policy", { exact: true }).waitFor();
  await page.getByText("Synthetic policy options conflict", { exact: true }).waitFor();
  await page.getByText("Resume the synthetic review", { exact: true }).waitFor();
  await page.getByText("NEEDS YOU: Synthetic permission", { exact: true }).waitFor();
  assert.equal(await technical.count(), 0);
  assert.equal(await page.getByRole("button", { name: "Relaunch", exact: true }).count(), 0);

  const results = await page.evaluate(async () => {
    const sdk = window.__HERMES_PLUGIN_SDK__;
    const cards = "/api/plugins/hermes-kanban-workflow/cards";
    const statuses = [];
    for (const [id, status] of [["t_126b", "triage"], ["t_126c", "blocked"]]) {
      const response = await sdk.authedFetch(cards + "/" + id + "/relaunch", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ board: "default", status }),
      });
      statuses.push([response.status, (await response.json()).detail]);
    }
    const { cards: readback } = await sdk.fetchJSON(cards);
    const holds = readback.filter((card) => card.needs_you)
      .map((card) => [card.id, card.status, card.title, card.can_relaunch]);
    return { statuses, holds };
  });
  assert.deepEqual(results.statuses, Array(2).fill([
    409, "The Coordinator must clear the operator escalation before work can resume.",
  ]));
  assert.deepEqual(results.holds, [
    ["t_126b", "triage", "NEEDS YOU: Synthetic policy choice", false],
    ["t_126c", "blocked", "NEEDS YOU: Synthetic permission", false],
  ]);
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.argv[3] });
  try {
    const page = await browser.newPage();
    page.on("pageerror", (error) => console.error("Page error", error.message));
    page.on("response", async (response) => {
      if (response.url().includes(endpoint) && response.status() >= 500) {
        console.error("Settings endpoint failure", response.status(), await response.text());
      }
    });
    page.setDefaultTimeout(15000);
    if (process.argv.includes("--cards-only")) {
      await page.goto(fixture.url + "/workflow");
      await checkCards(page);
      return;
    }
    assert.equal((await fetch(fixture.url + endpoint)).status, 401);
    const unauth = await fetch(fixture.url + endpoint, { method: "PUT", body: "{}" });
    assert.equal(unauth.status, 401);
    await page.goto(fixture.url + "/workflow");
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

    await checkCards(page);
  } finally {
    await browser.close();
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
