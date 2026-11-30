/**
 * 复赛路演前线上 Demo 实测（2026-11-30）
 * 试用账号 xiaozs 登录线上 ms.show（魔搭包裹页 iframe 内的 Streamlit 应用），验证登录 + 页面巡检。
 * 用法: node scripts/live_check_roadshow.mjs
 */
const { createRequire } = await import("module");
const require = createRequire(import.meta.url);
const { chromium } = require("C:/Users/52637/AppData/Roaming/npm/node_modules/playwright-core");

const BASE = "https://gsym236998-quantinsight-pro.ms.show";
const USER = "xiaozs";
const PASS = "Qi#635007";

const PAGES = [
  "AI 投研问答",
  "智能选股",
  "个股分析",
  "实时数据看板",
  "智能盯盘",
  "我的组合",
  "模拟交易",
  "智能指令",
  "另类数据仪表盘",
  "量化策略回测",
  "因子挖掘与IC测试",
  "宏观因子融合",
  "信号验证中心",
  "语义检索",
  "行业分析",
  "个人中心",
];

const ERROR_PATTERNS = [
  /Traceback \(most recent call last\)/,
  /TypeError:/,
  /ValueError:/,
  /KeyError:/,
  /AttributeError:/,
  /ImportError:/,
  /ModuleNotFoundError:/,
  /StreamlitAPIException:/,
];

const browser = await chromium.launch({
  headless: true,
  executablePath:
    "C:/Users/52637/AppData/Local/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-win64/chrome-headless-shell.exe",
});
const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
page.setDefaultTimeout(60000);

const result = { login: false, pages: {}, errors: [] };

// 等待 Streamlit 应用 frame 出现（魔搭包裹页 iframe）
async function appFrame() {
  for (let i = 0; i < 60; i++) {
    const f = page.frames().find((x) => x.url().includes("gsym236998-quantinsight-pro.ms.show") && !x.url().includes("xdomain"));
    if (f) {
      try {
        await f.waitForSelector('[data-testid="stAppViewContainer"]', { timeout: 5000 });
        return f;
      } catch {}
    }
    await page.waitForTimeout(2000);
  }
  return null;
}

try {
  await page.goto(BASE, { waitUntil: "load", timeout: 60000 });
  const frame = await appFrame();
  if (!frame) {
    console.log("[fatal] 未找到 Streamlit 应用 frame");
    process.exit(2);
  }
  console.log("[frame] OK", frame.url().slice(0, 80));

  // ---- 登录 ----
  await frame.waitForSelector('input[type="text"]', { timeout: 60000 });
  await frame.locator('input[type="text"]').first().fill(USER);
  await frame.locator('input[type="password"]').first().fill(PASS);
  await frame.getByRole("button", { name: "登录" }).click();
  await frame.waitForTimeout(8000);
  const body = await frame.locator("body").innerText();
  result.login = /智能选股|AI 投研问答|退出登录/.test(body);
  console.log(`[login] ${result.login ? "OK" : "FAIL"}`);
  await page.screenshot({ path: "live_check_01_login.png" });
  if (!result.login) console.log("[login] 文本片段:", body.slice(0, 300));

  // ---- 页面巡检（侧边栏 radio 导航） ----
  for (const target of PAGES) {
    try {
      // st.sidebar.radio 渲染为 label 文本，点击容器即可切换
      const item = frame.locator('[data-testid="stSidebar"]').getByText(target, { exact: false }).first();
      await item.click({ timeout: 12000 });
      await frame.waitForTimeout(3500);
      const t = await frame.locator("body").innerText();
      const hasErr = ERROR_PATTERNS.some((p) => p.test(t));
      result.pages[target] = hasErr ? "ERROR" : "OK";
      if (hasErr) {
        const m = t.match(/(Traceback[\s\S]{0,300})/);
        result.errors.push({ page: target, err: m ? m[1].replace(/\s+/g, " ") : "unknown" });
      }
      console.log(`[page] ${target} -> ${result.pages[target]}`);
    } catch (e) {
      result.pages[target] = "SKIP";
      console.log(`[page] ${target} -> SKIP (${e.message.slice(0, 60)})`);
    }
  }
  await page.screenshot({ path: "live_check_02_last_page.png" });
} catch (e) {
  console.log("[fatal]", e.message.slice(0, 200));
  result.fatal = e.message;
} finally {
  await browser.close();
}

console.log("\n==== 汇总 ====");
console.log(`登录: ${result.login ? "✅" : "❌"}`);
const ok = Object.values(result.pages).filter((v) => v === "OK").length;
const err = Object.values(result.pages).filter((v) => v === "ERROR").length;
const skip = Object.values(result.pages).filter((v) => v === "SKIP").length;
console.log(`页面: ${ok} OK / ${err} ERROR / ${skip} SKIP (共 ${PAGES.length})`);
if (result.errors.length) {
  console.log("\n错误明细:");
  for (const e of result.errors) console.log(`  - ${e.page}: ${e.err.slice(0, 200)}`);
}
process.exit(result.login && err === 0 ? 0 : 1);
