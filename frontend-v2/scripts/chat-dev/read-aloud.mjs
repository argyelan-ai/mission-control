#!/usr/bin/env node
/**
 * Reading an answer aloud, in a real browser against the development server,
 * with a picture of every state.
 *
 *   node scripts/chat-dev/server.mjs --port 8199 --token t &
 *   NEXT_PUBLIC_API_URL=http://127.0.0.1:8199 npx next dev -p 3217 &     (webpack, not Turbopack)
 *   node scripts/chat-dev/read-aloud.mjs --dev http://127.0.0.1:8199 --app http://localhost:3217 --token t \
 *        --out <folder> [--lang de] [--frame desktop] [--proxy http://127.0.0.1:8597/v1]
 *
 * `--proxy` is a real local speech service (scripts/tts-server): the text of the
 * answer then goes there and the sound is a real voice. Without it the server
 * makes a quiet tone. What it cannot prove: a real phone (iOS rules for sound).
 */
import { chromium } from "playwright";
import { mkdirSync } from "node:fs";
import { join } from "node:path";

const arg = (name, fallback) => (process.argv.includes(name) ? process.argv[process.argv.indexOf(name) + 1] : fallback);
const APP = arg("--app", "http://localhost:3217");
const DEV = arg("--dev", "http://127.0.0.1:8199");
const OUT = arg("--out", null);
const LANG = arg("--lang", "en");
const PHONE = arg("--frame", "phone") === "phone";
const PROXY = arg("--proxy", null);
const TOKEN = arg("--token", null);
const M = (await import("node:fs")).readFileSync(new URL(`../../messages/${LANG}.json`, import.meta.url), "utf8");
const A = JSON.parse(M).conversation.actions;
if (OUT) mkdirSync(OUT, { recursive: true });

const dev = async (what, body = {}) => {
  const got = await fetch(`${DEV}/__dev/${what}`, { method: "POST", body: JSON.stringify(body) });
  if (!got.ok) throw new Error(`/__dev/${what}: ${(await got.text()).slice(0, 300)}`);
  return got.json();
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (fn, what, ms = 10_000) => {
  const end = Date.now() + ms;
  while (Date.now() < end) if (await fn()) return;
  else await sleep(80);
  throw new Error(`timed out: ${what}`);
};
const said = [];
const ok = (cond, what) => {
  said.push(`${cond ? "ok  " : "FAIL"} ${what}`);
  if (!cond) process.exitCode = 1;
};

if ((await dev("token").catch(() => null))?.token !== TOKEN || !TOKEN) {
  console.error(`${DEV} is not my server; nothing was touched`);
  process.exit(2);
}

const browser = await chromium.launch({ channel: "chrome", headless: true, args: ["--disable-features=MacAppCodeSignClone"] });
try {
  const ctx = await browser.newContext({ viewport: PHONE ? { width: 390, height: 844 } : { width: 1280, height: 800 }, deviceScaleFactor: 2, colorScheme: "dark", hasTouch: PHONE, isMobile: PHONE });
  await ctx.addCookies([{ name: "NEXT_LOCALE", value: LANG, url: APP }]);
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  // Every sound element the page makes, so the check can look at it.
  await page.addInitScript(() => {
    document.addEventListener("DOMContentLoaded", () => document.head.append(Object.assign(document.createElement("style"), { textContent: "nextjs-portal{display:none!important}" })));
    window.__sounds = [];
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () {
      if (!window.__sounds.includes(this)) window.__sounds.push(this);
      return play.call(this);
    };
  });
  const shot = async (name) => OUT && (await page.screenshot({ path: join(OUT, `${name}-${PHONE ? "390" : "1280"}-${LANG}.png`) }));
  const calls = async () => (await dev("speech", {})).calls.filter((c) => c.what === "speech");
  const sound = () => page.evaluate(() => { const s = window.__sounds.at(-1); return s ? { paused: s.paused, t: s.currentTime, d: s.duration, src: s.src.slice(0, 5) } : null; });
  const row = () => page.locator("section[data-turn]").last().getByTestId("message-actions");
  const speaker = (name) => row().getByRole("button", { name, exact: true });

  await dev("reset");
  await dev("speech", { ttsProxy: PROXY, ttsDelay: 1_500 });
  await page.goto(`${APP}/conversation?chat=weather-done`);
  await page.locator("section[data-turn]").last().waitFor();
  await sleep(600);
  ok((await calls()).length === 0, "nothing was asked while nobody tapped");
  // The row of the newest answer is always shown.
  await speaker(A.read).waitFor();
  await shot("1-idle");

  await speaker(A.read).click();
  await speaker(A.readStop).waitFor();
  ok((await sound())?.src === "data:", "the sound element was started inside the tap (silent clip)");
  await shot("2-loading");
  await until(async () => (await row().getByRole("progressbar").count()) > 0, "playing shows progress");
  await sleep(1_800);
  const s = await sound();
  ok(s && !s.paused && s.t > 0 && s.src === "blob:", `the sound plays (t=${s?.t?.toFixed(2)}s of ${s?.d?.toFixed(1)}s)`);
  ok((await calls()).length === 1, "exactly one request for one tap");
  ok(/\d:\d\d \/ \d:\d\d/.test(await row().innerText()), "the clock shows how far it is");
  await shot("3-playing");

  await speaker(A.readStop).click();
  await speaker(A.read).waitFor();
  ok((await sound()).paused, "a tap on stop stops the sound at once");
  await shot("4-stopped");

  await dev("speech", { tts: "service_off", ttsProxy: null, ttsDelay: 0 });
  await speaker(A.read).click();
  await speaker(A.readOff).waitFor();
  ok(true, "service off: the muted speaker and its words");
  await shot("5-off");

  await dev("speech", { tts: "speech_failed" });
  await speaker(A.readOff).click();
  await row().getByText(A.readFailed).waitFor();
  await shot("6-failed");
  await until(async () => (await row().getByText(A.readFailed).count()) === 0, "the failure fades", 8_000);
  ok(true, "the failure fades after a few seconds");

  await dev("speech", { tts: null, ttsProxy: PROXY, ttsDelay: 0 });
  await speaker(A.read).click();
  await until(async () => (await row().getByRole("progressbar").count()) > 0, "plays again");
  const before = (await sound()).paused;
  // Starting dictation stops the voice: the microphone must not hear the machine.
  await page.getByRole("button", { name: JSON.parse(M).conversation.dictation.mic, exact: true }).click();
  await until(async () => (await sound()).paused, "dictation stops the sound", 5_000);
  ok(before === false, "dictation stops what was playing");
  await shot("7-dictation-stops");
  ok(errors.length === 0, `no page errors ${errors.join(" | ").slice(0, 300)}`);
} finally {
  await browser.close().catch(() => {});
  console.log(said.join("\n"));
}
