const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

let chromium;
try { ({chromium} = require("playwright")); }
catch (_) {
  console.log("SKIP: Playwright is unavailable");
  process.exit(0);
}

const browserPath = process.env.AVERON_TEST_BROWSER || [
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(fs.existsSync);
if (!browserPath || !fs.existsSync(browserPath)) {
  console.log("SKIP: a local Chromium browser is unavailable");
  process.exit(0);
}

const fixture = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const staticRoot = path.resolve(__dirname, "../../averon_import/static");
const source = fs.readFileSync(path.join(staticRoot, "app.js"), "utf8");
const bootstrapIndex = source.lastIndexOf("\nsetupEvents();");
assert(bootstrapIndex > 0);
const html = fixture.html
  .replace(/<script src="\/static\/[^"]+" defer><\/script>/g, "")
  .replace(/<link rel="stylesheet" href="\/static\/[^"]+">/g, "");

async function run() {
  const browser = await chromium.launch({
    executablePath: browserPath,
    headless: true,
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
  });
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 1050}, serviceWorkers: "block"});
    const network = [];
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/*", async route => {
      if (route.request().url() === "http://averon.test/") {
        await route.fulfill({contentType: "text/html; charset=utf-8", body: html});
      } else {
        network.push(route.request().url());
        await route.abort();
      }
    });
    await page.goto("http://averon.test/");
    await page.addStyleTag({path: path.join(staticRoot, "styles.css")});
    await page.addScriptTag({path: path.join(staticRoot, "ai_first_ui.js")});
    await page.addScriptTag({content: source.slice(0, bootstrapIndex)});
    await page.evaluate(({row, documentId, url, current, saved}) => {
      state.document = {document_id: documentId};
      state.result = {revision: 3};
      state.sourcing.historyStatusLoaded = true;
      window.fixtureRequests = [];
      let reads = 0;
      window.fetch = async (target, options = {}) => {
        const method = options.method || "GET";
        const body = options.body ? JSON.parse(options.body) : null;
        fixtureRequests.push({method, target, body});
        let data;
        if (method === "POST" && target === url) {
          data = {run_id: current.run.run_id};
        } else if (method === "GET" && target === url) {
          data = {...saved, current: false};
        } else if (method === "GET" && target === url + "/" + current.run.run_id) {
          data = reads++ === 0
            ? {current: true, run: {...current.run, status: "running", cards: current.run.cards.slice(0, 1)}}
            : current;
        } else if (method === "PUT" && target === url + "/" + current.run.run_id + "/selection") {
          data = saved;
        } else {
          throw new Error("Unexpected request " + method + " " + target);
        }
        return new Response(JSON.stringify(data), {headers: {"content-type": "application/json"}});
      };
      setupEvents();
      openSourcingForRow(row);
    }, fixture);

    const launch = page.locator("#internet-sourcing-start");
    await launch.waitFor({state: "visible"});
    assert.deepEqual(await page.evaluate(() => fixtureRequests), []);
    await launch.click();
    await page.getByText("Проверяем предложения", {exact: true}).waitFor();
    assert.equal(await page.locator("#sourcing-content .offer-card").count(), 1);
    await page.getByText("Поиск завершён", {exact: true}).waitFor();
    assert.equal(await page.locator("#sourcing-source-mode").isVisible(), false);

    const content = page.locator("#sourcing-content");
    const cards = content.locator(".offer-card");
    assert.equal(await cards.count(), 2);
    assert.match(await cards.nth(0).innerText(), /1250\.40 RUB \/ комплект/);
    assert.equal(await cards.nth(0).getByRole("link").getAttribute("href"), "https://supplier.example/compensator");
    assert.match(await cards.nth(1).innerText(), /Цена не подтверждена/);
    assert.doesNotMatch(await cards.nth(1).innerText(), /\/ шт\./);
    await cards.nth(1).getByRole("button", {name: "Сохранить предложение"}).click();
    const selected = cards.nth(1).getByRole("button", {name: "Предложение сохранено"});
    await selected.waitFor();
    assert.equal(await selected.isDisabled(), true);
    assert.deepEqual(await page.evaluate(() => fixtureRequests.at(-1)), {
      method: "PUT",
      target: fixture.url + "/" + fixture.current.run.run_id + "/selection",
      body: {
        card_id: fixture.current.run.cards[1].card_id,
        variant_id: fixture.current.run.cards[1].variant_id,
        card_version: fixture.current.run.cards[1].card_version,
      },
    });
    await cards.nth(0).locator("summary").click();
    assert.match(await cards.nth(0).innerText(), /Когерентность фронта.*0,92/);
    if (process.env.AVERON_LITE_SCREENSHOT) {
      await page.screenshot({path: process.env.AVERON_LITE_SCREENSHOT});
    }

    await page.evaluate(row => {
      document.querySelector("#sourcing-modal").close();
      openSourcingForRow(row);
    }, fixture.row);
    await page.locator("#internet-sourcing-latest").click();
    await page.getByText("Позиция изменилась. Для нового выбора повторите поиск.").waitFor();
    assert.equal(await content.getByRole("button", {name: "Сохранить предложение"}).count(), 0);
    assert.deepEqual(errors, []);
    assert.deepEqual(network, []);
    console.log("PASS: real sourcing modal, progressive results, saved unpriced offer, stale selection and zero browser network requests");
  } finally {
    await browser.close();
  }
}

run().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
