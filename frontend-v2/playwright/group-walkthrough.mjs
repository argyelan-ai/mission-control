/**
 * Group chat — walkthrough like a human, with evidence.
 *
 * Not a unit test: this clicks what an operator clicks, and saves a
 * screenshot after every step. The purpose is proof of effect on the running
 * system — unit tests have already reported green three times for this feature
 * while it did not work live (read-only mount, missing
 * CLI command, header under the status bar).
 *
 * Usage (from frontend-v2/):  MC_JWT=<token> node playwright/group-walkthrough.mjs
 * Results:                    $MC_SHOTS (default /tmp/ui-walkthrough) + stdout
 *
 * As in `graph-visual.spec.ts`, the token comes from the environment — deliberately
 * not from a file: this repo is public, a built-in path to
 * a local `.env` would be both useless to others and revealing.
 */
import { chromium, devices } from "playwright";
import fs from "node:fs";
import path from "node:path";

const OUT = process.env.MC_SHOTS ?? "/tmp/ui-walkthrough";
const TOKEN = process.env.MC_JWT ?? "";

if (!TOKEN) {
  console.error("MC_JWT missing — without a token the page only shows the login.");
  process.exit(2);
}

fs.mkdirSync(OUT, { recursive: true });

const findings = [];
const ok = (schritt, detail) => findings.push({ ergebnis: "OK", schritt, detail });
const fehler = (schritt, detail) => findings.push({ ergebnis: "FEHLER", schritt, detail });

async function shot(page, name) {
  await page.screenshot({ path: path.join(OUT, `${name}.png`) });
}

async function api(page, pfad) {
  return page.evaluate(async (p) => {
    const r = await fetch(p, {
      headers: { Authorization: "Bearer " + localStorage.getItem("mc_auth_token") },
    });
    return r.ok ? r.json() : null;
  }, pfad);
}

