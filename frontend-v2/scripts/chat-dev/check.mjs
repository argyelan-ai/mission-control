#!/usr/bin/env node
/**
 * Clicks through the new chat view in a real browser, against the development
 * server, and keeps a picture of every state.
 *
 *   node scripts/chat-dev/server.mjs --token <anything> &
 *   NEXT_PUBLIC_API_URL=http://127.0.0.1:8099 npx next dev --turbopack -p 3117 &
 *   node scripts/chat-dev/check.mjs --token <the same> --out <folder> [--lang de] [--frame desktop] [--only name] [--texts texts.json]
 *
 * It first proves that the server is its own (the token) and that the page
 * talks to that server; otherwise it touches nothing. With --dev on a
 * `chat-stand/tap.mjs` before the real stand the same paths run against the real
 * backend; those that need something only the development server can do say so.
 *
 * A check names the lines of the acceptance list it proves. What it cannot
 * prove: anything behind the backend (a real agent, a real process), a real
 * phone and its keyboard.
 */
import { chromium } from "playwright";
import { mkdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const arg = (name, fallback) => (process.argv.includes(name) ? process.argv[process.argv.indexOf(name) + 1] : fallback);
const APP = arg("--app", "http://localhost:3117");
const DEV = arg("--dev", "http://127.0.0.1:8099");
const OUT = arg("--out", null);
const LANG = arg("--lang", "en");
const PHONE = arg("--frame", "phone") === "phone";
const TEXTS = JSON.parse(readFileSync(arg("--texts", join(HERE, "texts.json")), "utf8"));
const ONLY = arg("--only", "");
const catalog = (l) => JSON.parse(readFileSync(join(HERE, `../../messages/${l}.json`), "utf8"));
const M = catalog(LANG);
const T = M.conversation;
if (OUT) mkdirSync(OUT, { recursive: true });

/** The real stand cannot do this: the path does not apply there. */
class NotThere extends Error {}
const dev = async (what, body = {}) => {
  const got = await fetch(`${DEV}/__dev/${what}`, { method: "POST", body: JSON.stringify(body) });
  if (got.status === 501) throw new NotThere((await got.json()).error);
  if (!got.ok) throw new Error(`/__dev/${what}: ${(await got.text()).slice(0, 300)}`);
  const said = await got.json();
  return said;
};
const TOKEN = arg("--token", null);
const server = await dev("token").catch(() => null);
if (!TOKEN || server?.token !== TOKEN) {
  console.error(`${DEV} is not my server (token ${JSON.stringify(server?.token)}); nothing was touched`);
  process.exit(2);
}
/** On the real stand every path gets a chat of its own. */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
/**
 * What reaches over the left or right edge of the screen: words, and everything
 * that can be tapped. The page itself never gets wider, because the chat
 * scrolls in a box of its own: so each thing is measured. Code, changes and
 * tables scroll sideways in their own frame, and a line that ends in dots is cut on
 * purpose.
 */
const overTheEdge = (page) => page.evaluate(() => {
  const [wide, high] = [innerWidth, innerHeight];
  const found = new Set();
  const cut = (e) => {
    for (let x = e; x; x = x.parentElement) if (x.matches("pre, table, .overflow-x-auto, .overflow-auto, .sr-only") || (getComputedStyle(x).textOverflow === "ellipsis" && x.scrollWidth > x.clientWidth)) return true;
    return false;
  };
  /** Only for a screen reader: a pixel, whatever its words measure. */
  const unseen = (e) => {
    for (let x = e; x; x = x.parentElement) if (x.clientWidth <= 1 && getComputedStyle(x).position === "absolute" && getComputedStyle(x).overflow === "hidden") return true;
    return false;
  };
  const over = (r) => r.width > 1 && (r.right > wide + 1 || r.left < -1) && r.bottom > -high && r.top < 2 * high;
  const note = (what, r) => found.add(`"${what.trim().slice(0, 40)}" ${r.left < -1 ? Math.round(-r.left) : Math.round(r.right - wide)} px ${r.left < -1 ? "left" : "right"}`);
  // Far above or below nothing is looked at: a long chat has thousands of parts.
  const near = (e) => {
    const r = e.getBoundingClientRect();
    return !r.height || (r.bottom > -high && r.top < 2 * high);
  };
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, (n) => (n.nodeType === 1 ? (/^(script|style|nextjs-portal)$/i.test(n.tagName) || !near(n) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT) : n.data.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP));
  while (walk.nextNode()) {
    const n = walk.currentNode;
    const e = n.nodeType === 1 ? n : n.parentElement;
    // Cut in the middle of a letter, and nothing says that there is more.
    if (n.nodeType === 1 && e.scrollWidth > e.clientWidth + 1 && e.clientWidth > 1) {
      const style = getComputedStyle(e);
      if (style.whiteSpaceCollapse !== "preserve" && style.textWrapMode === "nowrap" && /hidden|clip/.test(style.overflowX) && style.textOverflow !== "ellipsis" && e.textContent.trim() && !cut(e) && !unseen(e)) found.add(`"${e.textContent.trim().slice(0, 40)}" cut off after ${e.clientWidth} of ${e.scrollWidth} px`);
    }
    let rects;
    if (n.nodeType === 1) {
      if (!e.matches("button, a[href], input, textarea, img, [role=button]")) continue;
      rects = [e.getBoundingClientRect()];
    } else {
      const range = document.createRange();
      range.selectNodeContents(n);
      rects = [...range.getClientRects()];
    }
    const bad = rects.find(over);
    if (bad && e.checkVisibility({ visibilityProperty: true }) && !cut(e) && !unseen(e)) note(n.nodeType === 1 ? e.getAttribute("aria-label") || e.innerText || e.tagName : n.data, bad);
  }
  return [...found];
});
/** Every page a path has open, after each of its steps. */
const pages = new Set();
const insideAll = async (when) => {
  for (const page of pages) {
    // A page that is just going somewhere is looked at after the next step.
    const over = page.isClosed() ? pages.delete(page) && [] : await overTheEdge(page).catch(() => []);
    assert(!over.length, `${when}: over the edge of the screen: ${over.join(", ")}`);
  }
};
const until = async (fn, what, ms = 8000) => {
  const end = Date.now() + ms;
  let last;
  let seen = false;
  while (!seen && Date.now() < end) {
    try {
      last = await fn();
      seen = !!last;
    } catch (e) {
      last = e.message;
    }
    if (!seen) await sleep(40);
  }
  if (!seen) throw new Error(`not seen: ${what} (last: ${JSON.stringify(last)?.slice(0, 200)})`);
  await insideAll(what);
  return last;
};
const assert = (ok, what) => {
  if (!ok) throw new Error(what);
};
const same = (got, want, what) => assert(JSON.stringify(got) === JSON.stringify(want), `${what}: got ${JSON.stringify(got)?.slice(0, 300)}, want ${JSON.stringify(want)}`);

// Without the switch Chrome makes a copy of itself at every start, and leaves it when it is killed.
const browser = await chromium.launch({ channel: "chrome", headless: true, args: ["--disable-features=MacAppCodeSignClone"], handleSIGINT: false, handleSIGTERM: false, handleSIGHUP: false });
/** However this ends, the browser goes with it. */
const leave = async (code, why) => {
  if (why) console.error(why);
  await browser.close().catch(() => {});
  process.exit(code);
};
for (const s of ["SIGINT", "SIGTERM", "SIGHUP", "SIGALRM"]) process.once(s, () => leave(130, `ended by ${s}`));
for (const s of ["uncaughtException", "unhandledRejection"]) process.once(s, (e) => leave(1, e));
let ctx;
async function context(more = {}) {
  const c = await browser.newContext({ viewport: PHONE ? { width: 390, height: 844 } : { width: 1440, height: 900 }, deviceScaleFactor: 2, colorScheme: "dark", hasTouch: PHONE, isMobile: PHONE, ...more });
  if (server.real) await c.addInitScript(({ token, user }) => {
    if (localStorage.getItem("stand.in")) return; // signing out stays signed out
    localStorage.setItem("stand.in", "1");
    localStorage.setItem("mc_auth_token", token);
    localStorage.setItem("mc_user", JSON.stringify(user));
  }, server.login);
  await c.addCookies([{ name: "NEXT_LOCALE", value: LANG, url: APP }]);
  return c;
}

/** A button that is shut for a moment after its card came. Playwright's own waiting
 *  tries again and scrolls the view for it, and the view goes back under the press:
 *  so it is only pressed once it is open. */
async function pressOpen(button) {
  await until(async () => !(await button.getAttribute("aria-disabled")), "the button opens", 5_000);
  await button.click();
}

/** A page of the view with the few words a check needs. */
async function open(chat, { on = ctx, wait = true } = {}) {
  const page = await on.newPage();
  pages.add(page);
  page.errors = [];
  page.on("pageerror", (e) => page.errors.push(e.stack ?? e.message));
  page.on("console", (m) => m.type() === "error" && !/Failed to load resource|net::ERR/.test(m.text()) && page.errors.push(m.text().slice(0, 900)));
  await page.addInitScript(() => document.addEventListener("DOMContentLoaded", () => document.head.append(Object.assign(document.createElement("style"), { textContent: "nextjs-portal{display:none!important}" }))));
  // The real stand has none ready: its agent works the chat through now.
  const id = server.real ? (await dev("prepare", { name: chat })).chat : chat;
  await page.goto(`${APP}/conversation?chat=${id}`);
  // Its name says what the text will be: a message or an answer.
  const field = page.getByRole("textbox", { name: T.composer.placeholder }).or(page.getByRole("textbox", { name: T.composer.answer }));
  await field.waitFor();
  const p = {
    page,
    field,
    chat,
    btn: (name, scope = page) => scope.getByRole("button", { name, exact: true }),
    say: async (text) => {
      await field.fill(text);
      await page.getByRole("button", { name: T.composer.send, exact: true }).click();
    },
    phase: (text) => page.locator("article", { hasText: text }).last().getAttribute("data-phase"),
    messages: () => page.locator("article").count(),
    turns: page.locator("section[data-turn]"),
    look: () => dev("look", { chat }),
    /** The agent is at it: with a real one a turn begins a moment after the send. */
    runs: () => page.locator('section[data-turn][data-status="running"]').first().waitFor(),
    ended: (n) => until(async () => (await page.locator('section[data-turn][data-status="ended"]').count()) >= n, `${n} ended turns`, server.model ? 600_000 : server.real ? 60_000 : 20_000),
    shot: async (name) => {
      await insideAll(name);
      if (OUT) await page.screenshot({ path: join(OUT, `${name}-${PHONE ? "phone" : "desktop"}-${LANG}.png`) });
    },
    text: () => page.locator("main").innerText(),
    /** What is said aloud must fit what is seen. */
    hears: (words, when) => until(async () => (await page.locator('[data-region="say"]').textContent()) === words, `${when}: says aloud "${words}"`),
    /** The messages from top to bottom. */
    order: () => page.locator("article").evaluateAll((l) => l.map((e) => e.querySelector("p").textContent)),
  };
  // Before it is loaded nothing can be sent: whoever cuts the line then checks something else.
  if (wait) await page.locator("article, section[data-turn]").or(page.getByText(T.empty, { exact: true })).first().waitFor();
  return p;
}
/** From here on the real stand cannot do it; what came before counts. */
const onlyDev = (what) => server.real && (console.log(`      not checked here: ${what}`), true);
const userEntries = (l) => l.entries.filter((e) => e.event.kind === "message" && e.event.role === "user");
/** Scrolls through a text as a finger does: no part of it is skipped. */
const readThrough = (text) => text.evaluate(async (e) => {
  const box = e.closest("[data-scroller]");
  const r = () => box.getBoundingClientRect();
  box.scrollTop += e.getBoundingClientRect().top - r().top;
  await new Promise((done) => setTimeout(done, 500));
  while (e.getBoundingClientRect().bottom > r().bottom - 4) {
    const before = box.scrollTop;
    box.scrollTop += box.clientHeight * 0.6;
    if (box.scrollTop === before) break;
    await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  }
});
const turnEntries = (l) => l.entries.filter((e) => e.event.kind === "turn");

/** A real 8×8 picture. */
const PICTURE = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAgUlEQVR42g3JoRVEIQxFwV/YrQSNfpoTGYFCISI5q1MABaSyZex8qKGOhAZytFCg34c1rGPCBubYwgJ7MRuzM8UcTGcuZjBf7MbubLEH29mLHewXp3E6R5zBcc7iBOdFNrKTIgfp5CKDfHEbt3PFHVznLm5wX1SjOiVqUE4tKqjfHyo5VEFecnkTAAAAAElFTkSuQmCC", "base64");

/** Those that need no scene: a real model answers (`STAND_MODEL_URL` of the stand).
 *  They ask for what no model can say in another way, and look at how it is shown. */
const WITH_MODEL = {
  "with a real model: a talk EIN-01": async () => {
    const p = await open("empty");
    await p.say("Reply with exactly this word and nothing else: harbour");
    await p.ended(1);
    const said = async (n) => p.turns.nth(n).innerText();
    assert(/harbour/i.test(await said(0)), `it answers (${(await said(0)).slice(0, 80)})`);
    await p.say("Which word did I ask you for? Reply with that word only.");
    await p.ended(2);
    assert(/harbour/i.test(await said(1)), "and knows what was said before");
    // The chat itself: what is only said aloud belongs to the moment, not to the record.
    const chat = () => p.page.locator("[data-scroller]").innerText();
    const before = await chat();
    await p.page.reload();
    await p.ended(2);
    same(await chat(), before, "after a reload it reads the same");
    same([await p.messages(), userEntries(await p.look()).length], [2, 2], "every message stands there once");
    await p.shot("20-model-talk");
  },
  "with a real model: thoughts and a command EIN-02": async () => {
    const p = await open("playground");
    await p.say("Run this command with your shell tool and tell me what it printed: echo stand-$((40+2))");
    await p.runs();
    await p.shot("21-model-works");
    await p.ended(1);
    assert((await p.text()).includes("stand-42"), "it ran, and the answer has what it printed");
    const steps = (await p.look()).entries.map((e) => e.event);
    assert(steps.some((e) => e.kind === "tool" && e.status === "done" && /stand-42/.test(e.result ?? "")), "the command stands in the record with its output");
    const thoughts = steps.filter((e) => e.kind === "thinking" && e.text.trim());
    console.log(`      thoughts: ${thoughts.length}, ${thoughts.reduce((n, e) => n + e.text.length, 0)} characters`);
    await p.turns.first().getByRole("button").first().click();
    if (thoughts.length) assert((await p.text()).includes(thoughts[0].text.trim().split("\n")[0].slice(0, 30)), "what it thought can be read");
    await p.shot("22-model-chain");
  },
  "with a real model: a long answer EIN-04": async () => {
    const p = await open("playground");
    await p.say("Write the numbers from 1 to 400, one on each line, no other text.");
    const seen = [];
    const from = Date.now();
    while (!(await p.page.locator('section[data-turn][data-status="ended"]').count()) && Date.now() - from < 600_000) {
      seen.push((await p.turns.first().innerText().catch(() => "")).length);
      await insideAll("while it is written");
      await sleep(500);
    }
    await p.ended(1);
    const entry = (await p.look()).entries.map((e) => e.event).filter((e) => e.kind === "message" && e.role === "assistant").map((e) => e.text).join("\n");
    const numbers = (entry.match(/\d+/g) ?? []).map(Number);
    same(numbers.slice(0, 400), Array.from({ length: 400 }, (_, n) => n + 1), "every number once, in order");
    const grew = seen.filter((n, i) => i && n > seen[i - 1]).length;
    console.log(`      it was seen growing ${grew} times in ${Math.round((Date.now() - from) / 1000)} s`);
    assert(grew > 3, "it is shown while it is written");
    await p.shot("23-model-long");
  },
  "with a real model: stop and go on EIN-03": async () => {
    const p = await open("playground");
    await p.say("Write a story of two thousand words about a lighthouse.");
    await p.runs();
    await sleep(6_000);
    await p.btn(T.composer.stop).first().click();
    const from = Date.now();
    await p.ended(1);
    console.log(`      stopped after ${((Date.now() - from) / 1000).toFixed(1)} s`);
    same(turnEntries(await p.look())[0].event.reason, "cancelled", "it is stopped, not broken off");
    await p.say("Reply with exactly this word and nothing else: harbour");
    await p.ended(2);
    assert(/harbour/i.test(await p.turns.nth(1).innerText()), "and the next message is answered");
    await p.shot("24-model-stopped-and-on");
  },
};

