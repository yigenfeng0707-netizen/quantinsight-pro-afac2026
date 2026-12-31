// OPC T12b 截图包自动化：node opc_shots.mjs（目标：魔搭创空间在线 Demo）
import { chromium } from "playwright";
import fs from "fs";

const BASE = "https://gsym236998-quantinsight-pro.ms.show";
const OUT = "../../output/screenshots";
fs.mkdirSync(OUT, { recursive: true });

const shot = async (page, name) => {
  await page.screenshot({ path: `${OUT}/${name}` });
  console.log("SHOT:", name);
};

let browser = null;
let ctx = null;
const LAUNCH_ARGS = [
  "--disable-blink-features=AutomationControlled",
  "--disable-features=AutomationControlled",
  "--no-sandbox",
  "--disable-dev-shm-usage",
];
try {
  browser = await chromium.launch({
    headless: false,
    args: LAUNCH_ARGS,
  });
  console.log("BROWSER: bundled chromium (HEADED + anti-detection)");
} catch (e) {
  console.log("bundled chromium failed, trying system chrome...");
  try {
    browser = await chromium.launch({
      headless: false,
      channel: "chrome",
      args: LAUNCH_ARGS,
    });
    console.log("BROWSER: system chrome (HEADED + anti-detection)");
  } catch (e2) {
    console.log("system chrome also failed:", e2.message.slice(0, 100));
  }
}
const pathMod = await import("path");
const PROFILE = pathMod.resolve(".pw-profile");
fs.mkdirSync(PROFILE, { recursive: true });
if (browser) {
  ctx = await browser.newContext({
    viewport: { width: 1920, height: 1080 },
    deviceScaleFactor: 1,
    userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    locale: "zh-CN",
    timezoneId: "Asia/Shanghai",
  });
  // Remove webdriver flag
  await ctx.addInitScript(() => {
    Object.defineProperty(navigator, "webdriver", { get: () => undefined });
  });
} else {
  ctx = await chromium.launchPersistentContext(PROFILE, {
    headless: false,
    channel: "chrome",
    viewport: { width: 1920, height: 1080 },
    deviceScaleFactor: 1,
  });
  console.log("BROWSER: system chrome (persistent profile)");
}
const page = await ctx.newPage();
page.setDefaultTimeout(90000);

await page.goto(BASE, { waitUntil: "load" });

// 轮询等待登录表单出现（最长 8 分钟，应对 PaaS 冷启动）
console.log("Polling for login form (max 8 min)...");
let loginFormReady = false;
for (let i = 0; i < 48; i++) {
  const cnt = await page.locator('input[placeholder="请输入用户名"]').count();
  if (cnt > 0) { loginFormReady = true; break; }
  await page.waitForTimeout(10000); // 每 10 秒检查一次
}
console.log("LOGIN FORM:", loginFormReady ? "ready" : "TIMEOUT after 8min");
if (!loginFormReady) {
  await shot(page, "99_timeout_debug.png");
  throw new Error("Login form never appeared");
}

const tryLogin = async (user, pass) => {
  await page.locator('input[placeholder="请输入用户名"]').fill(user);
  await page.locator('input[placeholder="请输入密码"]').fill(pass);
  await page.getByRole("button", { name: /登录/ }).last().click();
  await page.waitForTimeout(12000);
  const stillLogin = await page.locator('input[placeholder="请输入用户名"]').count() > 0;
  return !stillLogin;
};

// 依次尝试已知凭据，最后走注册
let loggedIn = false;
const creds = [["roadshow", "Roadshow2026!"], ["admin", "QIyrd2026demo"], ["smoketest", "QIyrd2026demo"]];
for (const [u, p] of creds) {
  try {
    loggedIn = await tryLogin(u, p);
  } catch (e) {
    console.log(`TRY ${u} error:`, e.message);
  }
  console.log(`TRY ${u}:`, loggedIn ? "ok" : "fail");
  if (loggedIn) break;
}
if (!loggedIn) {
  console.log("REGISTER new account...");
  try {
    await page.locator('button:has-text("注册"), [role="tab"]:has-text("注册")').first().click();
    await page.waitForTimeout(4000);
    await page.locator('input[placeholder*="用户名"]').first().fill("opc_viewer");
    const pwdInputs = await page.locator('input[type="password"]').all();
    await page.locator('input[type="password"]').first().fill("Opc2026demo!");
    if (pwdInputs.length > 1) {
      await page.locator('input[type="password"]').nth(1).fill("Opc2026demo!");
    }
    await page.getByRole("button", { name: /注册/ }).last().click();
    await page.waitForTimeout(10000);
    loggedIn = await tryLogin("opc_viewer", "Opc2026demo!");
    console.log("REGISTER+LOGIN:", loggedIn ? "ok" : "fail");
  } catch (e) {
    console.log("REGISTER note:", e.message);
  }
}
await shot(page, "00_login_state.png");
console.log("LOGIN:", loggedIn ? "ok" : "FAIL");

// 侧边栏标签全量 dump（供后续核对）
const labels = await page.locator("label").allInnerTexts();
console.log("LABELS:", JSON.stringify(labels));

await shot(page, "01_总览.png");

const nav = async (kw) => {
  try {
    await page.locator(`label:has-text("${kw}")`).first().click({ timeout: 20000 });
    await page.waitForTimeout(14000);
    return true;
  } catch (e) {
    console.log("NAV FAIL:", kw);
    return false;
  }
};

// ① AI 投研问答
if (await nav("AI 投研问答")) {
  try {
    await page.locator("textarea").first().fill("贵州茅台最近一年的营业收入和归母净利润是多少？请注明数据来源与统计口径。");
    await page.getByRole("button", { name: /分析|提问|发送/ }).first().click({ timeout: 20000 });
    console.log("Q submitted, waiting answer...");
    for (let i = 0; i < 20; i++) {
      await page.waitForTimeout(5000);
      const t = await page.locator("body").innerText();
      if ((t.includes("来源") || t.includes("亿元") || t.includes("净利润")) && t.length > 1500) break;
    }
    await page.waitForTimeout(4000);
  } catch (e) {
    console.log("CHAT note:", e.message);
  }
  await shot(page, "02_AI投研问答.png");
}

// ② 引用核验展开态（尝试展开第一处"引用/来源"区块）
try {
  const exp = page.locator('text=/引用|来源|数据出处/').first();
  if (await exp.count() > 0) {
    await exp.click({ timeout: 8000 }).catch(() => {});
    await page.waitForTimeout(5000);
  }
} catch (e) { /* 展开失败不阻塞 */ }
await shot(page, "03_引用核验.png");

// ③ 量化策略回测
if (await nav("量化策略回测")) {
  await shot(page, "04_策略回测.png");
}

// ④ SHAP 归因
if (await nav("SHAP")) {
  await shot(page, "05_SHAP归因.png");
}

// ⑤ 其余页面按关键词尝试
for (const kw of ["评测", "看板", "质量", "监控", "报告"]) {
  if (await nav(kw)) {
    const idx = { "评测": "06_评测结果", "看板": "07_数据看板", "质量": "08_质量管控", "监控": "09_监控", "报告": "10_报告" }[kw];
    await shot(page, `${idx}.png`);
  }
}

// ⑥ 回到模块选择页截免责声明/页脚
await shot(page, "11_末页.png");

await ctx.close();
console.log("ALL DONE");
