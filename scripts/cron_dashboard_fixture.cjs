const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const [playwright, executablePath, origin, runtime, foreignRevision] = process.argv.slice(2);
const { chromium } = require(playwright);
const cron = "/api/plugins/hermes-kanban-workflow/cron";

async function main() {
  const browser = await chromium.launch({ executablePath, args: ["--disable-background-networking"] });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(30000);
    await page.route("**/*", (route) => route.request().url().startsWith(origin + "/") ?
      route.continue() : route.abort());
    page.on("response", async (response) => {
      if (response.url().includes(cron) && response.status() >= 400) {
        console.log("Cron fixture response", response.status(), await response.text().catch(() => ""));
      }
    });
    page.on("pageerror", (error) => console.error("Fixture dashboard page error:", error.message));
    await page.goto(origin + "/workflow");
    try {
      await page.getByRole("link", { name: "Manage Cron schedules and runs" }).click();
    } catch (error) {
      console.error("Fixture dashboard at", page.url(), (await page.locator("body").innerText()).slice(0, 1000));
      throw error;
    }
    await page.getByRole("heading", { name: "Cron", exact: true }).waitFor();
    const row = (name) => page.getByRole("row").filter({ has: page.getByRole("cell", { name, exact: true }) });
    const strategic = () => page.getByRole("heading", { name: "strategic", exact: true }).locator("xpath=../..");
    await page.getByText("5 3 * * * · Enabled · Inherited schedule", { exact: true }).waitFor();
    await page.getByText("Schedules use Etc/UTC.", { exact: false }).waitFor();
    await row("plan").getByText("Enabled · Inherited", { exact: true }).waitFor();

    const call = (method, body, suffix = "") => page.evaluate(async ({ cron, method, body, suffix }) => {
      try {
        return { data: await window.__HERMES_PLUGIN_SDK__.fetchJSON(cron + suffix, {
          method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        }) };
      } catch (error) {
        return { error: error.message };
      }
    }, { cron, method, body, suffix });
    const original = (await call("GET")).data.revision;
    const foreign = await call("PUT", {
      revision: foreignRevision, job: "strategic", operation: "job", override: { schedule: "* * * * *" },
    });
    assert.match(foreign.error, /settings changed/i);
    assert.equal((await call("GET")).data.revision, original);
    const run = (revision, confirm = true, element = "plan") =>
      call("POST", { revision, job: "strategic", element, confirm }, "/run");

    for (const [endpoint, method] of [[cron, "GET"], [cron, "PUT"], [cron + "/run", "POST"]]) {
      const response = await fetch(origin + endpoint, {
        method, headers: { "Content-Type": "application/json" }, body: method === "GET" ? undefined : "{}",
      });
      assert.equal(response.status, 401);
    }

    await strategic().getByRole("button", { name: "Edit job" }).click();
    await page.getByLabel("Schedule override").fill("invalid");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await page.getByRole("alert").getByText(/five-field cron expression/).waitFor();
    await page.getByLabel("Schedule override").fill("* * * * *");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await page.getByText("* * * * * · Enabled · Project schedule", { exact: true }).waitFor();
    const stale = await call("PUT", { revision: original, job: "strategic", operation: "job", override: {} });
    assert.match(stale.error, /settings changed/i);

    await row("plan").getByRole("button", { name: "Edit", exact: true }).click();
    await page.getByLabel("Mode override").fill("fixture");
    await page.getByLabel("Set replacement prompts").check();
    await page.getByLabel("Replacement prompts", { exact: true }).fill("../missing.md");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await page.getByRole("alert").getByText(/regular prompt file/).waitFor();
    await page.getByLabel("Replacement prompts", { exact: true }).fill("fixture.md");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await row("plan").getByText(/fixture.md/).waitFor();

    await page.reload();
    await row("plan").getByText("architect · fixture", { exact: true }).waitFor();
    const revision = (await call("GET")).data.revision;
    assert.match((await run(revision, false)).error, /confirm/i);
    assert.match((await run(revision, true, "architect-memory")).error, /disabled or removed/i);
    const scheduleLocks = path.join(runtime, "schedule-locks");
    fs.mkdirSync(scheduleLocks, { recursive: true });
    for (const [file, refusal] of [
      [path.join(runtime, "proxy-cron.lock"), /already active/i],
      [path.join(scheduleLocks, "architect.lock"), /architect run is already active/i],
    ]) {
      const hold = spawn("flock", [file, "sh", "-c", "echo locked; read release"]);
      const closed = new Promise((resolve) => hold.once("close", resolve));
      try {
        await new Promise((resolve, reject) => {
          hold.once("error", reject);
          hold.once("exit", (code) => reject(new Error("Fixture lock exited " + code)));
          hold.stdout.once("data", resolve);
        });
        assert.match((await run(revision)).error, refusal);
      } finally {
        hold.stdin.end("\n");
        await closed;
      }
    }
    page.once("dialog", async (dialog) => {
      assert.match(dialog.message(), /strategic \/ plan/);
      await dialog.accept();
    });
    await row("plan").getByRole("button", { name: "Run once" }).click();
    await page.getByText("strategic / plan completed.", { exact: true }).waitFor({ timeout: 85000 });

    await row("architect-memory").getByRole("button", { name: "Restore" }).click();
    await row("architect-memory").getByText("Enabled · Project").waitFor();
    await row("architect-memory").getByRole("button", { name: "Edit", exact: true }).click();
    await page.getByLabel("Enabled override").selectOption("false");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await row("architect-memory").getByText("Disabled · Project").waitFor();

    await strategic().getByRole("button", { name: "Add element" }).click();
    await page.getByLabel("Element name").fill("fixture-failure");
    await page.getByLabel("Profile override").selectOption("architect");
    await page.getByLabel("Mode override").fill("fixture-unavailable");
    await page.getByLabel("Set replacement prompts").check();
    await page.getByLabel("Replacement prompts", { exact: true }).fill("fixture.md");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await row("fixture-failure").getByText("Enabled · Project").waitFor();
    page.once("dialog", (dialog) => dialog.accept());
    await row("fixture-failure").getByRole("button", { name: "Run once" }).click();
    await page.getByRole("alert").getByText(/selected element failed/i).waitFor();
    page.once("dialog", (dialog) => dialog.accept());
    await row("fixture-failure").getByRole("button", { name: "Remove" }).click();
    await page.getByText("Cron settings saved.", { exact: false }).waitFor();
    assert.equal(await row("fixture-failure").count(), 0);

    page.once("dialog", (dialog) => dialog.accept());
    await row("architect-memory").getByRole("button", { name: "Remove" }).click();
    await row("architect-memory").getByText("Removed · Project").waitFor();
    await row("architect-memory").getByRole("button", { name: "Restore" }).click();
    await row("architect-memory").getByText("Enabled · Inherited").waitFor();
    await row("architect-memory").getByRole("button", { name: "Edit", exact: true }).click();
    await page.getByLabel("Enabled override").selectOption("false");
    await page.getByRole("button", { name: "Save Cron settings" }).click();
    await row("architect-memory").getByText("Disabled · Project").waitFor();

    fs.writeFileSync(path.join(runtime, "uninstalled"), "");
    try {
      assert.match((await run((await call("GET")).data?.revision)).error, /uninstalled/i);
    } finally {
      fs.unlinkSync(path.join(runtime, "uninstalled"));
    }
    await page.getByRole("tab", { name: "Cards" }).click();
    await page.getByRole("searchbox", { name: "Find a card" }).waitFor();
    await page.getByRole("tab", { name: "Profiles" }).click();
    await page.getByLabel("Profile", { exact: true }).waitFor();
    await page.evaluate(() => { window.location.hash = "profile/architect"; });
    await page.getByRole("region", { name: "architect history" }).waitFor();
    await page.getByRole("tab", { name: "Cron" }).click();
    await page.getByRole("heading", { name: "Cron", exact: true }).waitFor();
    await page.evaluate(() => window.history.back());
    await page.getByRole("region", { name: "architect history" }).waitFor();
    console.log("Installed Workflow browser journey passed, including validation, stale save, authorization, overlap, failed run and Profiles navigation.");
  } finally {
    await browser.close();
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