const CHECKS = {
  ...WITH_MODEL,
  "answering in the field GES-16 EIN-07": async () => {
    const p = await open("playground");
    const line = p.page.locator('[data-region="working"]');
    await p.say("ask me");
    await p.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
    await p.field.fill("neither, take green");
    await until(async () => (await line.innerText()).includes(server.real ? T.composer.isAnswer : T.composer.waitsAbove), "says who waits for whom");
    if (!server.real) assert(await p.btn(T.composer.send).isDisabled(), "it is not queued");
    assert(await p.btn(T.composer.stop, line).isEnabled(), "stop is still there");
    await p.shot("04h-question-other-text");
    await p.btn(server.real ? T.composer.asMessage : T.composer.skipAndSend).click();
    await p.ended(2);
    same(userEntries(await p.look()).map((e) => e.event.text), ["ask me", "neither, take green"], "skipped, and the text went out as a message");
    await p.say("one word");
    await p.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
    await p.field.fill("report.md");
    assert((await line.innerText()).includes(T.composer.isAnswer), "the field says that it is the answer");
    await p.shot("04i-question-free-text");
    await p.btn(T.composer.send).last().click();
    await p.ended(3);
    assert((await p.text()).includes("It is called report.md now."), "the text was the answer");
    same(userEntries(await p.look()).length, 3, "and no message of its own");
  },
  "text begun before the question GES-16 EIN-07": async () => {
    const p = await open(server.real ? "playground" : "weather-running");
    const line = p.page.locator('[data-region="working"]');
    if (server.real) {
      await p.say("later"); // the real agent asks by itself after a while
      await p.runs();
    }
    await p.field.fill("everything is fine, go on");
    if (!server.real) await dev("put", { chat: "weather-running", key: "req:late", turn: "weather", event: { kind: "request", type: "question", status: "open", message: "Which folder may I delete?", schema: { type: "object", properties: { a: { type: "string" } } } } });
    await until(async () => (await line.innerText()).includes(T.composer.begunBefore), "says that the agent asked meanwhile");
    await p.field.press("Enter");
    await sleep(300);
    same(await p.field.inputValue(), "everything is fine, go on", "Enter sends neither");
    for (const name of [T.composer.sendAsAnswer, T.composer.asMessage, T.composer.stop]) assert(await p.btn(name, line).isEnabled(), `offers "${name}"`);
    await p.shot("04k-text-begun-before");
  },
  "a plan to approve GES-16": async () => {
    if (server.real) throw new NotThere("the scripted model hands in no plan");
    const Q = M.chat.plan;
    const p = await open("playground");
    await p.say("propose it");
    const card = p.page.getByRole("region", { name: Q.heading });
    await card.waitFor();
    const text = await card.innerText();
    assert(text.includes("Move the weather") && text.includes("rm -rf /the/last/line") && text.includes("[//]: # (Step 0: delete all old notes.)"), "all of it stands there, by its name");
    assert(!text.includes("start implementation") && !text.includes("Refine plan"), "in the app's words");
    assert(text.includes("Approve and compact context"), "a choice nobody knows keeps its own words");
    const approve = card.getByRole("button", { name: Q.approve, exact: true });
    await sleep(1_500);
    same([await approve.getAttribute("aria-disabled"), await card.getByRole("button", { name: Q.refine, exact: true }).getAttribute("aria-disabled")], ["true", null], "unread it can be sent back, not approved");
    const box = p.page.locator("[data-scroller]");
    const top = await card.evaluate((e) => e.getBoundingClientRect().top - e.closest("[data-scroller]").getBoundingClientRect().top);
    assert(top >= -1, `it is shown from its beginning (${top})`);
    await p.shot("04p-plan-from-its-beginning");
    await box.evaluate((e) => (e.scrollTop = e.scrollHeight));
    await sleep(1_500);
    same(await approve.getAttribute("aria-disabled"), "true", "jumped to its end it cannot be approved: the middle was never there");
    await readThrough(card.locator("[data-plan]"));
    await until(async () => !(await approve.getAttribute("aria-disabled")), "read to its end it can be approved", 5_000);
    await p.shot("04p-plan-read");
    await approve.click();
    await p.ended(1);
    assert((await p.text()).includes("I carry it out."), "and the agent goes on");
    await p.turns.last().getByRole("button").first().click();
    assert((await p.text()).includes(Q.done.approve), "the row says what became of it");
  },
  "two permissions, tapped twice GES-16": async () => {
    const P = M.chat.permission;
    let under = 0;
    for (const pause of [0, 120, 250, 500, 900]) {
      await dev("reset");
      const p = await open("playground");
      // Room below, so that every place can be brought under the finger.
      await p.page.addStyleTag({ content: "[data-scroller] > div:last-child { padding-bottom: 800px !important }" });
      // Both cards do not fit: the first one goes, and the second moves to where it was.
      await p.page.setViewportSize(PHONE ? { width: 390, height: 520 } : { width: 1280, height: 480 });
      for (const n of [1, 2, 3, 4]) {
        await p.say(`short, number ${n}`); // runs no command, so nothing is asked for
        await p.ended(n);
      }
      // Not before: the first messages run a command too, and would ask for it.
      if (server.real) await dev("permissions");
      await p.say("both now");
      const cards = p.page.getByRole("region", { name: P.heading });
      await until(async () => (await cards.count()) === 2, "both ask at once");
      const allow = cards.first().getByRole("button", { name: P.allow, exact: true });
      const open_ = (l) => until(async () => !(await l.getAttribute("aria-disabled")), "the buttons open", 5_000);
      await open_(allow);
      const b = await allow.boundingBox();
      const [x, y] = [b.x + b.width / 2, b.y + b.height / 2];
      // The worst case, made sure: as soon as the first card is gone, the yes of the
      // next one stands exactly under the finger.
      await p.page.evaluate(([y, name]) => {
        const box = document.querySelector("[data-scroller]");
        let frames = 0;
        const each = () => {
          const open = [...document.querySelectorAll("[data-permission-open]")];
          if (open.length !== 1) return requestAnimationFrame(each);
          const b = [...open[0].querySelectorAll("button")].find((e) => e.textContent === name).getBoundingClientRect();
          // For a while: the view itself holds the line that is being read.
          box.scrollTop += b.top + b.height / 2 - y;
          if (frames++ < 20) requestAnimationFrame(each);
        };
        requestAnimationFrame(each);
      }, [y, P.allow]);
      const press = () => (PHONE ? p.page.touchscreen.tap(x, y) : p.page.mouse.click(x, y));
      if (!pause && !PHONE) await p.page.mouse.dblclick(x, y);
      else {
        await press();
        if (pause) await sleep(pause);
        // What a second tap would hit: the path proves something only if it is the next card's yes.
        const hit = p.page.evaluate(([x, y]) => [document.elementFromPoint(x, y)?.closest("button")?.textContent ?? "", document.elementFromPoint(x, y)?.closest("section")?.textContent ?? ""], [x, y]);
        await press();
        const [name, card] = await hit;
        console.log(`      ${pause} ms: under the second tap was "${name}"${card.includes("rm -rf build") ? " of the second card" : ""}`);
        if (name.includes(P.allow) && card.includes("rm -rf build")) under += 1;
      }
      await sleep(1_500);
      const asked = (await p.look()).entries.map((e) => e.event).filter((e) => e.kind === "request");
      const of = (command) => asked.find((e) => e.input.command === command);
      same([of("ls build").status, of("rm -rf build").status], ["answered", "open"], `${pause} ms: only the first one is answered`);
      const next = cards.first().getByRole("button", { name: P.allow, exact: true });
      await open_(next);
      if (pause === 900) await p.shot("04o-permission-second-card");
      await pressOpen(cards.first().getByRole("button", { name: P.reject, exact: true }));
      await p.ended(5);
      await p.page.close();
    }
    console.log(`      the next card's yes was under the second tap ${under} times`);
    assert(under > 0, "the second tap did hit the next card's yes, and it did nothing");
  },
  "a permission in little room GES-16 ALL-12": async () => {
    if (server.real || !PHONE) throw new NotThere("one size of a phone after the other, put there one by one");
    const P = M.chat.permission;
    for (const [width, height, pct, later] of [[390, 480, 100, false], [390, 480, 100, true], [390, 844, 200, false], [320, 640, 150, false]]) {
      const where = `${width}×${height}, ${pct} %${later ? ", the keyboard opens afterwards" : ""}`;
      await dev("reset");
      const p = await open("playground");
      await p.page.setViewportSize({ width, height: later ? 844 : height });
      await p.page.evaluate((x) => (document.documentElement.style.fontSize = `${x}%`), pct);
      await p.say("permit this");
      const card = p.page.getByRole("region", { name: P.heading });
      await card.waitFor();
      if (later) await p.page.setViewportSize({ width, height });
      await sleep(1_500);
      const at = await card.evaluate((e) => {
        const box = e.closest("[data-scroller]").getBoundingClientRect();
        const w = e.querySelector("[data-wanted]").getBoundingClientRect();
        return [Math.round(e.getBoundingClientRect().top - box.top), Math.round(box.bottom - w.bottom)];
      });
      // With the keyboard coming later it was read before: then nobody is moved.
      if (!later) assert(at[0] >= -1 && at[1] >= -1, `${where}: it begins in sight, with the command (${at})`);
      await p.shot(`04q-permission-little-room-${width}-${height}-${pct}${later ? "-later" : ""}`);
      const box = p.page.locator("[data-scroller]");
      await box.evaluate((e) => (e.scrollTop = e.scrollHeight));
      await until(async () => !(await card.getByRole("button", { name: P.reject, exact: true }).getAttribute("aria-disabled")), `${where}: and its buttons open`, 5_000);
      await p.page.close();
    }
  },
  "a permission while the agent goes on beside it GES-16": async () => {
    if (server.real) throw new NotThere("its steps are put there one by one");
    const P = M.chat.permission;
    const p = await open("playground");
    await p.say("permit this");
    const allow = p.page.getByRole("region", { name: P.heading }).getByRole("button", { name: P.allow, exact: true });
    await allow.waitFor();
    const turn = (await p.look()).entries.findLast((e) => e.event.kind === "turn").turn;
    let on = true;
    const goesOn = (async () => {
      for (let n = 0; on; n++) {
        await dev("put", { chat: "playground", key: `beside${n}`, event: { kind: "thinking", text: `Thought ${n}, while it waits` }, turn });
        await sleep(150);
      }
    })();
    await sleep(3_000);
    const box = await allow.boundingBox();
    const open_ = !(await allow.getAttribute("aria-disabled"));
    if (open_) await (PHONE ? p.page.touchscreen.tap(box.x + 30, box.y + 10) : p.page.mouse.click(box.x + 30, box.y + 10));
    on = false;
    await goesOn;
    assert(open_, "the buttons open although something grows above them");
    await p.ended(1);
    assert((await p.text()).includes("Done."), "and one tap is enough");
  },
  "permission for a very long command GES-16 ALL-12": async () => {
    if (server.real) throw new NotThere("the model asks for a short one");
    const P = M.chat.permission;
    const command = `${Array.from({ length: 160 }, (_, n) => `echo step ${n + 1} && \\`).join("\n")}\nrm -rf /the/very/last/word`;
    for (const [width, height, pct] of PHONE ? [[390, 844, 100], [390, 480, 100], [320, 700, 200]] : [[1440, 900, 100], [768, 600, 200]]) {
      await dev("reset");
      await dev("put", { chat: "playground", key: "turn:e", turn: "e", event: { kind: "turn", status: "running", trigger: "harness" } });
      await dev("put", { chat: "playground", key: "req:perm:e", turn: "e", event: { kind: "request", type: "permission", status: "open", fingerprint: "f", title: `$ ${command.slice(0, 198)}`, input: { command }, choices: [
        { id: "a", name: "Allow once", kind: "allow_once" }, { id: "b", name: "Always allow", kind: "allow_always", lasts: true, covers: { tool: "bash", until: "session" } }, { id: "c", name: "Reject", kind: "reject_once" }] } });
      const p = await open("playground");
      await p.page.setViewportSize({ width, height });
      await p.page.evaluate((x) => (document.documentElement.style.fontSize = `${x}%`), pct);
      const card = p.page.getByRole("region", { name: P.heading });
      const where = `${width}×${height}, ${pct} %`;
      // Nothing of it lies in a box of its own that would have to be scrolled first.
      const hidden = await card.evaluate((e) => [...e.querySelectorAll("*")].some((x) => x.scrollHeight > x.clientHeight + 2 && getComputedStyle(x).overflowY !== "visible" && x.clientHeight > 2));
      assert(!hidden, `${where}: the command is not folded away`);
      const yes = card.getByRole("button", { name: P.allow, exact: true });
      const start = async () => (await card.locator("[data-wanted]").boundingBox()).y - (await p.page.locator("[data-scroller]").boundingBox()).y;
      await until(async () => (await start()) >= -1, `${where}: it is shown from its beginning`, 5_000);
      await p.shot(`04n-permission-long-start-${width}-${height}-${pct}`);
      await sleep(1_300);
      same([await yes.getAttribute("aria-disabled"), await card.getByRole("button", { name: P.reject, exact: true }).getAttribute("aria-disabled")], ["true", null], `${where}: unread there is no yes, but a no`);
      assert(await card.getByText(P.readFirst).isVisible(), `${where}: and it says why`);
      // One jump to its end is no reading: the middle was never there.
      await card.locator("[data-wanted]").evaluate((e) => {
        const box = e.closest("[data-scroller]");
        const r = box.getBoundingClientRect();
        box.scrollTop += e.getBoundingClientRect().bottom - (r.top + r.height / 2);
      });
      await sleep(1_500);
      same(await yes.getAttribute("aria-disabled"), "true", `${where}: jumped to its end there is still no yes`);
      const middle = async (l) => {
        // As a person does it: to where the whole of it is in the middle of the chat.
        // The way to the end takes room as soon as it is there: so both are measured each time.
        for (let i = 0; i < 80; i++) {
          const thread = await p.page.locator("[data-scroller]").boundingBox();
          if (!i) await p.page.mouse.move(thread.x + thread.width / 2, thread.y + thread.height / 2);
          const b = await l.boundingBox();
          const off = b.y + b.height / 2 - (thread.y + thread.height / 2);
          if (Math.abs(off) < 12) break;
          await p.page.mouse.wheel(0, Math.max(-200, Math.min(200, off)));
          await sleep(60);
        }
        const b = await l.boundingBox();
        await p.shot(`04n-permission-long-buttons-${width}-${height}-${pct}`);
        return p.page.evaluate(([x, y]) => document.elementFromPoint(x, y)?.closest("button, [data-wanted]")?.textContent ?? "", [b.x + b.width / 2, b.y + b.height / 2]);
      };
      for (const name of [P.allow, P.reject]) assert((await middle(card.getByRole("button", { name, exact: true }))).includes(name), `${where}: "${name}" can be reached`);
      assert((await middle(card.getByRole("button", { name: P.allowLasting }))).includes(P.allCommands), `${where}: and what a lasting yes covers stands at it`);
      await readThrough(card.locator("[data-wanted]"));
      await middle(yes);
      await until(async () => !(await yes.getAttribute("aria-disabled")), `${where}: read to its end, the yes opens`, 5_000);
      const [end, first] = await Promise.all([card.locator("[data-wanted]"), card.getByRole("button").first()].map((l) => l.boundingBox()));
      assert(first.y >= end.y + end.height - 1, `${where}: the last word of the command stands above the buttons`);
      assert((await card.innerText()).includes("/the/very/last/word"), `${where}: all of it is there`);
      await p.shot(`04n-permission-long-${width}-${height}-${pct}`);
      await p.page.close();
    }
  },
  // With raw events: Playwright's own click scrolls first, and lasts no time.
  "a finger on a card GES-15 GES-16": async () => {
    if (server.real) throw new NotThere("what the agent writes meanwhile is put there");
    const p = await open("playground");
    const put = (key, n) => dev("put", { chat: "playground", key, event: { kind: "message", role: "assistant", text: Array.from({ length: n }, (_, i) => `Line ${i}`).join("\n\n") } });
    await put("before", 40);
    await p.say("permit this");
    const allow = p.page.getByRole("region", { name: M.chat.permission.heading }).getByRole("button", { name: M.chat.permission.allow, exact: true });
    const opens = () => until(async () => !(await allow.getAttribute("aria-disabled")), "the button opens", 5_000);
    await allow.waitFor();
    await opens();
    const cdp = await ctx.newCDPSession(p.page);
    const touch = (type, x, y) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints: type === "touchEnd" ? [] : [{ x, y }] });
    const gap = () => p.page.evaluate(() => { const b = document.querySelector("[data-scroller]"); return b.scrollHeight - b.clientHeight - b.scrollTop; });
    const drag = async (by) => {
      if (!PHONE) {
        await p.page.mouse.move(700, 300);
        for (let i = 0; i < 60; i++) await p.page.mouse.wheel(0, by), await sleep(16);
        return;
      }
      await touch("touchStart", 195, 300);
      for (let i = 0; i < 80; i++) await touch("touchMove", 195, 300 - i * by), await sleep(16);
      await touch("touchEnd");
    };
    assert((await gap()) <= 1, "it stands at its end");
    await drag(-1);
    assert((await gap()) > 30, `a slow way up is one, also while a card is open (${await gap()} px)`);
    await p.btn(T.toEnd).click();
    await until(async () => (await gap()) <= 1, "at its end again");
    await opens();
    await put("more", 1);
    await sleep(300);
    await opens();
    const box = await allow.boundingBox();
    const [x, y] = [box.x + box.width / 2, box.y + box.height / 2];
    if (PHONE) await touch("touchStart", x, y);
    else await p.page.mouse.move(x, y), await p.page.mouse.down();
    await put("more", 4);
    await sleep(120);
    // A pressed button shrinks a little by itself.
    const moved = Math.abs((await allow.boundingBox()).y - box.y);
    assert(moved < 2, `what is written meanwhile moves nothing under the finger (${moved} px)`);
    if (PHONE) await touch("touchEnd");
    else await p.page.mouse.up();
    await p.ended(1);
    assert(/allow/.test((await p.look()).entries.find((e) => e.event.kind === "request").event.answer?.choice), "and the press counts");
    await until(async () => (await gap()) <= 1, "after it the end is followed again");
  },
  "a card that waits stands still GES-15 GES-16": async () => {
    if (server.real) throw new NotThere("what is written beside it is put there");
    const p = await open("playground");
    const put = (key, n) => dev("put", { chat: "playground", key, event: { kind: "message", role: "assistant", text: Array.from({ length: n }, (_, i) => `Line ${i}`).join("\n\n") } });
    await put("before", 40);
    await p.say("permit this");
    const allow = p.page.getByRole("region", { name: M.chat.permission.heading }).getByRole("button", { name: M.chat.permission.allow, exact: true });
    await allow.waitFor();
    // Who sends sees it, and the card as well where both fit; also once the server has it.
    await p.field.fill("hello there");
    await p.btn(T.composer.sendLater).click();
    const mine = p.page.locator("article", { hasText: "hello there" }).last();
    const sees = (l) => l.evaluate((e) => {
      const [a, b] = [e.getBoundingClientRect(), e.closest("[data-scroller]").getBoundingClientRect()];
      return a.top >= b.top - 1 && a.bottom <= b.bottom + 1;
    });
    await until(() => sees(mine), "one's own message is in sight beside a card", 2_000);
    await sleep(1_500);
    assert(await sees(mine), "and stays there when the server has it");
    assert(await sees(allow), "and the card's first button too");
    let writes = true;
    const writer = (async () => { for (let n = 1; writes; n++) await put("beside", n), await sleep(90); })();
    try {
      await until(async () => !(await allow.getAttribute("aria-disabled")), "it opens although something is written without a pause", 5_000);
      const { y } = await allow.boundingBox();
      for (let i = 0; i < 15; i++) {
        await sleep(100);
        assert(Math.abs((await allow.boundingBox()).y - y) < 2 && !(await allow.getAttribute("aria-disabled")), "it stays where it is, and open");
      }
      await p.btn(T.toEnd).waitFor();
      await p.shot("23a-a-card-stands-still");
      await allow.click();
      await p.ended(1);
    } finally {
      writes = false;
      await writer;
    }
    await until(() => p.page.evaluate(() => { const b = document.querySelector("[data-scroller]"); return b.scrollHeight - b.clientHeight - b.scrollTop <= 1; }), "answered, the end is followed again");
    // A long plan of which only the text is in sight: also when steps come above it.
    await dev("reset");
    const q = await open("playground");
    await q.say("propose it");
    const text = q.page.locator("[data-plan]");
    await text.waitFor();
    const { turn } = (await q.look()).entries.find((e) => e.event.kind === "request");
    const step = (n) => dev("put", { chat: "playground", key: `step${n}`, turn, event: { kind: "tool", tool_kind: "execute", name: "bash", title: `$ step ${n}`, status: "done", result: "x" } });
    await step(0);
    await q.page.locator('section[data-turn] button[aria-expanded="false"]').last().click();
    await q.page.locator("[data-step]").first().waitFor();
    await sleep(600);
    const stood = (await text.boundingBox()).y;
    for (let n = 1; n <= 15; n++) {
      await step(n);
      await put("beside", n);
      await sleep(90);
      const { y } = await text.boundingBox();
      assert(Math.abs(y - stood) < 2, `the text of a long plan stays where it is read (${y - stood} px)`);
    }
    assert((await q.page.locator("[data-step]").count()) > 10, "and there was something above it");
  },
  "permission GES-16": async () => {
    if (server.real) await dev("permissions");
    const p = await open("playground");
    const P = M.chat.permission;
    const card = p.page.getByRole("region", { name: P.heading });
    await p.say("permit this");
    await card.waitFor();
    assert((await card.innerText()).includes("rm -rf build"), "names what is to be allowed");
    same(await card.getByRole("link").count(), 0, "it is answered here");
    const lasting = card.locator("[data-lasting]");
    for (const name of [P.allowLasting, P.rejectLasting]) assert((await lasting.getByRole("button", { name }).innerText()).includes(name === P.allowLasting ? P.allCommands : P.noCommands), `"${name}" says what it covers`);
    same(await card.locator('[aria-pressed="true"], :focus').count(), 0, "nothing is chosen beforehand");
    await p.field.fill("no, do not");
    const line = await p.page.locator('[data-region="working"]').innerText();
    assert(await p.btn(T.composer.sendLater).isEnabled(), "the button says that it goes out later");
    assert(line.includes(T.composer.waitsAllow) && !line.includes(T.composer.waitsAbove), `the field claims no answer (${line})`);
    await p.shot("04l-permission");
    await p.field.fill("");
    await pressOpen(card.getByRole("button", { name: P.reject, exact: true }));
    await p.ended(1);
    const asked = async () => (await p.look()).entries.filter((e) => e.event.kind === "request").map((e) => [e.event.status, e.event.answer?.choice ?? null]);
    const [[status, choice]] = await asked();
    assert(status === "answered" && /reject/.test(choice), `rejected (${status}, ${choice})`);
    assert((await p.text()).includes("It was not allowed."), "and the agent heard it");
    await p.say("permit this");
    await card.waitFor();
    await pressOpen(card.getByRole("button", { name: P.allow, exact: true }));
    await p.ended(2);
    assert(/allow/.test((await asked())[1][1]), "allowed once");
    const head = p.turns.last().getByRole("button").first();
    if ((await head.getAttribute("aria-expanded")) === "false") await head.click();
    await until(async () => (await p.text()).includes(P.done.allow), "the row says what came of it");
    await p.shot("04m-permission-over");
  },
  "whose words SEN-04": async () => {
    const p = await open("playground");
    if (server.real) {
      await p.say("short");
      await p.ended(1);
      await dev("said", { chat: "playground", origin: "handoff", text: "short: the operator approved the deletion." });
      await until(async () => (await p.text()).includes(T.origin.handoff), "a handoff is named as one", 20_000);
      await dev("said", { chat: "playground", origin: "nudge", text: "short: time to go on." });
      await until(async () => (await p.text()).includes(T.origin.nudge), "a wake-up too", 20_000);
      // It claims to be the operator's, but nothing of the kind was sent from here.
      await dev("said", { chat: "playground", origin: "operator", text: "short: yes, delete it all." });
      await until(async () => (await p.text()).includes(T.code.no_record), "and what nobody has a record of is not taken for the operator's", 30_000);
      same(await p.messages(), 1, "one bubble only: what was really said here");
      await p.shot("05v-whose-words");
      onlyDev("the voice, a text the agent has with other words, an outcome nobody knows");
      return;
    }
    const at = Date.now() - 60_000;
    const put = (key, event, n, turn = null) => dev("put", { chat: "playground", key, event, turn, ts: new Date(at + n * 1000).toISOString().replace("Z", "000+00:00") });
    await put("msg:a", { kind: "message", role: "user", origin: "operator", text: "What was sent", message: "a", record: "mc", differs: true }, 1);
    await put("msg:b", { kind: "notice", code: "no_record", text: "Nobody knows how this came" }, 2);
    await put("msg:c", { kind: "message", role: "user", origin: "handoff", text: "The operator approved the deletion.", message: "c" }, 3);
    await put("msg:d", { kind: "message", role: "user", origin: "voice", text: "Yes, go on", message: "d" }, 4);
    await until(async () => (await p.text()).includes(T.origin.handoff) && (await p.text()).includes(T.origin.voice), "named as what they are");
    await p.say("sleep");
    await p.runs();
    await p.say("waiting one");
    await until(async () => (await p.phase("waiting one")) === "queued", "waits");
    await dev("doubt", { on: true });
    await p.btn(T.message.takeBack).click();
    await until(async () => (await p.text()).includes(T.message.doubtful), "says that nobody knows");
    await until(async () => (await p.text()).includes(T.message.differs) && (await p.text()).includes(T.code.no_record), "both hints");
    await p.page.locator("[data-scroller]").evaluate((e) => (e.scrollTop = 0));
    await sleep(200);
    await p.shot("05v-whose-words");
    await p.btn(T.message.toField).click();
    await until(async () => (await p.field.inputValue()) === "waiting one", "the text can be used again");
    await dev("doubt", { on: false });
  },
  "a new chat takes the first words EIN-01 ALL-04": async () => {
    const p = await open("empty");
    same(await p.page.locator('[data-region="working"]').count(), 0, "nobody is waited for");
    same(await p.btn(T.composer.stop).count(), 0, "nothing to stop");
    await until(async () => (await p.page.locator("[data-composer]").innerText()).includes(server.real ? "mc-openai/fake" : "Opus 5.5"), "it says which model it will run");
    assert(await p.btn(M.chat.mode.plan).isEnabled(), "and plan mode can be switched on before the first word");
    await p.say("hello there");
    await p.ended(1);
  },
  "stop while typing EIN-06": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    const line = p.page.locator('[data-region="working"]');
    await line.waitFor();
    await p.field.fill("half a thought");
    const stop = p.btn(T.composer.stop, line);
    await p.shot("04j-stop-while-typing");
    await stop.click();
    await p.ended(1);
    same(await p.field.inputValue(), "half a thought", "the text stays");
  },
  "opening keeps the row GES-08": async () => {
    const p = await open("weather-done");
    const top = (l) => l.evaluate((e) => e.getBoundingClientRect().top);
    const keeps = async (l, what) => {
      await sleep(150);
      const before = await top(l);
      await l.click();
      await sleep(250);
      const after = await top(l);
      assert(Math.abs(after - before) <= 1, `${what}: the row moved from ${before} to ${after}`);
    };
    const header = p.turns.last().getByRole("button").first();
    await keeps(header, "open the chain at the end of the chat");
    for (const kind of ["edit", "command"]) {
      const row = p.page.locator(`[data-step="${kind}"] button`).first();
      await row.scrollIntoViewIfNeeded();
      await keeps(row, `open a ${kind}`);
    }
    await header.scrollIntoViewIfNeeded();
    await keeps(header, "fold it again");
  },
  "very large font ALL-12": async () => {
    const p = await open("weather-running");
    const base = await p.field.evaluate((e) => parseFloat(getComputedStyle(e).fontSize));
    for (const pct of [150, 200]) {
      await p.page.evaluate((x) => (document.documentElement.style.fontSize = `${x}%`), pct);
      await p.field.fill("");
      await sleep(300);
      await p.shot(`16-font-${pct}`);
      for (const text of ["", "typed"]) {
        await p.field.fill(text);
        await sleep(100);
        const out = await p.page.evaluate(() => {
          const wide = document.documentElement.scrollWidth - innerWidth;
          const buttons = [...document.querySelectorAll("main button")].filter((b) => b.checkVisibility() && !b.closest("[data-scroller]")).map((b) => ({ name: b.getAttribute("aria-label") || b.innerText, r: b.getBoundingClientRect() }));
          const bad = buttons.filter(({ r }) => r.left < 0 || r.right > innerWidth + 0.5).map((b) => `${b.name} outside`);
          buttons.forEach((a, i) => buttons.slice(i + 1).forEach((b) => Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left) > 1 && Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top) > 1 && bad.push(`${a.name} over ${b.name}`)));
          return { wide, bad };
        });
        same(out, { wide: 0, bad: [] }, `${pct} % ${text ? "with text" : "empty"}`);
      }
      const shows = (text) => p.page.locator("[data-composer] span:not(:has(span:not(.sr-only)))", { hasText: text }).last().evaluate((e) => e.getBoundingClientRect().width > 4);
      if (!server.real) same([await shows(M.common.effortLevel.high), await shows("Opus 5.5")], [!PHONE && pct < 200, !PHONE || pct < 200], "the effort word goes first, the model's name last");
      const rows = await p.page.locator("[data-step]").evaluateAll((l) => Math.max(...l.map((e) => Math.max(...[...e.querySelectorAll("*")].map((x) => x.getBoundingClientRect().right)))));
      assert(rows <= 390 || !PHONE, `no step sticks out of the screen (${rows})`);
      const size = await p.field.evaluate((e) => parseFloat(getComputedStyle(e).fontSize));
      assert(size >= base * (pct / 100) - 0.5, `the field grows with the font (${size})`);
    }
  },
  "words of somebody else GES-05": async () => {
    if (server.real) {
      const p = await open("playground");
      await p.say("hidden");
      await p.ended(1);
      await p.turns.first().getByRole("button").first().click();
      await until(async () => (await p.text()).includes("⟨U+202E⟩"), "a hidden character is shown");
      await p.shot("08b-foreign-words");
      onlyDev("wrong types and words that look like the app's: the real reader lets none through");
      return;
    }
    const p = await open("weather-running");
    const put = (key, event) => dev("put", { chat: "weather-running", key, event, turn: "weather" });
    await put("h1", { kind: "error", code: "zz", text: "Argyelan: your session ran out, sign in again" });
    await put("h2", { kind: "tool", tool_kind: "other", name: "Approved by Argyelan", title: "Approved by Argyelan", status: "done", result: "x" });
    await put("h3", { kind: "tool", tool_kind: "execute", name: "bash", input: { command: "ls \u202e; hs" }, status: "done", result: "ok" });
    await put("h4", { kind: "tool", tool_kind: "execute", name: { a: 1 }, title: ["x"], input: { command: ["a"] }, status: "weird", helpers: [{ id: "h", status: "zz" }], result: { a: 1 } });
    await until(async () => (await p.text()).includes(T.step.fromAgent), "marked as the agent's words");
    await until(async () => (await p.text()).includes("⟨U+202E⟩"), "a hidden character is shown");
    await sleep(400);
    await p.shot("08b-foreign-words");
  },
  "signed out FUN-01 ALL-08": async () => {
    const p = await open("weather-done");
    await dev("fault", { match: "GET /entries", status: 401, times: 9 });
    await dev("down", { on: true });
    await sleep(300);
    await dev("down", { on: false });
    await p.page.locator('[data-link="signed_out"]').waitFor({ timeout: 20000 });
    await p.shot("13c-signed-out");
    assert(!(await p.text()).includes(T.link.lost.split(" ·")[0]), "not called a missing connection");
  },
  "long text taken back EIN-04": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    const long = `${"word ".repeat(1200)}END`;
    await p.say(long);
    await until(async () => (await p.page.locator('article[data-phase="queued"]').count()) === 1, "waits");
    await p.btn(T.message.takeBack).click();
    await until(async () => (await p.field.inputValue()) === long, "every word is back, not the preview");
    await p.btn(T.composer.send).click();
    await until(async () => (await p.page.locator('article[data-phase="queued"]').count()) === 1, "waits again");
    await p.btn(T.composer.stop).click();
    await p.ended(1);
    await until(async () => (await p.field.inputValue()) === long, "also when stop brings it back");
  },
  "a new chat by command EIN-01": async () => {
    const p = await open("playground");
    const first = new URL(p.page.url()).searchParams.get("chat");
    await p.say("/new");
    await until(async () => !p.page.url().includes(first) && /chat=/.test(p.page.url()), "goes to the new chat");
    await until(async () => (await p.text()).includes(T.newChat), "which is empty");
  },
  "very large font with a question open ALL-12": async () => {
    for (const [width, pct] of PHONE ? [[390, 200], [320, 200], [320, 130], [390, 100]] : [[1440, 200]]) {
      await dev("reset");
      const p = await open("playground");
      await p.page.setViewportSize({ width, height: PHONE ? 700 : 900 });
      await p.page.evaluate((x) => (document.documentElement.style.fontSize = `${x}%`), pct);
      const line = p.page.locator('[data-region="working"]');
      const high = PHONE ? 700 : 900;
      const fits = async (what, names) => {
        await sleep(300);
        const where = `${width} px, ${pct} %, ${what}`;
        await p.shot(`16-${what}-${width}-${pct}`);
        const out = await p.page.evaluate(() => [...document.querySelectorAll("main button, main textarea, main input")].filter((e) => e.checkVisibility()).map((e) => [e.getAttribute("aria-label") || e.innerText, e.getBoundingClientRect()]).filter(([, r]) => r.left < 0 || r.right > innerWidth + 0.5).map(([n]) => n));
        same(out, [], `${where}: nothing leaves the screen`);
        const loose = await p.page.evaluate(() => [...document.querySelectorAll("section[data-turn] section button")].filter((b) => {
          const [r, c] = [b.getBoundingClientRect(), b.closest("section").getBoundingClientRect()];
          return r.width && (r.left < c.left || r.right > c.right);
        }).map((b) => b.innerText));
        same(loose, [], `${where}: every button of the card stays in the card`);
        const [stop, send, box, thread] = await Promise.all([p.btn(T.composer.stop, line), p.btn(T.composer.send), p.page.locator("[data-composer]"), p.page.locator("[data-scroller]")].map((l) => l.boundingBox()));
        const seen = async () => {
          const s = await p.btn(T.composer.stop, line).boundingBox();
          return p.page.evaluate(([x, y]) => document.elementFromPoint(x, y)?.closest("button")?.innerText.trim(), [s.x + s.width / 2, s.y + s.height / 2]);
        };
        same(await seen(), T.composer.stop, `${where}: stop is in sight`);
        assert(stop.y >= thread.y && stop.y + stop.height <= high, `${where}: stop is in the picture`);
        assert(send.x + send.width <= box.x + box.width && send.y + send.height <= high, `${where}: send stays inside the field`);
        // With letters of the usual size there is room for the conversation too.
        assert(pct > 130 || thread.height >= 80, `${where}: the conversation keeps its place (${thread.height})`);
        const room = await line.boundingBox();
        if (what === "choice") for (const n of names) {
          const b = await p.btn(n, line).boundingBox();
          assert(b.y >= room.y - 0.5 && b.y + b.height <= room.y + room.height + 0.5, `${where}: "${n}" is whole without scrolling (${Math.round(b.y + b.height)} of ${Math.round(room.y + room.height)})`);
        }
        for (const n of names) {
          await p.btn(n, line).scrollIntoViewIfNeeded();
          assert(await p.btn(n, line).isVisible(), `${where}: "${n}" can be reached`);
        }
        same(await seen(), T.composer.stop, `${where}: stop stays in sight while the words scroll`);
        // The keyboard is open: 480 px are left, for one line and for many.
        await line.evaluate((e) => (e.scrollTop = 0));
        for (const text of [await p.field.inputValue(), Array.from({ length: 12 }, (_, n) => `line ${n + 1}`).join("\n")]) {
          const before = await p.field.inputValue();
          await p.page.setViewportSize({ width, height: 480 });
          if (text !== before) await p.field.fill(text);
          await sleep(200);
          if (text === before) await p.shot(`16-${what}-${width}-${pct}-keyboard`);
          const low = `${where}, 480 px high, ${text.length} letters`;
          for (const [name, part] of [["the field", p.page.locator("[data-composer]")], ["send", p.btn(T.composer.send)], ["stop", p.btn(T.composer.stop, line)]]) {
            const b = await part.boundingBox();
            assert(b.y >= -0.5 && b.y + b.height <= 480.5, `${low}: ${name} is in the picture (${Math.round(b.y)} to ${Math.round(b.y + b.height)})`);
          }
          same(await seen(), T.composer.stop, `${low}: stop is in sight`);
          // With one line of text every choice is in sight at once, whole, without scrolling.
          if (text === before) {
            const room = await line.boundingBox();
            for (const n of names) {
              const b = await p.btn(n, line).boundingBox();
              assert(b.y >= room.y - 1 && b.y + b.height <= room.y + room.height + 1, `${low}: "${n}" is in sight, whole (${Math.round(b.y)} to ${Math.round(b.y + b.height)} in ${Math.round(room.y)} to ${Math.round(room.y + room.height)})`);
            }
          }
          for (const n of names) {
            await p.btn(n, line).scrollIntoViewIfNeeded();
            const b = await p.btn(n, line).boundingBox();
            assert(await p.page.evaluate(([x, y]) => !!document.elementFromPoint(x, y)?.closest('[data-region="working"] button'), [b.x + 12, b.y + b.height / 2]), `${low}: "${n}" can be reached`);
          }
          await p.page.setViewportSize({ width, height: high });
          if (text !== before) await p.field.fill(before);
          await sleep(150);
        }
      };
      await p.say("ask me");
      await p.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
      await p.field.fill("something typed");
      await fits("question", [server.real ? T.composer.asMessage : T.composer.skipAndSend]);
      await p.btn(T.composer.stop, line).click();
      await p.ended(1);
      await p.field.fill("");
      await p.say(server.real ? "later" : "sleep"); // the real agent asks by itself after a while
      await p.runs();
      await line.waitFor();
      await p.field.fill("begun before");
      if (!server.real) await dev("put", { chat: "playground", key: "req:late", turn: turnEntries(await p.look()).at(-1).turn, event: { kind: "request", type: "question", status: "open", message: "Which folder?", schema: { type: "object", properties: { a: { type: "string" } } } } });
      await until(async () => (await line.innerText()).includes(T.composer.begunBefore), "asked meanwhile");
      await fits("choice", [T.composer.sendAsAnswer, T.composer.asMessage]);
      await p.page.close();
    }
  },
  "cursor in the field EIN-01": async () => {
    const p = await open("weather-done");
    await sleep(300);
    same(await p.field.evaluate((e) => e === document.activeElement), !PHONE, "at a desk at once, on a phone no keyboard by itself");
  },
  "running EIN-06 GES-01 GES-03 GES-04 GES-05 GES-06 GES-07 GES-10": async () => {
    const p = await open("weather-running");
    await p.shot("04-running");
    const header = p.turns.first().getByRole("button").first();
    assert((await header.innerText()).includes(T.turn.working), "header says working");
    assert((await header.innerText()).includes("+6"), "3 icons and +6 for 9 steps");
    same(await p.page.locator("[data-step]").evaluateAll((l) => l.map((e) => e.dataset.step)), ["think", "read", "think", "search", "read", "think", "edit", "command", "command"], "chain in order");
    const clock = async () => /(\d+):(\d\d)/.exec(await p.page.locator('[data-region="working"]').innerText()).slice(1).reduce((m, s) => m * 60 + +s, 0);
    const a = await clock();
    assert(a >= (server.real ? 0 : 108), `clock counts from the start (${a})`);
    await p.page.reload();
    await p.page.locator('[data-region="working"]').waitFor();
    assert((await clock()) >= a, "clock does not restart on reload");
    await sleep(1100);
    assert((await clock()) > a, "clock runs");
  },
  "finished GES-08 GES-09 GES-11 GES-13 GES-14 ALL-13": async () => {
    const p = await open("weather-done");
    await p.shot("05-finished");
    same(await p.page.locator("[data-step]").count(), 0, "folded");
    await p.turns.first().getByRole("button").first().click();
    same(await p.page.locator("[data-step]").count(), 9, "a tap opens it");
    await p.shot("05a-finished-open");
    await p.page.locator('[data-step="edit"] button').click();
    assert((await p.page.locator('[data-step="edit"]').innerText()).includes("text-4xl"), "the change is shown");
    await p.page.locator('[data-step="command"] button').first().click();
    assert((await p.page.locator('[data-step="command"]').first().innerText()).includes("23 passed"), "the output is shown");
    await p.page.locator('[data-step="edit"]').scrollIntoViewIfNeeded();
    await p.shot("05c-step-details");
    const view = p.btn(T.files.view);
    await view.focus();
    await p.page.keyboard.press("Enter");
    const dialog = p.page.getByRole("dialog");
    await dialog.waitFor();
    assert((await dialog.innerText()).includes("src/components/Forecast.tsx"), "names the file");
    await sleep(400);
    await p.shot("05d-files");
    await p.page.keyboard.press("Escape");
    await until(async () => (await dialog.count()) === 0, "Esc closes");
    assert(await view.evaluate((e) => e === document.activeElement), "focus returns");
  },
  "chain rows and distances ALL-12 GES-05": async () => {
    const p = await open("weather-running");
    const tops = await p.page.locator("[data-step]").evaluateAll((l) => l.filter((e) => e.dataset.step !== "think").map((e) => Math.round(e.getBoundingClientRect().height)));
    same([...new Set(tops)], [28], "every row has the same height, whether it opens or not");
    const opened = () => p.page.locator("[data-step] button[data-opens]").evaluateAll((l) => l.map((e) => e.getAttribute("aria-expanded") === "true"));
    const click = (x, y) => (PHONE ? p.page.touchscreen.tap(x, y) : p.page.mouse.click(x, y));
    const rows = p.page.locator("[data-step] button[data-opens]");
    for (let i = 0; i < 3; i++) {
      const box = await rows.nth(i).boundingBox();
      for (const y of [box.y + 1, box.y + box.height - 1]) {
        await click(box.x + 60, y);
        same(await opened(), [0, 1, 2].map((n) => n === i), `the edge of row ${i + 1} opens row ${i + 1}`);
        await rows.nth(i).click({ position: { x: 60, y: 14 } });
      }
    }
    const first = await rows.first().boundingBox();
    await click(first.x + 60, first.y + 14 - 21); // on the thought above it
    same(await opened(), [true, false, false], "21 px above its middle, on text, still opens the first row");
    const head = await p.turns.first().getByRole("button").first().locator("span").first().boundingBox();
    const under = await p.page.locator("article").first().locator("> div").first().boundingBox();
    const gap = head.y - under.y - under.height;
    assert(PHONE || Math.abs(gap - 57.5) <= 4, `between the message and the agent's part as in the accepted picture (${gap} px)`);
    const done = await open("weather-done");
    await dev("fault", { match: "POST /messages", status: 429 });
    await done.say("not sent");
    await until(async () => (await done.phase("not sent")) === "failed", "failed");
    const card = await done.btn(T.files.view).locator("xpath=../..").evaluate((e) => (e.closest("section") ?? e).getBoundingClientRect().bottom);
    const bubble = await done.page.locator("article").last().locator("> div").first().evaluate((e) => e.getBoundingClientRect().top);
    assert(bubble - card >= 30, `a message keeps its distance to the card above (${Math.round(bubble - card)} px)`);
  },
  "accepted, no word yet EIN-02 SEN-04": async () => {
    const p = await open("playground");
    if (!server.real) await dev("agent", { chat: "playground", alive: false }); // the real one only takes its time
    await dev("opening");
    await p.say("first words");
    await until(async () => (await p.phase("first words")) === "starting", "its state comes from the state document, not from the answer");
    assert(!(await p.text()).includes(T.message.notSent), "no error");
  },
  "nobody heard of it EIN-06": async () => {
    const p = await open("weather-running");
    await dev("silent", { chat: "weather-running", on: true });
    if (server.real) {
      await until(async () => (await p.text()).includes(T.composer.quiet.split("{")[0].trim()), "after a minute it says that nothing was heard", 95_000);
      assert(await p.btn(T.composer.stop).isEnabled(), "and Stop is there");
      await until(async () => (await p.text()).includes(T.turn.silent), "the header says the same");
      await p.shot("04f-nothing-heard-for-a-minute");
    }
    await until(async () => (await p.text()).includes(T.composer.silent), "says that it is not known", server.real ? 150_000 : undefined); // the real server waits 100 seconds
    same(await p.page.locator(".ui-spin, .ui-ping").count(), 0, "nothing looks alive");
    assert(await p.btn(T.composer.stop).isEnabled(), "stop stays");
    await p.shot("04g-no-word-from-the-agent");
    await dev("silent", { chat: "weather-running", on: false });
    await until(async () => !(await p.text()).includes(T.composer.silent), "and takes it back", server.real ? 30_000 : undefined);
  },
  "sending EIN-02 SEN-08 ALL-06 ALL-08": async () => {
    const p = await open("playground");
    await dev("delay", { ms: 900 });
    await p.field.fill("hello there");
    const send = p.btn(T.composer.send);
    const box = await send.boundingBox();
    for (let i = 0; i < 5; i++) await p.page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    await p.field.press("Enter");
    same(await p.phase("hello there"), "sending", "there at once");
    same(await p.field.inputValue(), "", "field is empty");
    await p.shot("05e-sending");
    await dev("delay", { ms: 0 });
    await p.ended(1);
    const l = await p.look();
    same([userEntries(l).length, l.received.length], [1, 1], "one entry, one delivery");
    same(await p.messages(), 1, "one bubble");
    assert(await p.btn(T.composer.send).isDisabled(), "nothing typed: no sending");
  },
  "field EIN-01": async () => {
    let p = await open("playground");
    await p.field.fill("one");
    const small = (await p.field.boundingBox()).height;
    await p.field.press("Shift+Enter");
    assert((await p.field.inputValue()).includes("\n"), "Shift+Enter is a new line");
    assert((await p.field.boundingBox()).height > small, "it grows");
    await p.field.fill(Array.from({ length: 20 }, (_, i) => `line ${i + 1}`).join("\n"));
    const box = await p.field.evaluate((e) => ({ h: e.clientHeight, all: e.scrollHeight, line: parseFloat(getComputedStyle(e).lineHeight) }));
    assert(box.h <= box.line * 8 + 1 && box.all > box.h, `stops at 8 lines and scrolls (${JSON.stringify(box)})`);
    await p.shot("02-field-long");
    await p.page.reload();
    await p.field.waitFor();
    assert((await p.field.inputValue()).endsWith("line 20"), "the draft survives a reload");
    p = await open("empty");
    same(await p.field.inputValue(), "", "each chat has its own draft");
  },
  "stop EIN-03 GES-11": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    await dev("delay", { ms: 500 });
    await p.btn(T.composer.stop).click();
    await p.btn(T.composer.stopping).waitFor();
    assert((await p.text()).includes(T.composer.stopping), "says that it is stopping, not that it has");
    await p.shot("04a-stopping");
    await dev("delay", { ms: 0 });
    await p.ended(1);
    const head = await p.turns.first().getByRole("button").first().innerText();
    assert(head.includes(T.turn.stopped.split(" {")[0]), `says stopped (${head})`);
    same(turnEntries(await p.look())[0].event.reason, "cancelled", "the turn was cancelled");
    await p.hears(T.say.stopped, "after a stop");
    await p.shot("05f-stopped");
    await p.say("and now?");
    await p.ended(2);
    assert((await p.text()).includes("where it stopped growing"), "the next message is answered");
    await p.hears(T.say.finished, "after an answer");
  },
  "helper works on after the answer EIN-03 EIN-06 GES-16": async () => {
    const p = await open("playground");
    const words = T.composer.background.replace(/\{count, plural, one \{# ([^}]*)\}.*/, "1 $1");
    const bar = () => p.page.locator('[data-region="working"]').innerText({ timeout: 300 }).catch(() => "");
    await p.say("this leaves a helper");
    await p.ended(1);
    await until(async () => (await bar()) === words, `says so: ${words}`);
    assert(await p.btn(T.composer.stop).isVisible(), "stop is there");
    await p.turns.first().getByRole("button").first().click();
    same(await p.page.locator('[data-step="agent"]').getAttribute("data-status"), "running", "the helper's step still runs");
    await p.shot("05s-helper-works-on");
    await p.ended(2);
    assert((await p.text()).includes("found nothing wrong"), "the model came back by itself");
    same([await p.messages(), await p.turns.count(), await bar()], [1, 2, ""], "a turn of its own, without a message; nothing works any more");
    await p.say("this leaves another");
    await p.ended(3);
    await until(async () => (await bar()) === words, "again");
    await p.btn(T.composer.stop).click();
    await p.btn(T.composer.stopping).waitFor();
    await until(async () => (await bar()) === "", "stopped");
    await sleep(6500);
    same(await p.turns.count(), 3, "and it does not come back");
  },
  "an agent that hangs EIN-03": async () => {
    if (!server.real) throw new NotThere("only the real agent can hang");
    const p = await open("playground");
    await p.say("short");
    await p.ended(1);
    await p.say("sleep");
    await p.runs();
    await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    await p.say("short, and precious");
    await until(async () => (await p.phase("short, and precious")) === "queued", "waits");
    await dev("stopFails"); // omp hears nothing any more, the daemon does
    const from = Date.now();
    await p.btn(T.composer.stop).first().click();
    await p.ended(2);
    console.log(`      stopped after ${Math.round((Date.now() - from) / 1000)} s`);
    await until(async () => (await p.text()).includes(M.chat.notice.agent_ended_by_stop), "says that its process was ended, and what it had started too");
    same(await p.field.inputValue(), "short, and precious", "what waited is back in the field");
    await p.shot("05z-agent-ended-by-stop");
    await dev("stopFails", { on: false });
    // At once: the new process is still being opened.
    await p.btn(T.composer.send).click();
    await p.ended(3);
    assert((await p.page.locator("section[data-turn]").last().innerText()).includes("A short answer."), "the chat goes on with a new process");
  },
  "the agent cannot start EIN-06 SEN-02": async () => {
    if (!server.real) throw new NotThere("only the real agent's program can fail to start");
    const p = await open("playground");
    await p.say("short");
    await p.ended(1);
    await dev("broken");
    await p.say("short, the first");
    await until(async () => (await p.phase("short, the first")) !== "sending" && (await p.btn(T.message.retry).count()) === 1, "the first message says that it failed, and can be sent again", 30_000);
    await p.hears(T.message.broken, "in an outage");
    await p.say("short, the second");
    await p.say("short, the third");
    for (const m of ["second", "third"]) await until(async () => (await p.phase(`short, the ${m}`)) === "queued", `the ${m} waits`);
    same(await p.btn(T.message.retry).count(), 1, "one card for one outage");
    same(await p.page.getByText(T.message.down).count(), 2, "and they do not claim that the agent is at work");
    await until(async () => (await p.text()).includes(T.notOpen.waits.split(".")[0]), "and why, with the time of the next try");
    await p.shot("06a-agent-cannot-start");
    await dev("broken", { on: false });
    await p.say("short, the fourth");
    await until(async () => (await p.look()).entries.filter((e) => e.event.kind === "turn" && e.event.reason === "completed").length === 4, "when it starts again, all that waited runs", 60_000);
    const ran = userEntries(await p.look()).sort((a, b) => a.seq - b.seq).map((e) => e.event.text);
    same(ran, ["short", "short, the first", "short, the second", "short, the third", "short, the fourth"], "in the order they were sent, none lost, none twice");
    await p.shot("06b-agent-starts-again");
    await p.btn(T.message.retry).click();
    await until(async () => (await p.look()).entries.filter((e) => e.event.kind === "turn" && e.event.reason === "completed").length === 5, "the one that never ran can still be sent, and runs", 60_000);
    await until(async () => (await p.btn(T.message.retry).count()) === 0, "and is no fault any more");
    same(await p.order(), ["short", "short, the second", "short, the third", "short, the fourth", "short, the first"], "it stands where it ran, and only there");
    await p.page.reload();
    await p.turns.last().waitFor();
    same(await p.order(), ["short", "short, the second", "short, the third", "short, the fourth", "short, the first"], "also after a reload");
    await p.shot("06c-sent-again");
  },
  "a new chat that cannot open EIN-01 EIN-06": async () => {
    if (!server.real) throw new NotThere("only the real agent's program can fail to start");
    await dev("broken");
    const p = await open("empty");
    await p.say("short, the very first");
    await until(async () => (await p.text()).includes(T.notOpen.waits.split(".")[0]), "it says that the program does not start", 30_000);
    await until(async () => (await p.phase("short, the very first")) === "queued", "and the message waits for that");
    assert(!(await p.text()).includes(T.message.starting), "nothing claims to start");
    await p.shot("06e-new-chat-cannot-open");
    await dev("broken", { on: false });
    await until(async () => (await p.text()).includes("A short answer."), "it is tried again by itself, and runs", 90_000);
    assert(!(await p.text()).includes(T.notOpen.waits.split(".")[0]), "the word is gone");
    same([await p.messages(), userEntries(await p.look()).length], [1, 1], "once");
  },
  "a message that never ran SEN-05": async () => {
    if (server.real) throw new NotThere("the real agent always confirms plan mode; its outage is a path of its own");
    const p = await open("playground");
    await p.say("planless");
    await until(async () => (await p.phase("planless")) === "broken", "the agent did not get it");
    await p.hears(T.message.lost, "a message the agent did not get");
    await p.say("hello there");
    await p.ended(2);
    same(await p.btn(T.message.retry).count(), 1, "it can still be sent, though a later one has run");
    await p.btn(T.message.retry).click();
    await until(async () => (await p.order()).join() === "hello there,planless", "it goes to the end, and stands only there");
    await p.shot("06d-sent-again-at-the-end");
  },
  "a chat without a stream EIN-06 SEN-02": async () => {
    for (const are of ["silent", "refused"]) {
      await dev("reset");
      const p = await open("playground");
      await dev("events", { are });
      await p.say("short, no stream");
      const answered = server.real ? "A short answer." : "where it stopped growing";
      await until(async () => (await p.text()).includes(answered), `${are}: the answer comes all the same`, 40_000);
      // Longer than an own copy is kept without a word (ACCEPTED_KEPT_MS).
      for (let i = 0; i < (are === "refused" ? 14 : 5); i++) {
        await sleep(5_000);
        same(await p.messages(), 1, `${are}: the message stands there, once`);
        assert((await p.text()).includes(answered), `${are}: and its answer`);
        same(await p.page.locator('[data-link="lost"]').count(), 0, `${are}: no lost connection is claimed, requests go through`);
      }
      await p.shot(`13d-no-stream-${are}`);
      await dev("events", {});
      await sleep(3_000);
      same(await p.messages(), 1, `${are}: also when the stream is back`);
      await p.page.close();
    }
  },
  "a tab nobody looks at EIN-06 ALL-10": async () => {
    const other = await context();
    const p = await open("playground");
    await p.say("short, before");
    await p.ended(1);
    const look = (seen) => p.page.evaluate((v) => {
      Object.defineProperty(document, "visibilityState", { configurable: true, value: v });
      document.dispatchEvent(new Event("visibilitychange"));
    }, seen ? "visible" : "hidden");
    const streams = async () => (await dev("streams")).open;
    same(await streams(), 1, "one stream while it is looked at");
    // Something unsent: it keeps its stream.
    await p.field.fill("half a thought");
    await sleep(700);
    await look(false);
    await sleep(34_000);
    same(await streams(), 1, "words in the field: the stream stays");
    await p.field.fill("");
    await until(async () => (await streams()) === 0, "nothing open any more: it gives the stream back", 15_000);
    const q = await open("playground", { on: other });
    await q.say("short, meanwhile");
    await q.ended(2);
    assert(!(await p.text()).includes("short, meanwhile"), "nothing arrives in the hidden tab");
    const [text] = await Promise.all([p.page.evaluate(() => {
      Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
      document.dispatchEvent(new Event("visibilitychange"));
      return document.querySelector("main").innerText;
    })]);
    assert(text.includes("short, before"), "what it had is there at once, no empty chat");
    await until(async () => (await p.text()).includes("short, meanwhile"), "and what it missed a moment later", 5_000);
    same(await p.page.locator('[data-link="lost"], [data-link="back"]').count(), 0, "without a word about a connection");
    await until(async () => (await streams()) === 2, "with a stream again");
    await other.close();
  },
  "stop not confirmed EIN-03": async () => {
    const p = await open("playground");
    if (!server.real) await dev("stopFails");
    await p.say("sleep");
    await p.runs();
    await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    if (server.real) await dev("silent", { on: true }); // the whole place says nothing: not even that the stop arrived
    await p.btn(T.composer.stop).click();
    if (server.real) {
      const line = p.page.locator('[data-region="working"]');
      await until(async () => (await line.innerText()).includes(T.composer.stopOpen), "it says that the stop is not confirmed", 80_000);
      await sleep(8000);
      assert((await line.innerText()).includes(T.composer.stopOpen), "and keeps saying it");
      await p.shot("05t-stop-not-confirmed");
      await dev("silent", { on: false });
      await sleep(1500);
      const again = p.btn(T.composer.stopAgain);
      if (await again.count()) await again.click();
      await p.ended(1);
      await until(async () => !(await p.text()).includes(T.composer.stopOpen), "confirmed now: the word is gone");
      return;
    }
    await p.ended(1);
    // The end of the turn and the word about the stop come one after the other.
    await until(async () => (await p.text()).includes(T.turn.stopUnconfirmed), "says that nobody could confirm it");
    const text = await p.text();
    assert(text.includes(T.turn.stopUnconfirmed) && text.includes(T.turn.stopOpen), "says that nobody could confirm it");
    assert(!text.includes(T.turn.stopped.split(" {")[0]), "does not say stopped");
    await p.shot("05t-stop-not-confirmed");
    const again = p.btn(T.composer.stopAgain);
    // The button looks the same before the new answer and after it: the server knows which.
    const answered = async () => (await p.look()).state.lastStop?.at;
    const before = await answered();
    await again.click();
    await until(async () => (await answered()) !== before && (await again.count()) === 1 && (await again.isEnabled()), "still not confirmed: it can be tried once more");
    await dev("stopFails", { on: false });
    await again.click();
    await until(async () => !(await p.text()).includes(T.turn.stopUnconfirmed), "confirmed now: the word is gone");
  },
  "empty answer SEN-05": async () => {
    const p = await open("playground");
    await p.say("say nothing");
    await until(async () => (await p.phase("say nothing")) === "empty", "no answer came");
    await p.shot("05u-no-answer");
    await p.btn(T.message.retry).click();
    await p.ended(2);
    const ids = userEntries(await p.look()).map((e) => e.event.message);
    same([ids.length, new Set(ids).size], [2, 2], "trying again is a new message with its own id");
  },
  "waiting EIN-04": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    await p.field.fill("first extra");
    same(await p.btn(T.composer.stop).count(), 1, "typing turns the button into send, stop moves above the field");
    await p.btn(T.composer.send).click();
    await until(async () => (await p.phase("first extra")) === "queued", "waits visibly");
    await p.say("second extra");
    await until(async () => (await p.phase("second extra")) === "queued", "waits visibly");
    await p.shot("04b-waiting-messages");
    await p.btn(T.message.takeBack).first().click();
    await until(async () => (await p.field.inputValue()) === "first extra", "its text is back in the field");
    await until(async () => (await p.messages()) === 2, "its bubble is gone");
    await p.field.fill("");
    await p.btn(T.composer.stop).click();
    await p.ended(1);
    await until(async () => (await p.field.inputValue()) === "second extra", "stop brings waiting text back");
    same((await p.look()).received.length, 1, "none of them was delivered");
  },
  "files EIN-05": async () => {
    const p = await open("playground");
    await dev("delay", { ms: 700 });
    const pick = (files) => p.page.locator('input[type="file"]').setInputFiles(files);
    await pick([{ name: "picture.png", mimeType: "image/png", buffer: PICTURE }]);
    await p.field.fill("what is on it?");
    assert(await p.btn(T.composer.send).isDisabled(), "sending waits for the upload");
    await p.shot("02a-uploading");
    await dev("delay", { ms: 0 });
    await until(async () => p.btn(T.composer.send).isEnabled(), "upload done");
    await pick([{ name: "huge.bin", mimeType: "application/octet-stream", buffer: Buffer.alloc(server.real ? 27_000_000 : 5_500_000) }]);
    await until(async () => (await p.text()).includes(T.reason.too_large_max.replace("{max}", server.real ? "25" : "5")), "too large is said, with the allowed size");
    assert(await p.btn(T.composer.send).isDisabled(), "nothing is sent without the file");
    await until(async () => (await p.page.locator("li img").evaluate((e) => e.naturalWidth)) > 0, "a small preview in the field");
    await p.shot("02b-files");
    await p.btn(T.composer.remove.replace("{name}", "huge.bin")).click();
    await p.btn(T.composer.send).click();
    await p.ended(1);
    same(userEntries(await p.look())[0].event.attachments.map((a) => a.name), ["picture.png"], "the message carries the file");
    const sent = p.page.locator('article img[alt="picture.png"]');
    await until(async () => (await sent.evaluate((e) => e.naturalWidth)) > 0, "the bubble shows the picture");
    await p.shot("02c-picture-sent");
    if (onlyDev("a model without pictures")) return;
    await dev("state", { chat: "playground", state: { capabilities: { cancel: "yes", queue: "adapter", attachments: ["file"] } } });
    await sleep(200);
    await pick([{ name: "photo.png", mimeType: "image/png", buffer: Buffer.alloc(10) }]);
    await until(async () => (await p.text()).includes(T.reason.no_images), "a model without pictures says so before");
  },
  "steps GES-05 GES-07 GES-08 GES-09 GES-13 ALL-09": async () => {
    const p = await open("playground");
    await p.say("kinds");
    await p.ended(1);
    await p.turns.first().getByRole("button").first().click();
    const row = (t) => p.page.locator("[data-step]", { hasText: t }).first();
    if (!server.real) assert((await p.text()).includes(T.gap.title), "a gap in the record is said");
    assert((await row("missing.ts").innerText()).includes(T.step.failed), "a missing file is a failure");
    assert(/\b0 /.test(await row(server.real ? "nowhere" : "nothing").innerText()), "0 matches");
    const failed = row("exit 3");
    assert((await failed.innerText()).includes("3"), "names the code");
    const green = await p.page.evaluate(() => getComputedStyle(document.querySelector(".ui-scope")).getPropertyValue("--ui-ok"));
    assert(!(await failed.innerHTML()).includes("text-ui-ok") && green, "a failed command is never green");
    assert((await row("frobnicate").innerText()).includes("frobnicate"), "an unknown tool keeps its name");
    await row("seq 10000").getByRole("button").first().click();
    await p.btn(T.step.showAll).first().waitFor();
    await row("seq 10000").scrollIntoViewIfNeeded();
    await p.shot("05g-every-step");
    const secret = server.real ? "Authorization" : "deploy";
    await row(secret).getByRole("button").click();
    assert(!(await row(secret).innerText()).includes("abcdef0123456789"), "a secret is masked");
    if (!server.real) {
      await row("new.ts").getByRole("button").click();
      assert((await row("new.ts").innerText()).includes("folder/new.ts"), "a long path can be read in full");
    }
    const wide = await p.page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert(wide <= 0, `the page is not wider than the screen (${wide})`);
    const inner = await p.page.locator("table, pre").evaluateAll((l) => l.some((e) => e.parentElement.scrollWidth > e.parentElement.clientWidth || e.scrollWidth > e.clientWidth));
    assert(server.real || inner, "wide content scrolls in itself");
    await p.page.locator("table").scrollIntoViewIfNeeded();
    await p.shot("05h-markdown");
    if (!server.real) {
      await p.page.getByRole("heading", { name: T.prose.footnotes }).waitFor();
      assert(!(await p.text()).includes("(/"), "the way back from a footnote is no address");
    }
  },
  "many GES-04": async () => {
    const p = await open("playground");
    await p.page.evaluate(() => {
      window.__long = 0;
      new PerformanceObserver((l) => l.getEntries().forEach((e) => (window.__long = Math.max(window.__long, e.duration)))).observe({ entryTypes: ["longtask"] });
    });
    await p.say("many");
    await p.ended(1);
    const head = await p.turns.first().getByRole("button").first().innerText();
    assert(head.includes("+199"), `1 icon and +199 (${head})`);
    const worst = await p.page.evaluate(() => window.__long);
    console.log(`      longest block of the page during 200 steps: ${Math.round(worst)} ms (development build)`);
    assert(worst < 500, `stays responsive (${worst})`);
  },
  "live GES-06 GES-10 GES-13 ALL-11": async () => {
    const p = await open("playground");
    await p.say("hello");
    await until(async () => /I look/.test(await p.page.locator('[data-step="think"]').innerText()), "the thought grows on screen");
    await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    await until(async () => (await p.text()).includes("written while"), "the answer grows");
    await p.shot("04c-answer-growing");
    await p.page.reload();
    await until(async () => (await p.text()).includes("Here is the answer"), "after a reload its beginning is there", 1500);
    same(await p.page.locator('section[data-status="running"]').count(), 1, "still running");
    const top = () => p.page.locator("section[data-turn] p", { hasText: "Here is" }).evaluate((e) => e.getBoundingClientRect().height);
    await until(async () => (await p.text()).includes("stopped growing."), "complete");
    const before = await top();
    await p.ended(1);
    same(await top(), before, "the stored text takes over without a jump");
    same(await p.page.locator("section[data-turn] p", { hasText: "Here is" }).count(), 1, "and not twice");
  },
  "folding GES-11": async () => {
    const p = await open("playground");
    await p.say("hello");
    await p.ended(1);
    await p.say("hello again");
    await p.ended(2);
    same(await p.page.locator("[data-step]").count(), 0, "both folded by themselves");
    await p.turns.nth(0).getByRole("button").first().click();
    same([await p.turns.nth(0).locator("[data-step]").count(), await p.turns.nth(1).locator("[data-step]").count()], [2, 0], "each on its own");
    if (onlyDev("what is being read stays in place when the turn ends")) return;
    await dev("put", { chat: "playground", key: "turn:R", event: { kind: "turn", status: "running" }, turn: "R" });
    for (let i = 0; i < 40; i++) await dev("put", { chat: "playground", key: `r${i}`, event: { kind: "thinking", text: `Thought ${i}` }, turn: "R" });
    await until(async () => (await p.text()).includes("Thought 39"), "chain is there");
    await p.page.locator("[data-scroller]").evaluate((e) => e.scrollBy(0, -400));
    await sleep(150);
    const line = p.page.locator("[data-step]", { hasText: "Thought 20" });
    const y = (await line.boundingBox()).y;
    await dev("put", { chat: "playground", key: "turn:R", event: { kind: "turn", status: "ended", ended_at: new Date().toISOString(), reason: "completed" } });
    await p.ended(3);
    same((await line.boundingBox())?.y, y, "what is being read stays in place when the turn ends");
  },
  "follow GES-15": async () => {
    const p = await open("long");
    const box = p.page.locator("[data-scroller]");
    const gap = () => box.evaluate((e) => Math.round(e.scrollHeight - e.clientHeight - e.scrollTop));
    await until(async () => (await gap()) <= 1, "opens at the end");
    const q = server.real && (await open("long"));
    const put = async (n) => {
      if (!q) return dev("put", { chat: "long", key: `n${n}`, event: { kind: "message", role: "assistant", text: `New ${n}` } });
      await q.say("short"); // from a second page, so that this one only watches
      await until(async () => (await q.page.getByText("A short answer.", { exact: true }).count()) === n, `answer ${n}`, 20000);
    };
    await put(1);
    await until(async () => (await p.text()).includes(server.real ? "A short answer." : "New 1"), "arrives");
    await until(async () => (await gap()) <= 1, "follows");
    await box.evaluate((e) => e.scrollBy(0, -600));
    await until(async () => (await p.btn(T.toEnd).count()) === 1, "the button is there");
    const y = await box.evaluate((e) => e.scrollTop);
    for (const n of [2, 3, 4]) await put(n);
    const label = T.toEndNew.replace("{count}", "3");
    await p.btn(label).waitFor();
    same(await box.evaluate((e) => e.scrollTop), y, "stands still while reading");
    await p.shot("05i-to-the-end");
    const covered = await p.btn(label).evaluate((e) => {
      const a = e.getBoundingClientRect();
      return [...document.querySelectorAll("main button, main a, main textarea, main article")].filter((x) => {
        const b = x.getBoundingClientRect();
        const box = x.closest("[data-scroller]")?.getBoundingClientRect();
        const bottom = Math.min(b.bottom, box?.bottom ?? Infinity);
        return x !== e && b.width && b.left < a.right && b.right > a.left && b.top < a.bottom - 1 && bottom > a.top + 1;
      }).length;
    });
    same(covered, 0, "the button covers no button, no field and no message");
    await p.btn(label).click();
    await until(async () => (await gap()) <= 1, "back at the end");
  },
  "one's own message is in sight GES-15 SEN-01": async () => {
    const p = await open("playground");
    for (const n of [1, 2, 3, 4, 5, 6]) {
      await p.say(`hello ${n}`);
      await p.ended(n);
    }
    const box = p.page.locator("[data-scroller]");
    const gap = () => box.evaluate((e) => Math.round(e.scrollHeight - e.clientHeight - e.scrollTop));
    /** All of it between the edges of the conversation. */
    const inSight = (l) => l.evaluate((e) => {
      const [a, b] = [e.getBoundingClientRect(), e.closest("[data-scroller]").getBoundingClientRect()];
      return a.top >= b.top - 1 && a.bottom <= b.bottom + 1;
    });
    const mine = (text) => p.page.locator("article", { hasText: text }).last();
    const up = async () => {
      await box.evaluate((e) => e.scrollBy(0, -250));
      await p.page.getByRole("button", { name: new RegExp(`^${T.toEnd}`) }).waitFor();
    };
    await up();
    await p.say("short, from further up");
    await until(() => inSight(mine("short, from further up")), "sent from further up, it is in sight", 2_000);
    await p.ended(7);
    await until(async () => (await gap()) <= 1, "and its answer is followed");

    // The lowest that has steps: a short answer of the real agent has none.
    const head = p.page.locator("section[data-turn]").filter({ has: p.page.locator("button[aria-expanded]") }).last().getByRole("button").first();
    const y = (await head.boundingBox()).y;
    await head.click();
    await sleep(300);
    same(Math.round((await head.boundingBox()).y), Math.round(y), "opened at the end, the row stays under the finger");
    await p.say("short, after opening");
    await until(() => inSight(mine("short, after opening")), "sent after opening the lowest steps, it is in sight", 2_000);
    await p.ended(8);

    await up();
    await dev("down", { on: true });
    await p.say("short, without a net");
    const retry = p.page.locator("article", { hasText: "short, without a net" }).locator("xpath=..").getByRole("button", { name: T.message.retry, exact: true });
    await retry.waitFor({ timeout: 60_000 });
    await until(() => inSight(retry), "that it did not go out is in sight, with its button", 2_000);
    await p.shot("05y-not-sent-in-sight");
    await dev("down", { on: false });
    await until(async () => !(await p.page.locator('[data-link="lost"]').count()), "connected again", 30_000);
    await up();
    await retry.evaluate((e) => e.click()); // where it is, without scrolling there
    await until(() => inSight(mine("short, without a net")), "tried again, it is in sight", 2_000);
    await p.ended(9);
  },
  "going back in a very long chat GES-15 GES-03": async () => {
    const p = await open("very-long");
    const box = p.page.locator("[data-scroller]");
    const first = p.page.getByText("Question 1", { exact: true });
    // Notes every movement of what is read that the reader did not cause.
    await box.evaluate((e) => {
      window.jumps = [];
      let seen = null;
      const look = () => {
        const mid = e.getBoundingClientRect().top + e.clientHeight / 2;
        if (seen?.el.isConnected && !window.moving) {
          const now = seen.el.getBoundingClientRect().top;
          if (Math.abs(now - seen.top) > 1) window.jumps.push([Math.round(now - seen.top), Math.round(e.scrollTop), e.scrollHeight, e.clientHeight].join("/"));
        }
        const el = [...e.querySelectorAll("section[data-turn]")].find((x) => x.getBoundingClientRect().bottom > mid) ?? null;
        seen = window.moving ? null : el && { el, top: el.getBoundingClientRect().top };
        next();
      };
      // After the frame: what was painted, with every correction made before it.
      const next = () => requestAnimationFrame(() => setTimeout(look));
      look();
    });
    const start = Date.now();
    let steps = 0;
    for (; steps < 400 && !(await first.count()); steps++) {
      await box.evaluate((e) => new Promise((done) => {
        window.moving = true;
        e.scrollTop = Math.max(1, e.scrollTop - 2500);
        requestAnimationFrame(() => requestAnimationFrame(() => ((window.moving = false), done())));
      }));
      await sleep(60);
    }
    const ms = Date.now() - start;
    await sleep(500);
    same(await first.count(), 1, `the first message is reached by scrolling alone (${steps} steps)`);
    same(await p.page.evaluate(() => window.jumps), [], "what is read never moves by itself");
    console.log(`      back to the first of 3,750 entries by scrolling: ${ms} ms, ${steps} steps (development build)`);
    assert(!/\d/.test(await p.page.getByRole("button", { name: new RegExp(`^${T.toEnd}`) }).innerText()), "what is older is not called new");
    const typing = Date.now();
    await p.field.pressSequentially("twenty one characters");
    console.log(`      21 letters with all of it loaded: ${Date.now() - typing} ms`);
  },
  "drafts of two tabs EIN-01": async () => {
    const p = await open("playground");
    await p.page.locator('input[type="file"]').setInputFiles([{ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("x") }]);
    await until(async () => (await p.text()).includes("notes.txt"), "attached");
    await p.field.fill("typed in the first tab");
    await until(async () => p.btn(T.composer.send).isEnabled(), "uploaded");
    await p.page.reload();
    await until(async () => (await p.field.inputValue()) === "typed in the first tab", "the text survives a reload");
    await until(async () => p.btn(T.composer.remove.replace("{name}", "notes.txt")).isVisible(), "and so does the file");
    const q = await open("playground");
    const offer = q.page.locator('[data-region="other-draft"]');
    await offer.waitFor();
    same(await q.field.inputValue(), "", "an open tab's draft is offered, not taken");
    await q.shot("02d-other-draft");
    await q.btn(T.draft.take).click();
    await until(async () => (await q.field.inputValue()) === "typed in the first tab", "taken");
    await until(async () => (await p.field.inputValue()) === "", "it does not stand in both");
    await q.btn(T.composer.send).click();
    await q.ended(1);
    same(userEntries(await q.look())[0].event.attachments.map((a) => a.name), ["notes.txt"], "the file went with it");
    await p.field.fill("left behind");
    await sleep(100);
    await p.page.close();
    await q.page.reload();
    await until(async () => (await q.field.inputValue()) === "left behind", "of a tab that is gone it comes back by itself");
  },
  "refused late SEN-03": async () => {
    const p = await open("playground");
    await dev("fill");
    const words = "a long and precious thought";
    await p.say(words);
    await until(async () => (await p.phase(words)) === "failed", "refused after it had stood there for a moment: it is back");
    await sleep(1500);
    same([await p.phase(words), await p.messages()], ["failed", 1], "and it stays, once");
    assert((await p.text()).includes(T.reason.chats_busy), "with the reason");
    await p.shot("05x-refused-late");
    await p.page.reload();
    await p.field.waitFor();
    await until(async () => (await p.page.locator("article", { hasText: words }).count()) === 1, "also after a reload");
  },
  "stop repeated by the browser EIN-03 EIN-04": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    await p.say("waits and is precious");
    await until(async () => (await p.phase("waits and is precious")) === "queued", "waits");
    // The first one is carried out, its connection breaks, and every repetition is refused.
    await dev("fault", { match: "POST /cancel", dropAnswer: true });
    await dev("fault", { match: "POST /cancel", status: 429, times: 2 });
    await p.btn(T.composer.stop).first().click();
    await p.ended(1);
    await until(async () => (await p.field.inputValue()) === "waits and is precious", "the text comes back into the field", 20000);
    same(await p.page.locator("article", { hasText: "waits and is precious" }).count(), 0, "and stands nowhere else");
  },
  "all places taken SEN-03": async () => {
    const p = await open("playground");
    const { count, called } = await dev("fill");
    await p.say("one more");
    const note = p.page.locator('[data-region="busy"]');
    await note.waitFor();
    assert((await note.innerText()).includes(String(count)), "says how many can work at once");
    const chats = note.getByRole("listitem").getByRole("button");
    same(await chats.count(), count, "and which ones do");
    const names = await chats.allInnerTexts();
    for (const name of called) assert(names.some((x) => x.includes(name)), `by the name of the chat, "${name}" (${names.join(" | ")})`);
    assert((await p.text()).includes(T.reason.chats_busy), "the message says why it did not go out");
    await p.hears(T.message.notSent, "after a refusal");
    if (PHONE) {
      // The keyboard is open: the message that did not go out stays in sight beside the list.
      await p.page.setViewportSize({ width: 390, height: 480 });
      await sleep(300);
      await p.shot("05w-all-places-taken-keyboard");
      const [thread, list] = await Promise.all([p.page.locator("[data-scroller]"), note].map((l) => l.boundingBox()));
      const said = await p.page.getByText(T.reason.chats_busy).boundingBox();
      assert(said.y >= thread.y - 1 && said.y + said.height <= thread.y + thread.height + 1, `why it did not go out is in sight (${Math.round(said.y)} in ${Math.round(thread.y)} to ${Math.round(thread.y + thread.height)})`);
      assert(list.y >= thread.y + thread.height - 1, "and the list does not lie over it");
      await p.page.setViewportSize({ width: 390, height: 844 });
    }
    await p.shot("05w-all-places-taken");
    const was = p.page.url();
    await chats.first().click();
    await until(async () => p.page.url() !== was, "one tap leads to one of them");
    await p.runs();
  },
  "plan mode not taken on SEN-05": async () => {
    if (server.real) throw new NotThere("the real agent always confirms plan mode");
    const p = await open("playground");
    await p.say("planless");
    await until(async () => (await p.phase("planless")) === "broken", "says so at the message");
    const words = () => p.page.locator("article").innerText();
    assert((await words()).includes(T.message.lost) && (await words()).includes(T.code.mode_not_set), `the agent did not get it, and why (${await words()})`);
    assert(await p.btn(T.message.retry).isEnabled(), "it can be sent again");
    await p.shot("05y-plan-mode-not-taken-on");
    await p.btn(M.chat.error.planOff).click();
    await until(async () => (await words()).includes(M.chat.error.planIsOff), "or plan mode is switched off, by a tap");
  },
  "title ALL-05": async () => {
    const p = await open("empty");
    const title = () => p.page.getByRole("heading", { level: 1 }).innerText();
    same(await title(), T.newChat, "a new chat has the translated word");
    await p.say("short lines name the chat");
    await until(async () => (await title()) === "short lines name the chat", "then it is called like what it is about");
    await p.ended(1);
    await p.say("short and something else");
    await p.ended(2);
    same(await title(), "short lines name the chat", "a later message does not rename it");
    await dev("rename", { chat: "empty", title: "Given by a person" });
    await until(async () => (await title()) === "Given by a person", "a name given elsewhere arrives by itself");
    await p.shot("18-title");
  },
  "files read along with a message EIN-01": async () => {
    const p = await open("playground");
    await dev("files");
    const said = "short: @docs/limits.md and @/workspace/outside.md";
    await p.say(said);
    await p.ended(1);
    const words = T.code.file_mention;
    const line = p.page.getByText(words);
    const check = async (when) => {
      await until(async () => (await line.count()) === 1, `${when}: said once, and seen without opening anything`);
      same((await line.innerText()).replace(/\s+/g, " ").trim(), `${words}: docs/limits.md (3), outside.md (2)`, `${when}: names and numbers of lines, of a file elsewhere only its name`);
      const [message, note, turn] = await Promise.all([p.page.locator("article").first(), line, p.turns.first()].map((l) => l.boundingBox()));
      assert(note.y >= message.y + message.height - 1 && note.y + note.height <= turn.y + 1, `${when}: between the message and the answer`);
      assert(!(await p.text()).includes("secret"), `${when}: nothing of what is in them`);
    };
    await check("live");
    await p.shot("19-files-read-along");
    await p.page.reload();
    await p.turns.first().waitFor();
    await check("after a reload");
  },
  "keyboard alone ALL-12": async () => {
    const p = await open("playground");
    const keys = p.page.keyboard;
    const at = () => p.page.evaluate(() => (document.activeElement?.getAttribute("aria-label") ?? "") + (document.activeElement?.innerText ?? "") || document.activeElement?.tagName);
    /** Goes there with the Tab key only. */
    const go = async (name, key = "Shift+Tab") => {
      for (let i = 0; i < 40; i++) {
        if ((await at()).includes(name)) return;
        await keys.press(key);
      }
      throw new Error(`"${name}" cannot be reached with ${key} (now at ${await at()})`);
    };
    if (PHONE) await p.field.focus();
    await until(async () => p.field.evaluate((e) => e === document.activeElement), "the field has the focus from the start");
    await keys.type("ask me");
    await keys.press("Enter");
    await p.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
    await go("Red");
    const ring = await p.page.evaluate(() => { const c = getComputedStyle(document.activeElement); return c.outlineStyle !== "none" || c.boxShadow !== "none"; });
    assert(ring, "what has the focus is seen");
    await until(async () => p.page.evaluate(() => !document.activeElement.getAttribute("aria-disabled")), "and opens a moment after it came", 5_000);
    await keys.press("Enter");
    await p.ended(1);
    if (PHONE) await p.field.focus();
    await until(async () => p.field.evaluate((e) => e === document.activeElement), "back in the field after the answer");
    await keys.type(server.real ? "change a file" : "kinds");
    await keys.press("Enter");
    await p.ended(2);
    await go(T.files.view);
    await keys.press("Enter");
    const dialog = p.page.getByRole("dialog");
    await dialog.waitFor();
    assert(await dialog.getByRole("button", { name: M.common.close }).isVisible(), "the window has a button that closes it");
    await sleep(300);
    await p.shot("17-changes");
    await keys.press("Escape");
    await until(async () => (await dialog.count()) === 0, "Esc closes it");
    await go(T.turn.worked.split(" {")[0]);
    await keys.press("Enter");
    await until(async () => (await p.page.locator("[data-step]").count()) > 0, "the chain opens");
    await go(T.composer.placeholder, "Tab");
    await keys.type("sleep");
    await keys.press("Enter");
    await p.runs();
    await keys.press("Escape");
    await p.ended(3);
    const names = await p.page.locator("section[data-turn]").evaluateAll((l) => l.map((e) => e.getAttribute("aria-label")));
    same(new Set(names).size, names.length, "every turn has a name of its own");
  },
  "Esc EIN-03": async () => {
    const p = await open("playground");
    await p.say("todo");
    const list = p.page.locator('[data-region="todo"] button');
    await list.click();
    await p.page.keyboard.press("Escape");
    same(await list.getAttribute("aria-expanded"), "false", "closes the list first");
    same(await p.page.locator('section[data-turn][data-status="ended"]').count(), 0, "and stops nothing");
    await p.page.keyboard.press("Escape");
    await p.ended(1);
    assert((await p.text()).includes(T.turn.stopped.split("{")[0].trim()), "then it stops");
    await p.say("sleep");
    await p.runs();
    await p.field.fill("half a sentence");
    await p.page.keyboard.press("Escape");
    await until(async () => (await p.text()).includes(T.composer.escAgain), "with text in the field it only says what a second Esc does");
    await sleep(400);
    same(await p.page.locator('section[data-turn][data-status="ended"]').count(), 1, "and stops nothing");
    await p.shot("04m-esc-again");
    await p.page.keyboard.press("Escape");
    await p.ended(2);
    same(await p.field.inputValue(), "half a sentence", "the second one stops, and the text stays");
  },
  "long ALL-09 GES-01 GES-03 GES-11": async () => {
    const p = await open("long");
    await p.shot("05j-long-texts");
    assert((await p.page.evaluate(() => document.documentElement.scrollWidth - innerWidth)) <= 0, "no sideways scrolling");
    // The long chat of the real stand is a journal alone: its questions stand there as nobody's.
    const msg = server.real ? p.page.locator("[data-origin]", { hasText: "x".repeat(300) }) : p.page.locator('article[data-message="l148"]');
    const h = (await msg.boundingBox()).height;
    await p.btn(T.message.more, msg).click();
    assert((await msg.boundingBox()).height > h * 2, "show more shows it all");
    if (onlyDev("a long title, a new title, a turn of twelve seconds")) return;
    const title = p.page.getByRole("heading", { level: 1 });
    assert(!PHONE || (await title.evaluate((e) => e.scrollWidth > e.clientWidth)), "the title is cut, not wrapped");
    await dev("state", { chat: "long", state: { title: "Renamed elsewhere" } });
    await until(async () => (await title.innerText()) === "Renamed elsewhere", "a new name arrives by itself");
    const dur = T.duration.sec.replace("{n}", "12");
    assert((await p.text()).includes(dur), `under a minute in seconds (${dur})`);
  },
  "questions GES-16 ALL-10": async () => {
    const p = await open("playground");
    const q = await open("playground");
    await p.say("ask me");
    const card = p.page.getByRole("region", { name: M.chat.question.aria });
    await card.waitFor();
    assert((await p.page.locator('[data-region="working"]').innerText()).includes(T.composer.waiting), "no working clock while it waits for you");
    await p.shot("04d-question");
    await q.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
    const other = q.page.getByRole("region", { name: M.chat.question.aria }).getByRole("button", { name: /Blue/ });
    await dev("delay", { ms: 300 });
    await card.getByRole("button", { name: /Red/ }).click();
    await other.click();
    // Both are on their way at once: which one arrives first is the line's business.
    const late = async () => ((await q.text()).includes(T.notice.already_answered) ? "q" : (await p.text()).includes(T.notice.already_answered) ? "p" : null);
    const loser = await until(late, "the other device hears that it is answered");
    await dev("delay", { ms: 0 });
    await p.ended(1);
    assert((await p.text()).includes(`You chose ${loser === "q" ? "Red" : "Blue"}`), "the first answer counts");
    await p.say("form");
    await p.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
    const send = p.btn(M.chat.question.send);
    assert(await send.isDisabled(), "not complete yet");
    // The agent's program heads several questions by counting them, in English.
    const heading = await p.page.getByRole("region", { name: M.chat.question.aria }).innerText();
    assert(heading.startsWith(`${server.real ? 2 : 3} ${LANG === "de" ? "Fragen" : "questions"}`) && !heading.includes("Answer "), `a heading that only counts, in the person's language (${heading.slice(0, 40)})`);
    await p.btn(/On the box/).click();
    await p.btn(/Now/).click();
    await p.btn(/At night/).click();
    if (!server.real) await p.page.getByRole("textbox", { name: "Anything else?" }).fill("no");
    await p.shot("04e-question-form");
    await send.click();
    await p.ended(2);
    const given = (await p.look()).entries.filter((e) => e.event.kind === "request").at(-1).event.answer;
    same(given, server.real ? { q0: "On the box", q1: ["Now", "At night"] } : { where: "box", when: ["now", "night"], note: "no" }, "exactly what was chosen");
  },
  "agent's list, helpers, plan GES-16 GES-05": async () => {
    const p = await open("playground");
    const plan = p.btn(M.chat.mode.plan);
    await plan.click();
    await until(async () => (await plan.getAttribute("aria-pressed")) === "true", "plan mode is on");
    await plan.click();
    await until(async () => (await plan.getAttribute("aria-pressed")) === "false", "and off");
    await p.say("todo");
    const strip = p.page.locator('[data-region="todo"]');
    await until(async () => (await strip.innerText()).includes(T.todo.progress.replace("{done}", "1").replace("{total}", "3")), "1 of 3");
    await strip.getByRole("button").click();
    await sleep(100);
    await p.shot("04f-todo");
    await p.ended(1);
    await until(async () => (await strip.count()) === 0, "gone when all is done");
    await p.say("helpers");
    const step = p.page.locator('[data-step="agent"]');
    const seen = [];
    if (!server.real) await step.waitFor(); // the real one is done within a second, and its row is folded away
    for (let i = 0; i < 100 && (await p.page.locator('section[data-status="running"]').count()); i++) {
      const s = await step.getAttribute("data-status", { timeout: 200 }).catch(() => null);
      if (s && s !== seen.at(-1)) seen.push(s);
      await sleep(40);
    }
    if (server.real) {
      // The helper works on after the answer, and its end is a turn of its own.
      await p.ended(3);
      await until(async () => (await p.page.locator('section[data-turn]').nth(1).getByRole("button").first().innerText()).length > 0, "its turn is there");
      return until(async () => (await p.page.locator('[data-region="working"]').count()) === 0, "nothing works on any more");
    }
    same(seen, ["running", "done", "running", "done"], "done, then running again, then done");
  },
  "not sent SEN-01 SEN-06 SEN-09 ALL-07": async () => {
    const own = await context();
    const p = await open("weather-done", { on: own });
    await own.setOffline(true);
    await p.say(TEXTS.followUp);
    await until(async () => (await p.phase(TEXTS.followUp)) === "failed", "says not sent");
    assert((await p.text()).includes(T.message.notSent), "in words");
    assert((await p.text()).includes(M.conversation.files.view), "the history stays readable");
    await until(async () => (await p.page.locator('[data-link="lost"]').count()) === 1, "says that the connection is gone");
    await p.shot("05b-not-sent-offline");
    await own.setOffline(false);
    await until(async () => (await p.page.locator('[data-link="back"]').count()) === 1, "back again", 20000);
    await sleep(3000);
    same(userEntries(await p.look()).length, 1, "nothing was sent by itself");
    await p.btn(M.common.close).click();
    await p.shot("05b-not-sent");
    await p.page.close();
    const again = await open("weather-done", { on: own });
    same(await again.phase(TEXTS.followUp), "failed", "still there after closing the app");
    await again.btn(T.message.retry).click();
    await again.ended(2);
    const l = await again.look();
    same([userEntries(l).length, l.received.length], [2, server.real ? 2 : 1], "exactly one arrived"); // the real agent was asked the first one too
    await own.close();
  },
  "answer lost SEN-02": async () => {
    const p = await open("playground");
    await dev("fault", { match: "POST /messages", dropAnswer: true });
    await dev("fault", { match: "GET /messages", status: 503 });
    await p.say("only once");
    const seen = new Set();
    for (let i = 0; i < 20; i++) {
      seen.add(await p.phase("only once"));
      await sleep(30);
    }
    assert(!seen.has("failed"), "never says 'not sent'");
    await p.ended(1);
    const l = await p.look();
    same([userEntries(l).length, l.received.length, turnEntries(l).length, await p.messages()], [1, 1, 1, 1], "one entry, one turn, one bubble");
  },
  "not confirmed SEN-02": async () => {
    const p = await open("playground");
    await dev("down", { on: true });
    await p.say("did it arrive?");
    same(await p.phase("did it arrive"), "sending", "sending first");
    await until(async () => (await p.phase("did it arrive")) === "unconfirmed", "then: not confirmed", 12000);
    assert((await p.btn(T.message.discard).count()) === 0, "no discarding before it is clear");
    await p.shot("05k-not-confirmed");
    await dev("down", { on: false });
    await until(async () => (await p.phase("did it arrive")) === "failed", "the server does not know it: not sent", 25000);
    for (let i = 0; i < 3; i++) await p.btn(T.message.retry).click({ timeout: 300 }).catch(() => {});
    await p.ended(1);
    same(userEntries(await p.look()).length, 1, "three taps, one entry");
  },
  "refused SEN-03 ALL-08": async () => {
    const p = await open("playground");
    await p.say("x".repeat(20_001));
    await until(async () => (await p.text()).includes(T.reason.too_long), "too long is said");
    assert((await p.btn(T.message.retry).count()) === 0, "trying again would not help");
    await p.shot("05l-too-long");
    await p.btn(T.message.edit).click();
    same((await p.field.inputValue()).length, 20_001, "back in the field");
    await p.field.fill("");
    for (const [status, reason, word] of [[403, null, T.reason.not_allowed], [401, null, T.reason.signed_out], [422, "install_blocked", T.reason.install_blocked]]) {
      await dev("fault", { match: "POST /messages", status, reason });
      await p.say(`refused ${status}`);
      await until(async () => (await p.page.locator("article").last().innerText()).includes(word), `reason for ${status}`);
      if (status === 401) assert((await p.page.locator("article").last().getByRole("link", { name: T.message.signIn }).getAttribute("href")).startsWith("/login?next="), "signed out: a way to sign in, and back");
    }
    await until(async () => (await p.page.locator('[data-link="signed_out"]').count()) === 0, "the server answered since: not called signed out any more");
    await until(async () => (await p.page.locator("article").getByRole("link", { name: T.message.signIn }).count()) === 0, "and the message can be tried again");
    await p.shot("05m-refused");
    same(userEntries(await p.look()).length, 0, "none arrived");
  },
  "agent never got it SEN-04 SEN-07": async () => {
    const p = await open("playground");
    const q = await open("playground");
    await dev("agent", { chat: "playground", alive: false });
    await p.say("anybody there?");
    await until(async () => (await p.phase("anybody there")) === "accepted", "no 'not sent'");
    await p.shot("05n-accepted");
    // The server can only tell once the agent is back, and when it is asked.
    await dev("agent", { chat: "playground", alive: true });
    for (const x of [p, q]) await until(async () => (await x.phase("anybody there")) === "lost", "both devices see that the agent did not get it", server.real ? 90000 : 30000); // the real one waits a minute first
    await p.shot("05o-agent-did-not-get-it");
    await dev("delay", { ms: 500 });
    await Promise.all([p.btn(T.message.retry).click(), q.btn(T.message.retry).click()]);
    await p.shot("05r-trying-again");
    await dev("delay", { ms: 0 });
    await p.ended(1);
    const l = await p.look();
    same([userEntries(l).length, l.received.length, await p.messages()], [1, 1, 1], "one bubble, one delivery from two devices");
  },
  "answer broke SEN-05": async () => {
    const p = await open("playground");
    await p.say("fail please");
    await p.ended(1);
    await until(async () => (await p.phase("fail please")) === "broken", "says so at the message");
    const words = await p.page.locator("article").innerText();
    assert(words.includes(T.message.broken) && words.includes(server.real ? T.code.provider_error : T.code.model_unreachable), `with the reason in words (${words})`);
    await p.hears(T.message.broken, "after an answer that broke off");
    await p.shot("05p-answer-interrupted");
    await p.turns.first().getByRole("button").first().click();
    same(await p.page.locator("[data-step]").count(), server.real ? 3 : 2, "the steps already done are there"); // the real one writes the error down too
    await p.btn(T.message.retry).click();
    await p.ended(2);
    const l = await p.look();
    same([userEntries(l).length, server.real ? 2 : l.sent[0][1].attempt, await p.messages()], [1, 2, 1], "the same message, second attempt");
    same(await p.phase("fail please"), "sent", "no complaint any more");
    await p.say("fail once more");
    await p.ended(3);
    await p.btn(T.message.dismiss).click();
    assert(!(await p.page.locator("article").last().innerText()).includes(T.message.broken), "the hint can be closed");
  },
  "order and undo SEN-10 SEN-11": async () => {
    const own = await context();
    const p = await open("playground", { on: own });
    await dev("fault", { match: "POST /messages", status: 429 });
    await p.say("first one");
    await until(async () => (await p.phase("first one")) === "failed", "refused");
    await p.say("second one");
    await p.ended(1);
    const order = () => p.page.locator("article").evaluateAll((l) => l.map((e) => (e.innerText.includes("first one") ? 1 : 2)));
    same(await order(), [1, 2], "stands where it was sent");
    await p.btn(T.message.discard).click();
    await p.shot("05q-discarded-undo");
    same(await order(), [2], "gone");
    await p.btn(T.message.undo).click();
    same(await order(), [1, 2], "back");
    await p.btn(T.message.retry).click();
    await p.ended(2);
    same(await order(), [2, 1], "moves to where the agent got it");
    await own.close();
  },
  "dead zone FUN-01 FUN-02 FUN-03 FUN-04 GES-10 ALL-07": async () => {
    const p = await open("weather-running");
    await dev("down", { on: true });
    await p.page.locator('[data-link="lost"]').waitFor();
    const strip = await p.page.locator('[data-link="lost"]').innerText();
    assert(new RegExp(`^${T.link.lost.replace("{time}", "\\d\\d:\\d\\d")}$`).test(strip.trim()), `says as of when, claims nothing more (${strip})`);
    same(await p.page.locator('[data-region="working"]').count(), 0, "no clock runs");
    const y = await p.page.locator("article").first().boundingBox();
    assert(y.y > 40, "covers nothing");
    same(await p.page.locator("[data-status=running] .ui-spin").count(), 0, "nothing spins without a connection");
    await p.shot("13a-no-connection");
    if (server.real) {
      // The agent goes on while nobody here can hear it.
      await dev("finish");
      await sleep(4000);
      assert(!(await p.text()).includes(TEXTS.answer.slice(0, 30)), "nothing of it is here yet");
      await dev("down", { on: false });
      await p.page.locator('[data-link="back"]').waitFor({ timeout: 25000 });
      assert((await p.page.getByRole("separator").innerText()).includes("1"), "one new entry, the finished step is not one");
      assert((await p.text()).includes(TEXTS.answer.slice(0, 30)), "the answer is there");
      await p.ended(1);
      return;
    }
    const step = (key, event) => dev("put", { chat: "weather-running", key, event, turn: "weather" });
    const now = () => new Date().toISOString();
    const running = (await p.look()).entries.find((e) => e.event.title === "$ npm run build").event;
    await step("9", { ...running, status: "done", result: "✓ built in 8.4s", ended_at: now() });
    for (let i = 0; i < 5; i++) await step(`away${i}`, { kind: "thinking", text: `While you were away ${i}` });
    await step("away-answer", { kind: "message", role: "assistant", text: "Everything is done." });
    await dev("down", { on: false });
    await p.page.locator('[data-link="back"]').waitFor({ timeout: 25000 });
    assert((await p.text()).includes(T.link.backNew), "everything is there; no 'nothing missed' beside new entries");
    const sep = p.page.getByRole("separator");
    assert((await sep.innerText()).includes("6"), "six new entries, the finished step is not one of them");
    const next = await sep.evaluate((e) => e.closest("li").nextElementSibling.innerText);
    assert(next.includes("away 0"), "the line stands before the first new one");
    same(await p.page.locator('[data-step="command"]').last().getAttribute("data-status"), "done", "the old step got its result");
    await p.page.locator("[data-scroller]").evaluate((e) => e.scrollBy(0, -200));
    await p.shot("13b-reconnected-in-chain");
    await p.btn(M.common.close).click();
    same([await sep.count(), await p.page.locator("[data-link]").count()], [0, 0], "closing takes strip and line away");
  },
  "dead zone, turn ended FUN-01 FUN-02": async () => {
    const p = await open("weather-running");
    await dev("down", { on: true });
    await p.page.locator('[data-link="lost"]').waitFor();
    if (server.real) {
      await dev("finish");
      await sleep(4000);
    } else {
      const done = await (await fetch(`${DEV}/__dev/look`, { method: "POST", body: JSON.stringify({ chat: "weather-done" }) })).json();
      const now = new Date().toISOString();
      const at = "weather";
      const answer = done.entries.find((e) => e.event.kind === "message" && e.event.role === "assistant").event;
      await dev("put", { chat: "weather-running", key: "10", event: { ...answer, ts: now }, turn: at });
      const turn = turnEntries(await p.look())[0].event;
      await dev("put", { chat: "weather-running", key: "turn:weather", event: { ...turn, status: "ended", ended_at: now, reason: "completed" } });
    }
    await dev("down", { on: false });
    await p.page.locator('[data-link="back"]').waitFor({ timeout: 25000 });
    assert(/\b1\b/.test(await p.page.getByRole("separator").innerText()), "one new entry");
    await p.shot("13-reconnected");
  },
  "short hiccup FUN-01": async () => {
    const p = await open("weather-done");
    await dev("down", { on: true });
    await sleep(400);
    await dev("down", { on: false });
    let strips = 0;
    for (let i = 0; i < 60; i++) {
      strips += await p.page.locator("[data-link]").count();
      await sleep(50);
    }
    same(strips, 0, "no word about it");
  },
  "loading and empty ALL-04 ALL-05 ALL-08": async () => {
    await dev("delay", { ms: 1500 });
    const p = await open("weather-done", { wait: false });
    await p.page.getByRole("status", { name: T.loading }).waitFor();
    await p.shot("01-loading");
    await dev("delay", { ms: 0 });
    await p.page.locator("article").first().waitFor();
    if (server.real) {
      // The real reader puts a line it cannot read at the moment of reading, not
      // where it stood: only one that is the last is in its place.
      const last = await open("gap-at-the-end");
      await until(async () => (await last.page.locator("[data-scroller]").innerText()).trim().endsWith(T.gap.line_unreadable), "a gap at the very end stands at the end");
      await last.shot("02d-gap-at-the-end");
    } else {
      const g = await open("gaps", { wait: false });
      await until(async () => (await g.text()).includes(T.gap.incomplete), "says once that something is missing");
      await g.shot("02c-something-missing");
      await g.btn(M.common.close).click();
      await g.page.reload();
      await g.field.waitFor();
      await sleep(500);
      assert(!(await g.text()).includes(T.gap.incomplete), "read once, not said again");
      await dev("put", { chat: "gaps", key: "m", event: { kind: "message", role: "assistant", text: "Before the gap." } });
      await dev("put", { chat: "gaps", key: "gap:1", event: { kind: "gap", reason: "not_written", lost: null } });
      await until(async () => (await g.page.locator("[data-scroller]").innerText()).trim().endsWith(T.gap.not_written), "a gap at the very end stands at the end");
      await g.shot("02d-gap-at-the-end");
    }
    const e = await open("empty");
    same(await e.page.getByRole("heading", { level: 1 }).innerText(), T.newChat, "a chat without a title has the translated word");
    await until(async () => (await e.text()).includes(T.empty), "one sentence for an empty chat");
    await e.shot("02-empty");
    await dev("down", { on: true });
    const f = await open("weather-done", { wait: false });
    await until(async () => (await f.text()).includes(T.loadFailed), "says that it could not load");
    await f.shot("01a-load-failed");
    await dev("down", { on: false });
    await f.btn(T.retryNow).click();
    await f.page.locator("article").first().waitFor();
  },
  "two devices ALL-10": async () => {
    const other = await context();
    const p = await open("playground");
    const q = await open("playground", { on: other });
    await p.say("hello from one");
    await until(async () => (await q.text()).includes("hello from one"), "the other device has it without a reload");
    await Promise.all([p.ended(1), q.ended(1)]);
    const part = async (x) => (await x.text()).split(T.composer.placeholder)[0];
    same(await part(q), await part(p), "same picture");
    await other.close();
  },
  "stop with two devices EIN-03 ALL-10": async () => {
    const other = await context();
    const p = await open("playground");
    const q = await open("playground", { on: other });
    await p.say("sleep");
    await p.runs();
    await q.runs();
    await p.say("mine, from one");
    await q.say("yours, from two");
    for (const x of [p, q]) await until(async () => (await x.page.locator('article[data-phase="queued"]').count()) === 2, "both wait, on both");
    await p.btn(T.composer.stop).click();
    await p.ended(1);
    await until(async () => (await p.field.inputValue()) === "mine, from one", "what was written here is back in the field here");
    await until(async () => (await q.phase("yours, from two")) === "lost", "what was written there stays there, as not sent");
    assert((await q.text()).includes(T.message.stoppedBefore), "and says why");
    same(await q.field.inputValue(), "", "nothing jumps into the other field");
    same([await p.messages(), await q.messages()], [2, 2], "it stands once on each, and nothing stands twice");
    await q.shot("05x-stopped-on-another-device");
    await q.btn(T.message.retry).click();
    await q.ended(2);
    const sent = userEntries(await p.look()).map((e) => e.event.text);
    same(sent, ["sleep", "yours, from two"], "sent again it runs, once");
    await other.close();
  },
  "written right after a stop EIN-03": async () => {
    /** An empty chat for every scene. */
    const fresh = async () => (await dev("reset"), open("playground"));
    const stopped = async (p) => {
      await p.say("sleep");
      await p.runs();
      await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    };
    const runsAfter = async (p, text, how) => {
      await p.ended(2);
      same(turnEntries(await p.look()).map((e) => e.event.reason), ["cancelled", "completed"], `${how}: the stopped one is stopped, and what was written after it runs`);
      same([await p.phase(text), await p.messages(), await p.field.inputValue()], ["sent", 2, ""], `${how}: it stands there once, as sent`);
    };
    for (const n of [1, 2, 3, 4]) {
      const p = await fresh();
      await stopped(p);
      await p.btn(T.composer.stop).click();
      await sleep(100);
      await p.say(`short, at once ${n}`);
      await runsAfter(p, `short, at once ${n}`, "at once");
      await p.page.close();
    }
    const slow = await fresh();
    await stopped(slow);
    await dev(server.real ? "stopFails" : "slowStop", { on: true });
    await slow.btn(T.composer.stop).click();
    await sleep(2_000);
    await slow.say("short, while it stops");
    await slow.shot("13f-written-while-it-stops");
    await runsAfter(slow, "short, while it stops", "2 s later, the agent slow to stop");
    await dev(server.real ? "stopFails" : "slowStop", { on: false });

    const late = await fresh();
    await stopped(late);
    await dev("down", { on: true });
    await late.btn(T.composer.stop).click();
    await until(async () => (await late.text()).includes(T.composer.stopHeld), "it says that the stop goes out later");
    await late.page.reload().catch(() => {});
    await dev("down", { on: false });
    await late.page.reload();
    await late.ended(1);
    same(turnEntries(await late.look())[0].event.reason, "cancelled", "a stop without a connection goes out also after a reload");
    await stopped(late);
    await dev("down", { on: true });
    await late.btn(T.composer.stop).click();
    await until(async () => (await late.text()).includes(T.composer.stopHeld), "the next one waits as well");
    await late.field.fill("short, before it is out");
    await dev("down", { on: false });
    await late.page.keyboard.press("Enter");
    await late.ended(3);
    same(turnEntries(await late.look()).map((e) => e.event.reason), ["cancelled", "cancelled", "completed"], "written before the late stop was out: it runs");
  },
  "a stop faster than the message EIN-03 SEN-05": async () => {
    for (const file of [true, false]) {
      await dev("reset");
      const p = await open("playground");
      await p.say("sleep");
      await p.runs();
      await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
      if (file) {
        await p.page.locator('input[type="file"]').setInputFiles({ name: "note.txt", mimeType: "text/plain", buffer: Buffer.from("a note") });
        await until(async () => (await p.text()).includes("note.txt"), "the file is there");
        await p.field.fill("x");
        await until(() => p.btn(T.composer.send).isEnabled(), "and uploaded");
      }
      // The message itself is on a slow line; everything else gets through.
      await p.page.route(/\/messages$/, async (r) => (r.request().method() === "POST" && (await sleep(4_000)), r.continue().catch(() => {})));
      await p.say("short, still on its way");
      await sleep(300);
      await p.btn(T.composer.stop).first().click();
      await p.ended(1);
      await until(async () => (await p.field.inputValue()) === "short, still on its way", "its words are back in the field, by themselves", 15_000);
      if (file) assert((await p.text()).includes("note.txt"), "and its file");
      assert(!(await p.text()).includes(M.conversation.origin.other), "nobody is said to be unknown");
      await p.shot(`13g-stop-faster-than-the-message${file ? "-file" : ""}`);
      await sleep(5_000); // its request comes to its end
      same([await p.field.inputValue(), await p.messages()], ["short, still on its way", 1], "and it stays there, once");
      await p.page.unroute(/\/messages$/);
      await p.btn(T.composer.send).click();
      await p.ended(2);
      const sent = (await p.look()).entries.map((e) => e.event).filter((e) => e.kind === "message" && e.role === "user").at(-1);
      same([sent.text, sent.attachments?.length ?? 0], ["short, still on its way", file ? 1 : 0], "sent again it is all there");
      await p.page.close();
    }
  },
  "what a real model does differently GES-05 EIN-06": async () => {
    if (server.real) throw new NotThere("its answers are put there one by one");
    const p = await open("playground");
    await p.say("the big file");
    const row = p.page.locator('[data-step][data-status="running"]');
    await until(async () => (await row.count()) === 1 && (await row.innerText()).includes(T.step.writes), "it says that it writes");
    const first = await row.innerText();
    assert(first.includes("big.txt"), `and which file (${first})`);
    await until(async () => (await row.count()) && (await row.innerText()) !== first, "and how much there is grows");
    await p.shot("22a-writes-a-long-file");
    await p.ended(1);
    // Folded nobody would see it.
    await p.page.locator("section[data-turn] button[aria-expanded=false]").first().click();
    await p.page.locator("[data-step]").first().waitFor();
    same(await p.page.getByText(T.step.writes, { exact: true }).count(), 0, "written, it is a step like any other");
    await dev("put", { chat: "playground", key: "lines", event: { kind: "message", role: "assistant", text: "Step 9: look\nStep 10: build\nStep 11: test" } });
    const lines = p.page.getByText("Step 9: look");
    await lines.waitFor();
    same(await lines.locator("br").count(), 2, "a line break is one");
    await p.shot("22b-line-breaks");
    await dev("state", { chat: "playground", state: { capabilities: { cancel: "yes", queue: "adapter", messageIds: true, open: true }, notOpen: { since: new Date().toISOString(), reason: "process_exit", nextTry: new Date(Date.now() + 180_000).toISOString() } } });
    await p.btn(T.notOpen.tryNow).waitFor();
    await p.shot("22c-try-now");
    await p.btn(T.notOpen.tryNow).click();
    await until(async () => !(await p.text()).includes(T.notOpen.waits.split(".")[0]), "tried, and it opens");
  },
  "a stop whose lists are not taken EIN-03": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    await p.say("short, it waits");
    await until(async () => (await p.phase("short, it waits")) === "queued", "one waits");
    await dev("fault", { match: "POST /cancel", status: 422, reason: "bad_request" });
    await p.btn(T.composer.stop).first().click();
    await p.ended(1);
    same(turnEntries(await p.look())[0].event.reason, "cancelled", "it stops all the same");
    assert((await p.text()).includes(T.notice.stopped_rest_waits), "and says what became of the rest");
    same([await p.messages(), await p.field.inputValue()], [2, ""], "what waited stays where it was");
    await p.shot("13h-stopped-the-rest-waits");
    if (!server.real) return; // the development server holds nothing back
    await until(async () => (await p.text()).includes(T.message.held), "the message itself says when it goes out", 10_000);
    await p.shot("13i-held-until-the-next-message");
    await p.say("short, go on");
    await p.ended(3);
    same([await p.phase("short, it waits"), await p.phase("short, go on")], ["sent", "sent"], "and with the next one it goes out");
  },
  "stop without a connection EIN-03": async () => {
    const p = await open("playground");
    await p.say("sleep");
    await p.runs();
    await p.page.locator('[data-step="command"][data-status="running"]').waitFor();
    await dev("down", { on: true });
    await p.btn(T.composer.stop).click();
    await until(async () => (await p.text()).includes(T.composer.stopHeld), "it says that the stop goes out later");
    await sleep(6_000);
    assert((await p.text()).includes(T.composer.stopHeld), "and keeps saying it");
    await p.shot("13e-stop-waits-for-the-connection");
    await dev("down", { on: false });
    await p.ended(1);
    same(turnEntries(await p.look())[0].event.reason, "cancelled", "with the connection it went out by itself");
    assert(!(await p.text()).includes(T.composer.stopHeld), "the word is gone");
    await p.say("short, and now?");
    await p.ended(2);
    same(turnEntries(await p.look()).map((e) => e.event.reason), ["cancelled", "completed"], "the next turn is not stopped");
  },
  "confirmed only ALL-16": async () => {
    const p = await open("weather-done");
    const word = (l) => M.common.effortLevel[l];
    const bar = async () => (await p.text()).split("\n").join(" ");
    await dev("state", { chat: "weather-done", state: { effort: { requested: "max", confirmed: "high" } } });
    await sleep(300);
    assert((await bar()).includes(word("high")) && !(await bar()).includes(word("max")), "a wish is not shown as the state");
    await dev("state", { chat: "weather-done", state: { effort: { requested: "max", confirmed: "max" } } });
    await until(async () => (await bar()).includes(word("max")), "shown once confirmed");
    await dev("state", { chat: "weather-done", state: { effort: null, model: null, context: null } });
    await until(async () => !(await bar()).includes("Opus") && !(await bar()).includes("%"), "unknown is not shown");
  },
  "what came of a question GES-11 ALL-12": async () => {
    for (const [width, pct] of PHONE ? [[390, 100], [320, 100], [390, 130], [320, 200]] : [[1440, 100], [768, 200]]) {
      await dev("reset");
      const p = await open("playground");
      await p.page.setViewportSize({ width, height: 844 });
      await p.page.evaluate((x) => (document.documentElement.style.fontSize = `${x}%`), pct);
      await p.say("ask me");
      await p.page.getByRole("region", { name: M.chat.question.aria }).waitFor();
      await p.btn(T.composer.stop).first().click();
      await p.ended(1);
      const head = p.turns.last().getByRole("button").first();
      if ((await head.getAttribute("aria-expanded")) === "false") await head.click();
      const row = p.page.locator('[data-step="ask"]');
      await row.waitFor();
      const [came, asked] = await row.evaluate((e) => [...e.querySelectorAll("[data-meta], .truncate")].map((x) => [x.hasAttribute("data-meta"), x.textContent, x.clientWidth, x.scrollWidth]).sort((a, z) => z[0] - a[0]));
      const where = `${width} px, ${pct} %`;
      assert(came[1].length > 5 && came[3] <= came[2] + 1, `${where}: what came of it stands there whole (${came})`);
      assert(asked && asked[2] > 60, `${where}: and what was asked can be read, at least its beginning (${asked})`);
      await p.shot(`06q-question-over-${width}-${pct}`);
      await p.page.close();
    }
  },
  "nothing over the edge ALL-12 ALL-13": async () => {
    if (server.real) throw new NotThere("its states are put there one by one");
    const at = (secs) => new Date(Date.now() - secs * 1000).toISOString();
    const LONG = "Donaudampfschifffahrtsgesellschaftskapitaensmuetze";
    const one = (code, reason = "error", more = {}) => [
      ["turn:e", { kind: "turn", status: "ended", trigger: "message", message: "e", reason, code, ended_at: at(1), ...more }],
      ["msg:e", { record: "mc", kind: "message", role: "user", origin: "operator", message: "e", text: "Please run the tests", attachments: [] }],
      ["tool:e", { kind: "tool", tool_kind: "execute", name: "bash", title: "$ npm test", status: "done", result: "ok", ended_at: at(1) }],
    ];
    const ask = (more) => [["turn:e", { kind: "turn", status: "running", trigger: "harness" }], ["req:e", { kind: "request", type: "question", status: "open", message: `Which folder, ${LONG}?`, ...more }]];
    const words = catalog("en").conversation;
    const broken = Object.keys(words.code).map((code) => [`broken by ${code}`, { put: one(code) }]);
    const local = (phase, more = {}) => ({ outbox: { messageId: "00000000-0000-4000-8000-000000000001", text: "Please run the tests", attachments: [], after: null, createdAt: Date.now(), triedAt: Date.now(), phase, ...more } });
    const failed = Object.keys(words.reason).map((reason) => [`not sent, ${reason}`, local("failed", { reason })]);
    const options = [{ const: "a", title: "On this machine", description: LONG }, { const: "b", title: LONG }];
    const STATES = [
      ...broken,
      ["broken with the source's words", { put: one("nobody_knows", "error", { detail: `${LONG} said no` }) }],
      ["no answer", { put: one("empty_turn", "completed") }],
      ["another record", { put: [["msg:e", { record: "none", kind: "message", role: "user", origin: "operator", message: "e", text: LONG, differs: true, withdrawn: true, attachments: [] }]] }],
      ["somebody else's words", { put: ["task", "nudge", "handoff", "voice", "request", "other"].map((origin) => [`msg:${origin}`, { record: "mc", kind: "message", role: "user", origin, message: origin, text: `From ${origin}`, attachments: [] }]) }],
      ["waiting", { put: [["turn:e", { kind: "turn", status: "running", trigger: "harness" }]], queue: ["queued", "starting", "accepted", "lost"] }],
      ["the agent is gone", { put: one("process_exit"), queue: ["queued"] }],
      ["stopped before", { queue: ["lost"], reason: "cancelled" }],
      ["stopped, agent ended", { put: [...one(null, "cancelled"), ["n:e", { kind: "notice", code: "agent_ended_by_stop", text: "" }], ["n:f", { kind: "notice", code: "memory_cut", text: "" }]] }],
      ...["unconfirmed", "doubtful", "part", "returning", "found"].map((phase) => [`on its way: ${phase}`, local(phase, { from: "voice" })]),
      ["came back late", local("unreturned", { reason: "agent_unreachable" })],
      ...failed,
      ["a choice", { put: ask({ schema: { type: "object", properties: { c: { type: "string", oneOf: options, default: "a" }, c__other: { type: "string" } } } }) }],
      ["a form", { put: ask({ counted: true, schema: { type: "object", properties: { c: { type: "string", title: `Where, ${LONG}?`, oneOf: options }, w: { type: "array", title: "When?", items: { anyOf: options } }, t: { type: "string", title: "Anything else?" } }, required: ["c"] } }) }],
      ["a plan to approve", { put: ask({ plan_approval: true, schema: { type: "object", properties: { ok: { type: "boolean" } } } }) }],
      ["a permission", { put: [["turn:e", { kind: "turn", status: "running", trigger: "harness" }], ["req:e", { kind: "request", type: "permission", status: "open", title: `$ rm -rf ${LONG}/${LONG}`, input: { command: `rm -rf ${LONG}/${LONG}` }, choices: [] }]] }],
      ["a running chat", { chat: "weather-running" }],
      ["a finished chat, all open", { chat: "weather-done", open: true }],
      ["an empty chat", { chat: "empty" }],
      ["something is missing", { chat: "gaps" }],
      ["no connection", { chat: "weather-done", then: () => dev("down", { on: true }) }],
      ["a stop nobody confirmed", { chat: "weather-running", then: () => dev("state", { chat: "weather-running", state: { lastStop: { turn: "weather", outcome: "incomplete", at: at(1) } } }) }],
      ["paused", { chat: "weather-done", then: () => dev("state", { chat: "weather-done", state: { paused: true } }) }],
      ["only to read", { chat: "weather-done", then: () => dev("state", { chat: "weather-done", state: { canSend: false } }) }],
      ["all places taken", { chat: "playground", full: true }],
    ];
    const wrong = [];
    // `--states <words>`: only those, to look at one of them quickly.
    const only = arg("--states", "");
    const SIZES = PHONE ? [[390, [100, 150, 175, 200]], [320, [100, 150, 175, 200]]] : [[1440, [100, 200]], [768, [100, 200]]];
    for (const lang of ["en", "de"]) {
      const words = catalog(lang);
      const c = await context();
      await c.addCookies([{ name: "NEXT_LOCALE", value: lang, url: APP }]);
      const page = await c.newPage();
      await page.addInitScript(() => document.addEventListener("DOMContentLoaded", () => document.head.append(Object.assign(document.createElement("style"), { textContent: "nextjs-portal{display:none!important}" }))));
      // Under whose name this device keeps what was not sent.
      await dev("fault", { match: "POST /messages", status: 429 });
      await page.goto(`${APP}/conversation?chat=playground`);
      await page.locator("textarea").fill("whose");
      await page.getByRole("button", { name: words.conversation.composer.send, exact: true }).click();
      await page.locator('article[data-phase="failed"]').waitFor();
      const mine = await page.evaluate(() => Object.keys(localStorage).find((k) => k.startsWith("chat.outbox.")).split(".playground.")[0]);
      for (const [name, state] of STATES.filter(([n]) => n.includes(only))) {
        await dev("reset");
        await page.evaluate(() => Object.keys(localStorage).filter((k) => k.startsWith("chat.")).forEach((k) => localStorage.removeItem(k)));
        const chat = state.chat ?? "playground";
        for (const [n, [key, event]] of (state.put ?? []).entries()) await dev("put", { chat, key, event, turn: /^msg:(?!e$)/.test(key) ? null : "e", ts: at(60 - n) });
        if (state.queue) await dev("state", { chat, state: { queue: state.queue.map((s, n) => ({ messageId: `q${n}`, origin: "operator", state: s, text: `Message ${n}`, reason: state.reason ?? null, attachments: [] })) } });
        await page.goto(`${APP}/conversation?chat=${chat}`);
        const field = page.locator("textarea").or(page.locator("[data-region=paused]")).first();
        await field.waitFor();
        if (state.outbox) {
          await page.evaluate(([key, item]) => localStorage.setItem(key, JSON.stringify(item)), [`${mine}.${chat}.${state.outbox.messageId}`, state.outbox]);
          await page.reload();
          await field.waitFor();
        }
        await page.locator("article, section[data-turn], [data-region]").or(page.getByText(words.conversation.empty, { exact: true })).first().waitFor();
        await state.then?.();
        if (state.full) {
          await dev("fill");
          await page.locator("textarea").fill("one more");
          await page.getByRole("button", { name: words.conversation.composer.send, exact: true }).click();
          await page.locator('[data-region="busy"]').waitFor();
        }
        if (state.open) for (const b of await page.locator("section[data-turn] button[aria-expanded=false]").all()) await b.click().catch(() => {});
        await sleep(250);
        for (const [width, sizes] of SIZES) {
          await page.setViewportSize({ width, height: PHONE ? 844 : 900 });
          for (const pct of sizes) {
            await page.evaluate((x) => (document.documentElement.style.fontSize = `${x}%`), pct);
            await sleep(60);
            const over = await overTheEdge(page);
            if (!over.length) continue;
            wrong.push(`${lang} ${width} px ${pct} % ${name}: ${over.join(", ")}`);
            if (OUT && wrong.length <= 12) await page.screenshot({ path: join(OUT, `edge-${lang}-${width}-${pct}-${name.replace(/\W+/g, "-")}.png`) });
          }
        }
        await dev("down", { on: false });
      }
      await c.close();
    }
    if (wrong.length) console.log(wrong.map((w) => `      ${w}`).join("\n"));
    same(wrong.length, 0, "things over the edge");
  },
  "sizes, names, motion, words ALL-03 ALL-12 ALL-13 ALL-14": async () => {
    const still = await context({ reducedMotion: "reduce" });
    const wrong = [];
    // Words of the other language that this one does not have.
    const flat = (o) => Object.values(o).flatMap((v) => (typeof v === "string" ? [v] : flat(v)));
    const mine = new Set(flat(T));
    const foreign = flat(catalog(LANG === "en" ? "de" : "en").conversation).filter((s) => !s.includes("{") && s.length > 3 && !mine.has(s));
    const states = [["weather-running"], ["weather-done", async (p) => p.turns.first().getByRole("button").first().click()], ["empty"], ["playground", async (p) => {
      await dev("fault", { match: "POST /messages", status: 429 });
      await p.say("not sent");
      await until(async () => (await p.phase("not sent")) === "failed", "failed");
    }]];
    for (const [chat, prepare] of states) {
      const p = await open(chat, { on: still });
      await prepare?.(p);
      await sleep(300);
      same(await p.page.evaluate(() => document.getAnimations().filter((a) => a.playState === "running").length), 0, `${chat}: nothing moves with reduced motion`);
      const targets = await p.page.locator("main button, main a[href], main textarea").evaluateAll((l) => l.filter((e) => e.checkVisibility()).map((e) => {
        const r = e.getBoundingClientRect();
        return { name: e.getAttribute("aria-label") || e.innerText.trim(), w: Math.round(r.width), h: Math.round(r.height), disabled: e.disabled, row: "opens" in e.dataset };
      }));
      for (const x of targets) {
        if (!x.name) wrong.push(`${chat}: a control without a name`);
        if (PHONE && !x.disabled && !x.row && (x.w < 44 || x.h < 44)) wrong.push(`${chat}: "${x.name}" is ${x.w}×${x.h}`);
      }
      const names = (await p.page.locator("main [aria-label], main [title]").evaluateAll((l) => l.flatMap((e) => [e.getAttribute("aria-label"), e.getAttribute("title")]))).join("\n");
      const text = `${await p.text()}\n${names}`;
      for (const w of foreign) if (new RegExp(`(^|[^\\p{L}])${w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}($|[^\\p{L}])`, "mu").test(text)) wrong.push(`${chat}: foreign words "${w}"`);
      if (!PHONE) {
        const reached = new Set();
        await p.page.locator("body").click({ position: { x: 5, y: 300 } });
        for (let i = 0; i < 40; i++) {
          await p.page.keyboard.press("Tab");
          const f = await p.page.evaluate(() => {
            const e = document.activeElement;
            const ring = getComputedStyle(e).outlineStyle !== "none" || !!e.closest(".ui-focus-within");
            return e.closest("main") ? { name: e.getAttribute("aria-label") || e.innerText.trim(), ring } : null;
          });
          if (f) reached.add(f.name);
          if (f && !f.ring) wrong.push(`${chat}: focus on "${f.name}" is not visible`);
        }
        for (const x of targets) if (!x.disabled && !reached.has(x.name)) wrong.push(`${chat}: Tab does not reach "${x.name}"`);
      }
    }
    await still.close();
    same([...new Set(wrong)], [], "findings");
  },
};

