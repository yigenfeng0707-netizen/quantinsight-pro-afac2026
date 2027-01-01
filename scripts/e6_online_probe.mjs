/**
 * QI-DL-012 / QI-DL-022 E6 线上实测：快照开启（QI_PERSIST=snapshot）下注册 → 跨重建/重启登录。
 *
 * 用法：
 *   node scripts/e6_online_probe.mjs register <username> <password> [out.json]
 *   node scripts/e6_online_probe.mjs login    <username> <password> [out.json]
 *
 * 只走公网真实 UI（https://gsym236998-quantinsight-pro.ms.show，魔搭包裹页 iframe 内的 Streamlit）。
 * 每次运行使用独立无痕浏览器上下文，不共享 session / localStorage；结果写 JSON 供 E6 证据链归档。
 */
import fs from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { chromium } = require("C:/Users/52637/AppData/Roaming/npm/node_modules/playwright-core");

const BASE = process.env.QI_BASE_URL || "https://gsym236998-quantinsight-pro.ms.show";
const CHROME = process.env.QI_CHROME_PATH ||
  "C:/Users/52637/AppData/Local/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-win64/chrome-headless-shell.exe";

const [mode, username, password, outPath] = process.argv.slice(2);
if (!["register", "login"].includes(mode || "") || !username || !password) {
  console.error("Usage: node scripts/e6_online_probe.mjs <register|login> <username> <password> [out.json]");
  process.exit(2);
}

const report = {
  mode,
  username,
  base: BASE,
  started_at_utc: new Date().toISOString(),
  ok: false,
};

const browser = await chromium.launch({ headless: true, executablePath: CHROME });

async function appFrame(page) {
  for (let i = 0; i < 60; i++) {
    const f = page.frames().find(
      (x) => x.url().includes("gsym236998-quantinsight-pro.ms.show") && !x.url().includes("xdomain"),
    );
    if (f) {
      try {
        await f.waitForSelector('[data-testid="stAppViewContainer"]', { timeout: 5000 });
        await f.waitForSelector('input[placeholder="请输入用户名"]', { timeout: 10000 });
        return f;
      } catch {}
    }
    await page.waitForTimeout(2000);
  }
  throw new Error("未找到已渲染登录框的 Streamlit frame");
}

async function doLogin(page) {
  const f = await appFrame(page);
  await f.getByRole("tab", { name: /登录/ }).click();
  await f.locator('input[placeholder="请输入用户名"]').fill(username);
  await f.locator('input[placeholder="请输入密码"]').fill(password);
  const loginForm = f.locator('[data-testid="stForm"]').filter({
    has: f.locator('input[placeholder="请输入密码"]'),
  });
  await loginForm.getByRole("button", { name: "登录" }).click();
  // 登录后整页 rerun 渲染主应用（含侧边栏导航与退出登录）
  for (let i = 0; i < 40; i++) {
    await page.waitForTimeout(2000);
    const body = await f.locator("body").innerText().catch(() => "");
    if (body.includes("退出登录") || body.includes("智能选股")) {
      report.login_error_text = null;
      return true;
    }
    const m = body.match(/❌\s*[^\n]{0,120}/);
    if (m) report.login_error_text = m[0];
  }
  return false;
}

try {
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  const page = await context.newPage();
  page.setDefaultTimeout(60000);
  await page.goto(BASE, { waitUntil: "load", timeout: 60000 });
  const frame = await appFrame(page);

  if (mode === "register") {
    await frame.getByRole("tab", { name: /注册/ }).click();
    const regForm = frame.locator('[data-testid="stForm"]').filter({
      has: frame.locator('input[placeholder="4-20 位字母数字"]'),
    });
    await regForm.locator('input[placeholder="4-20 位字母数字"]').fill(username);
    await regForm.locator('input[placeholder="至少 6 位"]').fill(password);
    const confirmInput = regForm.locator('input[placeholder="再次输入密码"]');
    await confirmInput.fill(password);
    await confirmInput.press("Tab"); // blur 触发 widget 值同步，避免提交点击被 rerun 前的同步吞掉
    await page.waitForTimeout(1500);
    await regForm.getByRole("button", { name: "注册" }).click();
    report.registered_at_utc = new Date().toISOString();

    let regMsg = "";
    for (let round = 0; round < 2 && !regMsg; round++) {
      for (let i = 0; i < 10; i++) {
        await page.waitForTimeout(1500);
        const body = await frame.locator("body").innerText();
        const m = body.match(/(✅\s*注册成功[^\n]*|❌\s*[^\n]{0,120})/);
        if (m) { regMsg = m[1].replace(/\s+/g, " ").trim(); break; }
      }
      if (!regMsg && round === 0) {
        // 兜底：表单内回车提交
        await regForm.locator('input[placeholder="4-20 位字母数字"]').press("Enter");
        report.register_retried_enter = true;
        report.retried_at_utc = new Date().toISOString();
      }
    }
    report.register_message = regMsg;
    if (regMsg.startsWith("✅") || /已存在|已被使用|用户名.*存在/.test(regMsg)) {
      report.already_registered = !regMsg.startsWith("✅");
      report.ok = await doLogin(page);
      report.verified_login_immediately_after_register = report.ok;
    }
  } else {
    report.logged_in_at_utc = new Date().toISOString();
    report.ok = await doLogin(page);
  }
  await page.screenshot({ path: outPath ? outPath.replace(/\.json$/, ".png") : `e6_${mode}_${username}.png` });
} catch (e) {
  report.error = String(e && e.message ? e.message : e).slice(0, 400);
} finally {
  await browser.close();
  report.finished_at_utc = new Date().toISOString();
}

const json = JSON.stringify(report, null, 2);
console.log(json);
if (outPath) fs.writeFileSync(outPath, json + "\n", "utf-8");
process.exit(report.ok ? 0 : 1);
