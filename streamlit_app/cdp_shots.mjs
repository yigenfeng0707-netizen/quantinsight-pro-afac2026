// CDP screenshot: connect to user's Edge with login state
// Prerequisite: Edge started with --remote-debugging-port=9222 and logged in
import { chromium } from "playwright";
import fs from "fs";

const CDP_URL = "http://127.0.0.1:9222";
const BASE = "https://gsym236998-quantinsight-pro.ms.show";
const OUT = "../../output/screenshots";
fs.mkdirSync(OUT, { recursive: true });

const shot = async (page, name) => {
  await page.screenshot({ path: `${OUT}/${name}` });
  console.log("SHOT:", name);
};

// Connect to running Edge via CDP
const browser = await chromium.connectOverCDP(CDP_URL);
console.log("CDP CONNECTED");

// Get or create a page
let ctx = browser.contexts()[0];
let pages = ctx.pages();
let page;

// Check if target page already open
for (const p of pages) {
  if (p.url().includes("ms.show")) {
    page = p;
    console.log("Found existing tab:", p.url());
    break;
  }
}

if (!page) {
  page = await ctx.newPage();
  await page.goto(BASE, { waitUntil: "load" });
  await page.waitForTimeout(15000);
  console.log("Opened new tab:", page.url());
} else {
  await page.reload({ waitUntil: "load" });
  await page.waitForTimeout(10000);
}

await page.setViewportSize({ width: 1920, height: 1080 });
await page.waitForTimeout(3000);

const bodyText = await page.locator("body").innerText();
console.log("PAGE STATE:", bodyText.includes("选择功能模块") ? "logged_in" : 
  bodyText.includes("请输入用户名") ? "login_page" : "unknown");
console.log("BODY[:300]:", bodyText.slice(0, 300));

// Screenshot current state
await shot(page, "01_总览.png");

// Dump all clickable elements for navigation
const navItems = await page.locator("label, button, [role='button'], a, [class*='nav'], [class*='menu']").allInnerTexts();
console.log("NAV ITEMS:", JSON.stringify(navItems.slice(0, 30)));

// Try navigating via sidebar
const nav = async (kw) => {
  try {
    const el = page.locator(`label:has-text("${kw}"), button:has-text("${kw}"), [class*='nav'] :text("${kw}")`).first();
    if (await el.count() === 0) {
      console.log("NAV FAIL:", kw);
      return false;
    }
    await el.click({ timeout: 15000 });
    await page.waitForTimeout(12000);
    return true;
  } catch (e) {
    console.log("NAV FAIL:", kw, e.message.slice(0, 80));
    return false;
  }
};

// Core pages
if (await nav("AI 投研问答")) {
  await shot(page, "02_AI投研问答.png");
  // Try asking a question
  try {
    await page.locator("textarea").first().fill("贵州茅台最近一年的营业收入是多少？请注明数据来源。");
    await page.getByRole("button", { name: /分析|提问|发送/ }).first().click({ timeout: 15000 });
    console.log("Question submitted, waiting...");
    for (let i = 0; i < 18; i++) {
      await page.waitForTimeout(5000);
      const t = await page.locator("body").innerText();
      if ((t.includes("来源") || t.includes("亿元")) && t.length > 1500) break;
    }
    await page.waitForTimeout(3000);
  } catch (e) { console.log("CHAT note:", e.message.slice(0, 80)); }
  await shot(page, "03_引用核验.png");
}

if (await nav("量化策略回测")) {
  await shot(page, "04_策略回测.png");
}

if (await nav("SHAP")) {
  await shot(page, "05_SHAP归因.png");
}

// Other pages
for (const [kw, name] of [
  ["评测", "06_评测结果"],
  ["看板", "07_数据看板"],
  ["质量", "08_质量管控"],
  ["报告", "09_报告"],
]) {
  if (await nav(kw)) {
    await shot(page, `${name}.png`);
  }
}

// Final page (disclaimer/footer)
await shot(page, "10_末页.png");

// Disconnect (don't close the user's browser)
await browser.close();
console.log("ALL DONE (CDP disconnected)");
