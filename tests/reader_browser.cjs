// Optional offline browser checks. Run with Node and an available Playwright installation.
const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");
const { chromium, devices } = require(process.env.PLAYWRIGHT_MODULE || "playwright");

const url = pathToFileURL(process.argv[2]).href;
const selector = (action) => '[data-action="' + action + '"]';
const active = ".slide:not([inert])";

async function open(context) {
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  const network = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("request", (request) => {
    if (/^https?:/.test(request.url())) network.push(request.url());
  });
  await page.goto(url);
  await page.locator("html.interactive").waitFor();
  return { page, errors, network };
}

async function counter(page, expected) {
  await page.waitForFunction(
    (message) => document.querySelector("#footer-counter").textContent === message,
    expected,
    { timeout: 8000 },
  );
}

async function swipe(cdp, x, y, dx, dy) {
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
  for (let i = 1; i <= 12; i++) {
    await cdp.send("Input.dispatchTouchEvent", {
      type: "touchMove", touchPoints: [{ x: x + dx * i / 12, y: y + dy * i / 12 }],
    });
  }
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
}

async function desktop(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, offline: true });
  const { page, errors, network } = await open(context);
  const position = (element) => page.locator(active + " " + element).boundingBox();
  const central = await position(".central");
  const messages = await position(".messages");
  const details = await position(".context");
  assert.equal(central.y, details.y);
  assert(central.x < details.x && messages.y > central.y);
  assert.equal(await page.locator(selector("previous")).isDisabled(), true);
  assert.equal(await page.locator(".slide[inert]").count(), 3);
  assert.equal(await page.locator("progress").getAttribute("max"), "3");

  await page.locator(selector("next")).click();
  await counter(page, "Article 2 of 3");
  assert.equal(await page.locator("html").getAttribute("data-topic"), "ai");
  assert.equal(await page.locator("progress").getAttribute("value"), "2");
  await page.locator(active + " " + selector("bookmark")).click();
  await page.keyboard.press("g");
  assert.equal(await page.locator("#index").evaluate((dialog) => dialog.open), true);
  await page.locator("#search").fill("Machine Learning");
  assert.equal(await page.locator("#index-list li").count(), 1);
  await page.locator("#search").press("ArrowRight");
  await counter(page, "Article 2 of 3");
  await page.locator("#search").fill("");
  await page.locator("#bookmarked").check();
  assert.match(await page.locator("#index-list").innerText(), /Bookmarked/);
  await page.locator("#bookmarked").uncheck();
  await page.locator("#number").fill("3");
  await page.locator("#number").press("Enter");
  await counter(page, "Article 3 of 3");
  assert.equal(await page.locator(active + " h1").evaluate((h) => document.activeElement === h), true);
  await page.keyboard.press("ArrowDown");
  assert(await page.locator(active).evaluate((slide) => slide.scrollTop) > 0);
  await page.keyboard.press("ArrowUp");
  assert.equal(await page.locator(active).evaluate((slide) => slide.scrollTop), 0);
  await page.keyboard.press("End");
  await counter(page, "Other Articles");
  assert.equal(await page.locator(selector("next")).isDisabled(), true);
  await page.keyboard.press("Home");
  await counter(page, "Article 1 of 3");
  await page.keyboard.press("Space");
  await counter(page, "Article 2 of 3");
  await page.keyboard.press("Shift+Space");
  await counter(page, "Article 1 of 3");
  await page.keyboard.press("ArrowRight");
  await counter(page, "Article 2 of 3");
  await page.evaluate(() => {
    window.openedLinks = [];
    document.addEventListener("click", (event) => {
      if (event.target.matches("a[data-link]")) {
        event.preventDefault();
        window.openedLinks.push([event.target.href, event.target.target]);
      }
    });
  });
  await page.keyboard.press("o");
  await page.keyboard.press("h");
  assert.deepEqual(await page.evaluate(() => window.openedLinks), [
    ["https://example.org/2", "_blank"],
    ["https://news.ycombinator.com/item?id=2", "_blank"],
  ]);
  await page.keyboard.press("t");
  assert.equal(await page.locator("html").getAttribute("data-theme"), "classic");
  await page.locator("#header-theme").selectOption("editorial");
  await page.keyboard.press("ArrowRight"); // Keep the focused select's native arrow behavior.
  await counter(page, "Article 2 of 3");
  await page.locator(".identity").click();
  await page.keyboard.press("d");
  assert.equal(await page.locator("html").getAttribute("data-dark"), "true");
  await page.keyboard.press("?");
  await page.locator("#help[open]").waitFor();
  await page.keyboard.press("Escape");
  await page.locator("#help").waitFor({ state: "hidden" });
  await page.keyboard.press("f");
  await page.waitForFunction(() => document.fullscreenElement === document.documentElement);
  assert.equal(await page.locator(".toolbar " + selector("fullscreen")).getAttribute("aria-pressed"), "true");
  await page.evaluate(() => document.exitFullscreen());
  await page.waitForFunction(() => document.documentElement.dataset.fullscreen === "false");
  assert.equal(await page.locator(".toolbar " + selector("fullscreen")).getAttribute("aria-pressed"), "false");
  await page.locator(".toolbar " + selector("fullscreen")).click();
  await page.waitForFunction(() => Boolean(document.fullscreenElement));
  await page.keyboard.press("f");
  await page.waitForFunction(() => !document.fullscreenElement);

  await page.reload();
  await counter(page, "Article 2 of 3");
  assert.equal(await page.locator("html").getAttribute("data-theme"), "editorial");
  assert.equal(await page.locator("html").getAttribute("data-dark"), "true");
  assert.equal(await page.locator(active + " " + selector("bookmark")).getAttribute("aria-pressed"), "true");
  await page.locator(active + " " + selector("share")).click();
  await page.locator("#share[open]").waitFor();
  assert.equal(await page.locator("#share-url").inputValue(), "https://example.org/2");
  await page.locator(selector("copy")).click();
  await page.waitForFunction(() => document.getElementById("share-status").textContent);
  assert.match(await page.locator("#share-status").innerText(), /Link copied|Select and copy/);
  await page.keyboard.press("Escape");

  // Test width under extra-large text and 150% page zoom.
  await page.locator(selector("settings")).click();
  await page.locator("#settings [data-pref=size]").selectOption("extra");
  await page.locator("#settings [data-pref=animations]").uncheck();
  await page.keyboard.press("Escape");
  await page.evaluate(() => { document.documentElement.style.zoom = "1.5"; });
  await page.waitForFunction(() => document.querySelector(".slide:not([inert])").getBoundingClientRect().left === 0);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.reload();
  await counter(page, "Article 2 of 3");
  assert.equal(await page.locator("html").getAttribute("data-size"), "extra");
  await page.locator(selector("settings")).click();
  assert.equal(await page.locator("#settings [data-pref=animations]").isChecked(), false);
  await page.evaluate(() => {
    localStorage.setItem("hn-reader:preferences", "{broken");
    localStorage.setItem("hn-reader:bookmarks", "[{},null]");
    localStorage.setItem("hn-reader:position:" + document.documentElement.dataset.digest, '"missing"');
  });
  await page.reload();
  await counter(page, "Article 1 of 3");
  assert.equal(await page.locator("html").getAttribute("data-theme"), "adaptive");
  assert.deepEqual(errors, []);
  assert.deepEqual(network, []);
  await context.close();
}

