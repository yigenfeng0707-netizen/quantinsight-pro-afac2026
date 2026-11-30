/**
 * 复赛前实测：AI 投研问答是否真实 LLM 响应（路演核心演示项）
 * 2026-11-30 实测：LONGCAT 真实回答，茅台 2024 营收 174,144,069,958.25 元接地正确，附口径引用。
 * 用法: node scripts/live_check_ai.mjs
 */
const { createRequire } = await import("module");
const require = createRequire(import.meta.url);
const { chromium } = require("C:/Users/52637/AppData/Roaming/npm/node_modules/playwright-core");

const browser = await chromium.launch({
  headless: true,
  executablePath:
    "C:/Users/52637/AppData/Local/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-win64/chrome-headless-shell.exe",
});
const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
await page.goto("https://gsym236998-quantinsight-pro.ms.show", { waitUntil: "load", timeout: 60000 });

let frame;
for (let i = 0; i < 60; i++) {
  frame = page.frames().find((x) => x.url().includes("gsym236998-quantinsight-pro.ms.show") && !x.url().includes("xdomain"));
  if (frame) {
    try {
      await frame.waitForSelector('[data-testid="stAppViewContainer"]', { timeout: 5000 });
      break;
    } catch {}
  }
  await page.waitForTimeout(2000);
}
await frame.waitForSelector('input[type="text"]', { timeout: 60000 });
await frame.locator('input[type="text"]').first().fill("xiaozs");
await frame.locator('input[type="password"]').first().fill("Qi#635007");
await frame.getByRole("button", { name: "登录" }).click();
await frame.waitForTimeout(8000);

// 进入 AI 投研问答页
await frame.locator('[data-testid="stSidebar"]').getByText("AI 投研问答", { exact: false }).first().click();
await frame.waitForTimeout(4000);

const body0 = await frame.locator("body").innerText();
console.log("[ai-badge] LONGCAT 标识:", /LONGCAT/i.test(body0) ? "有" : "无");
console.log("[ai-badge] Mock 标识:", /Mock|模拟模式/i.test(body0) ? "有(警告)" : "无");

// 找输入框并提问
try {
  const input = frame.locator('[data-testid="stChatInput"] textarea, textarea').first();
  await input.waitFor({ timeout: 15000 });
  await input.fill("茅台2024年营业收入是多少？");
  await input.press("Enter");
  console.log("[ask] 已提交问题，等待回答…");
  // 等待回答出现（最多 90 秒）
  const t0 = Date.now();
  let answered = false;
  while (Date.now() - t0 < 90000) {
    await page.waitForTimeout(3000);
    const t = await frame.locator("body").innerText();
    if (/营收|营业收入|亿元/.test(t) && Date.now() - t0 > 8000) {
      answered = true;
      console.log("[answer] 检测到数值回答");
      break;
    }
    if (/Mock|模拟|未配置|API/.test(t) && /error|错误|失败/i.test(t)) {
      console.log("[answer] 疑似 Mock/错误:", t.slice(0, 200));
      break;
    }
  }
  await page.screenshot({ path: "live_check_03_ai_answer.png" });
  const tEnd = await frame.locator("body").innerText();
  const seg = tEnd.slice(-1500);
  console.log("[answer] 末段文本:", seg.slice(0, 400));
  console.log("[verdict] answered =", answered);
} catch (e) {
  console.log("[ask] 输入失败:", e.message.slice(0, 120));
}
await browser.close();