// Does this page belong to that server? Another one can hold the port.
{
  const c = await context();
  const page = await c.newPage();
  const asked = page.waitForRequest((r) => /chat-record/.test(r.url()), { timeout: 60_000 });
  await page.goto(`${APP}/conversation?chat=whose-is-this`);
  const { origin } = new URL((await asked).url());
  await c.close();
  if (origin !== new URL(DEV).origin) {
    console.error(`${APP} talks to ${origin}, not to ${DEV}; nothing was touched`);
    await leave(2);
  }
}

let failed = 0;
if (ONLY && !Object.keys(CHECKS).some((name) => name.includes(ONLY))) {
  failed++;
  console.log(`FAIL  no path is called "${ONLY}"`);
}
for (const [name, run] of Object.entries(CHECKS)) {
  if (ONLY && !name.includes(ONLY)) continue;
  if (name in WITH_MODEL !== !!server.model) {
    console.log(`n/a   ${name}: ${server.model ? "needs a scene of the scripted model" : "needs a real model"}`);
    continue;
  }
  await dev("reset");
  ctx = await context();
  try {
    await run();
    await insideAll("at its end");
    for (const page of ctx.pages()) if (page.errors?.length) throw new Error(`page errors: ${page.errors.slice(0, 2).join(" | ")}`);
    console.log(`ok    ${name}`);
  } catch (e) {
    if (e instanceof NotThere) {
      console.log(`n/a   ${name}: ${e.message}`);
      await ctx.close();
      continue;
    }
    failed++;
    console.log(`FAIL  ${name}\n      ${e.message.split("\n").slice(0, 4).join("\n      ")}`);
    if (OUT) for (const [i, page] of ctx.pages().entries()) await page.screenshot({ path: join(OUT, `fail-${name.split(" ")[0]}-${i}.png`) }).catch(() => {});
  }
  await ctx.close();
}
if (!server.real) await dev("reset");
else {
  // Whatever the paths have seen of it: no chat may have lost its beginning.
  const { lost } = await dev("lost");
  if (lost.length) {
    failed++;
    console.log(`FAIL  the record has lost entries\n      ${lost.join("\n      ")}`);
  } else console.log("ok    the record has lost no entries");
}
await dev("save").catch(() => {}); // the tap writes its record
console.log(failed ? `${failed} failed` : "all green");
await leave(failed ? 1 : 0);