async function durchgang(browser, label, deviceOpts) {
  const ctx = await browser.newContext(deviceOpts);
  const page = await ctx.newPage();
  await page.addInitScript((t) => localStorage.setItem("mc_auth_token", t), TOKEN);

  // 1. Open the sessions page — is the groups section at the top?
  await page.goto("http://localhost/sessions", { waitUntil: "domcontentloaded" });
  await page.waitForTimeout(3500);
  await shot(page, `${label}-1-liste`);

  const groups = await api(page, "/api/v1/groups");
  if (!groups?.length) {
    fehler(`${label}: Groups present`, "The API returns no group — walkthrough not possible");
    await ctx.close();
    return;
  }
  ok(`${label}: Groups present`, `${groups.length} Gruppen`);

  const sektion = await page.evaluate(() => {
    const box = document.querySelector('[role="listbox"][aria-label="Sessions"]');
    const text = box?.textContent ?? "";
    const i = text.search(/Gruppen|Groups/);
    return { gefunden: i >= 0, position: i, anfang: text.slice(0, 60) };
  });
  sektion.gefunden
    ? ok(`${label}: GROUPS section visible`, `at position ${sektion.position} of the list`)
    : fehler(`${label}: GROUPS section visible`, `not found, list starts with: ${sektion.anfang}`);

  // 2. Open a group — like a human: click it, do not jump via URL
  // `:visible` is not cosmetic here: the sidebar renders several variants
  // (rail, list, sheet) and hides the unsuitable ones via `md:` classes.
  // Without the filter the test clicks a row that a human cannot
  // see at all — and waits 30 s for an element that never becomes visible.
  const zeile = page.locator('[role="option"]:visible').first();
  if (await zeile.count()) {
    await zeile.click();
    await page.waitForTimeout(2500);
  } else {
    await page.goto(`http://localhost/sessions?group=${groups[0].id}`, { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(3000);
    fehler(`${label}: Open group by click`, "No clickable row found — opened via URL");
  }
  await shot(page, `${label}-2-raum`);

  const raum = await page.evaluate(() => {
    const view = document.querySelector('[data-testid="group-chat-view"]');
    const header = view?.firstElementChild;
    const msgs = document.querySelector('[data-testid="group-messages"]');
    return {
      raumDa: !!view,
      kopfPaddingTop: header ? getComputedStyle(header).paddingTop : null,
      seiteScrollt: document.body.scrollHeight > window.innerHeight + 2,
      verlaufScrollt: msgs ? msgs.scrollHeight > msgs.clientHeight : null,
      zielSichtbar: /Ziel|Goal/i.test(header?.textContent ?? ""),
    };
  });
  raum.raumDa ? ok(`${label}: Room opened`, "") : fehler(`${label}: Room opened`, "no group-chat-view");
  raum.zielSichtbar
    ? ok(`${label}: Goal visible in the header`, "")
    : fehler(`${label}: Goal visible in the header`, "no goal line found");
  raum.seiteScrollt
    ? fehler(`${label}: only the history scrolls`, "the whole page scrolls — header moves away")
    : ok(`${label}: only the history scrolls`, `History scrollable: ${raum.verlaufScrollt}`);
  if (label === "mobil") {
    // On the phone the page runs chromeless; the header row MUST absorb
    // the status bar itself (pt-safe-top).
    raum.kopfPaddingTop && parseFloat(raum.kopfPaddingTop) > 0
      ? ok("mobil: Kopf federt Statusleiste ab", `padding-top ${raum.kopfPaddingTop}`)
      : fehler("mobil: Kopf federt Statusleiste ab", `padding-top ${raum.kopfPaddingTop}`);
  }

  // 3. Maschinen-Auftrag: zugeklappt? aufklappbar?
  const sysZu = await page.locator('[data-testid="group-system-toggle"]').count();
  const sysOffen = await page.locator('[data-testid="group-system-body"]').count();
  if (sysZu > 0) {
    ok(`${label}: Round briefs collapsed`, `${sysZu} Aufklapper, ${sysOffen} offen`);
    await page.locator('[data-testid="group-system-toggle"]').first().click();
    await page.waitForTimeout(600);
    const jetztOffen = await page.locator('[data-testid="group-system-body"]').count();
    jetztOffen > sysOffen
      ? ok(`${label}: Task can be expanded`, "")
      : fehler(`${label}: Task can be expanded`, "Click showed nothing");
    await shot(page, `${label}-3-auftrag-offen`);
    await page.locator('[data-testid="group-system-toggle"]').first().click();
    await page.waitForTimeout(400);
  } else {
    fehler(`${label}: Round briefs collapsed`, "not a single expander in the room");
  }

  // 4. Long posts: clamped? expandable?
  const beitragZu = await page.locator('[data-testid="group-contribution-toggle"]').count();
  if (beitragZu > 0) {
    ok(`${label}: long contributions clamped`, `${beitragZu} expanders`);
    const vorher = await page.locator('[data-clamped="true"]').count();
    await page.locator('[data-testid="group-contribution-toggle"]').first().click();
    await page.waitForTimeout(600);
    const nachher = await page.locator('[data-clamped="true"]').count();
    nachher < vorher
      ? ok(`${label}: Contribution can be expanded`, `${vorher} → ${nachher} clamped`)
      : fehler(`${label}: Contribution can be expanded`, "Clamp stayed in place");
    await shot(page, `${label}-4-beitrag-offen`);
  } else {
    ok(`${label}: long contributions clamped`, "no contribution above the threshold (expected after the course change)");
  }

  // 5. Ergebnis-Dokument erreichbar?
  const ergebnisKnopf = page.locator('button[aria-label="Ergebnis"], button[aria-label="Result"]');
  if (await ergebnisKnopf.count()) {
    await ergebnisKnopf.first().click();
    await page.waitForTimeout(1800);
    const inhalt = await page.evaluate(() => document.body.innerText.length);
    ok(`${label}: Result panel opens`, `${inhalt} characters on the page`);
    await shot(page, `${label}-5-ergebnis`);
  } else {
    fehler(`${label}: Result panel opens`, "no result button found");
  }

  // 6. Composer da und benutzbar?
  const feld = page.locator('textarea').first();
  if (await feld.count()) {
    await feld.fill("@alle test input (will not be sent)");
    await page.waitForTimeout(400);
    const wert = await feld.inputValue();
    wert.includes("Testeingabe")
      ? ok(`${label}: Eingabefeld nimmt Text an`, "")
      : fehler(`${label}: Eingabefeld nimmt Text an`, `Wert: ${wert}`);
    await feld.fill("");
  } else {
    fehler(`${label}: Eingabefeld vorhanden`, "keine textarea gefunden");
  }

  await ctx.close();
}

const browser = await chromium.launch();
await durchgang(browser, "mobil", { ...devices["iPhone 13 Pro"] });
await durchgang(browser, "desktop", { viewport: { width: 1440, height: 900 } });
await browser.close();

console.log("\n=== UI-DURCHGANG ===");
for (const f of findings) {
  console.log(`${f.ergebnis === "OK" ? "✓" : "✗"} ${f.schritt}${f.detail ? " — " + f.detail : ""}`);
}
const fehlerAnzahl = findings.filter((f) => f.ergebnis === "FEHLER").length;
console.log(`\n${findings.length - fehlerAnzahl} of ${findings.length} checks passed.`);
console.log(`Screenshots: ${OUT}`);
process.exit(fehlerAnzahl > 0 ? 1 : 0);