async function mobile(browser) {
  const context = await browser.newContext({ ...devices["iPhone 13"], offline: true, reducedMotion: "reduce" });
  await context.addInitScript(() => {
    Object.defineProperty(window, "localStorage", { get() { throw new Error("storage blocked"); } });
    Object.defineProperty(document, "fullscreenEnabled", { value: false });
  });
  const { page, errors, network } = await open(context);
  const cdp = await context.newCDPSession(page);
  assert.equal(await page.locator(".toolbar").isVisible(), false);
  const box = await page.locator(active + " .central").boundingBox();
  const detail = await page.locator(active + " .context").boundingBox();
  assert.equal(box.x, detail.x);
  assert(box.y < detail.y);
  assert((await page.locator(selector("next")).boundingBox()).height >= 44);
  await swipe(cdp, 332, 370, -267, 5);
  await counter(page, "Article 2 of 3");
  await swipe(cdp, 332, 375, -270, -4);
  await counter(page, "Article 3 of 3");
  const deckBox = await page.locator("#deck").boundingBox();
  await swipe(cdp, 195, deckBox.y + 0.85 * deckBox.height, -12, -0.65 * deckBox.height);
  await page.waitForFunction(() => document.querySelector(".slide:not([inert])").scrollTop > 0);
  await counter(page, "Article 3 of 3");
  await swipe(cdp, 65, 435, 260, 3);
  await counter(page, "Article 2 of 3");
  await page.locator(selector("next")).tap();
  await counter(page, "Article 3 of 3");
  assert.equal(await page.locator(active).evaluate((node) => node.scrollTop), 0);
  await page.setViewportSize({ width: 844, height: 390 });
  await page.waitForFunction(() => document.querySelector(".slide:not([inert])").getBoundingClientRect().left === 0);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.locator(selector("settings")).tap();
  await page.locator("#settings " + selector("fullscreen")).tap();
  await page.waitForFunction(() => document.documentElement.dataset.focus === "true");
  await page.locator(".focus-exit").tap();
  await page.locator("#header-counter").tap();
  await page.locator("#index[open]").waitFor();
  assert((await page.locator("#index").boundingBox()).height < 390);
  await page.locator("#index-list button").last().tap();
  await counter(page, "Other Articles");
  assert.deepEqual(errors, []);
  assert.deepEqual(network, []);
  await context.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN });
  try {
    await desktop(browser);
    console.log("Desktop reader: passed");
    await mobile(browser);
    console.log("Mobile reader and offline fallbacks: passed");
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
