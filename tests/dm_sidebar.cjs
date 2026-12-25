// 手动浏览器回归。用临时数据目录启动 matrix --runtime scripted --port 45152，
// 安装 playwright-core 后运行 node tests/dm_sidebar.cjs（默认使用 Edge）。
const assert = require("node:assert/strict");
const { chromium } = require("playwright-core");

async function check(browser) {
  const page = await browser.newPage({ baseURL: "http://127.0.0.1:45152" });
  page.setDefaultTimeout(5000);
  async function post(path, data) {
    const res = await page.request.post("/api/" + path, { data });
    assert(res.ok(), path + " " + res.status());
    return res.json();
  }
  await post("auth/register", { email: crypto.randomUUID() + "@example.org", password: crypto.randomUUID() });
  const me = await (await page.request.get("/api/me")).json();
  const name = "Alpha-" + crypto.randomUUID().slice(0, 8);
  const agents = [me.assistant_id, (await post("agents", { name, description: "QA" })).id];
  const sessions = [];
  for (const agent_id of agents) {
    const main = await post("conversations", { agent_id });
    for (let i = 1; i <= 2; i++) {
      const child = await post("conversations", { agent_id, new: true });
      await post("conversations/" + child.id + "/messages", { text: "Session " + i });
      sessions.push(`#dm-list > li:has(> a[href="#${main.id}"]) > ul > li > a[href="#${child.id}"]`);
    }
  }
  for (const project of [false, true]) {
    if (project) await post("projects", { name: "Example project", member_ids: agents });
    await page.goto("/");
    if (project) await page.waitForSelector("#project-chat-list a");
    await page.waitForSelector(sessions[0], { state: "attached" });
    for (const width of [787, 390, 620, 621, 979, 980, 981, 1440]) {
      await page.setViewportSize({ width, height: 960 });
      const listWidth = await page.locator("#dm-list").evaluate(el => el.clientWidth);
      console.log({ project, width, listWidth });
      assert(listWidth > 0);
      for (const selector of sessions) {
        await page.click(selector);
        await page.waitForSelector(selector + "[aria-current=page]");
      }
    }
  }
}

(async () => {
  const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "msedge" });
  try { await check(browser); } finally { await browser.close(); }
})();
