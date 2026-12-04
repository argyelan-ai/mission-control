---
name: Mission Control
description: Ruhige, dunkle Operations-Konsole für eine AI-Agent-Flotte — warme Neutraltöne (leicht gelblich statt grau), ein einziger, sparsam eingesetzter Akzent in Clay (Terrakotta) für Primäraktionen, Marke und Fokus; Auswahl bleibt neutral; sonst bedeutet Farbe Status. Runde Flächen bei eckigem Raster, Mono-Instrumentenstimme.
colors:
  accent: "#DF8B70"
  accent-hover: "#E59A82"
  accent-deep: "#C6613F"
  accent-subtle: "color-mix(overlay 8%) — neutral selection veil"
  border-accent: "color-mix(accent 40%)"
  on-accent: "#141413"
  bg-deep: "#262624"
  bg-base: "#1F1E1D"
  bg-surface: "#30302E"
  bg-elevated: "#30302E"
  bg-hover: "#383835"
  text-primary: "#FAF9F5"
  text-secondary: "#C2C0B6"
  text-muted: "#B0AEA5"
  text-dim: "#A3A199"
  border-subtle: "rgba(222,220,209,0.08)"
  border: "rgba(222,220,209,0.15)"
  border-active: "rgba(222,220,209,0.22)"
  status-online: "#66BD31"
  status-warning: "#CCA463"
  status-warning-text: "#CCA463"
  status-error: "#FE8484"
  status-info: "#77ADE3"
  status-offline: "#4A4944"
  chart-cpu: "#DF8B70"
  chart-ram: "#B0AEA5"
  chart-disk: "#A3A199"
typography:
  display:
    fontFamily: "Clash Display, General Sans, sans-serif"
    letterSpacing: "-0.02em"
    note: "Seitentitel, Wordmark, KPI-Werte — weight 500–600"
  title:
    fontFamily: "General Sans, ui-sans-serif, sans-serif"
    fontSize: "16px"
    fontWeight: 600
  body:
    fontFamily: "General Sans, ui-sans-serif, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: "JetBrains Mono, ui-monospace, monospace"
    fontSize: "10px"
    fontWeight: 500
    letterSpacing: "+0.14em"
    note: "label-sys — uppercase Micro-Labels, die Instrumentenstimme"
  mono:
    fontFamily: "JetBrains Mono, ui-monospace, monospace"
    fontSize: "12px"
    fontWeight: 400
rounded:
  dense: "4px"
  sm: "6px"
  md: "10px"
  lg: "14px"
  xl: "20px"
  2xl: "28px"
  full: "9999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "16px"
  lg: "24px"
  xl: "32px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.on-accent}"
    rounded: "{rounded.md}"
    padding: "8px 14px"
    fontWeight: 500
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.text-secondary}"
    rounded: "{rounded.md}"
    padding: "8px 14px"
    border: "1px solid {colors.border-active}"
  card:
    backgroundColor: "{colors.bg-surface}"
    rounded: "{rounded.md}"
    padding: "16px"
    border: "1px solid {colors.border}"
  input:
    backgroundColor: "{colors.bg-deep}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.md}"
    padding: "8px 12px"
  chip-active:
    backgroundColor: "{colors.accent-subtle}"
    textColor: "{colors.accent}"
    rounded: "{rounded.md}"
    padding: "4px 10px"
  switch:
    trackWidth: "36px"
    trackHeight: "20px"
    onColor: "{colors.accent}"
    thumbColor: "{colors.on-accent}"
---

# Design System: Mission Control v5 „Signal · warm"

## Overview

**Creative North Star: „Der Leitstand — Signal"**

Mission Control ist der ruhige, dunkle Instrumentenraum, von dem aus der Operator seine AI-Agent-Flotte überwacht und steuert. **v5 (Operator-Entscheid 28.11.2026): warme Neutralpalette.** Flächen und Text sind leicht gelblich-warm statt reingrau — ruhiger für die Augen, Text gut lesbar. Es gibt **einen** Akzent: Clay (Terrakotta, #DF8B70 dunkel / #A44E31 hell), sparsam: Primäraktionen, Marke, Fokus und Messmarken; Auswahl bleibt neutral. Alles andere, was bunt ist, bedeutet Status. Grundtöne sind nie blaustichig, die Formensprache ist rund für alles Anfassbare und eckig nur noch für dichte Daten, und eine Mono-Instrumentenstimme (JetBrains Mono) kennzeichnet jede Ansicht als Präzisionsgerät. Referenzen: Bloomberg Terminal (Dichte + Ernsthaftigkeit), Linear.app (Präzision + Reduktion), Stripe Dashboard (Klarheit). Die alte Doktrin „Achromatic" im Kopf von `colors.ts` ist mit v5 abgelöst: ein Akzent (Clay), sonst Farbe = Status.

**Dunkel = Standard, Hell = Option (ADR-087).** Dunkel bleibt der Standard und der Charakter. Ein heller Modus existiert als Option pro Browser (Einstellungen → Darstellung, Umschalter im Nutzer-Menü, dunkel · hell · System) und folgt denselben Regeln: warmer Papiergrund (#FAF9F5) mit weissen Karten statt dunkler Flächen, Clay abgedunkelt (#A44E31) als der eine Akzent, Status-Töne abgedunkelt auf AA. Terminal und syntax-gefärbter Code bleiben in beiden Modi dunkel. Die Farbwerte beider Modi stehen nur in `styles/globals.css` (`:root` = dunkel, `:root[data-theme="light"]` = hell); `colors.ts` hält die `var()`-Namen.

Dieses System lehnt explizit ab: das generische AI-Tool-Lila, Farb-Gradients, Neon-Glow, Glassmorphism/`backdrop-blur` als Deko, farbige Schatten und SaaS-Marketing-Ästhetik.

**v3 ist zurückgezogen.** Bis Juli 2026 war der Akzent ein elektrisches argyelan-Cyan (#00E5FF) auf blau-getönten Off-Blacks (System „argyelan Edition"). Dieser Look ist vollständig abgelöst: **jeder verbleibende Cyan-, Teal- oder Lila-Wert im Code ist eine Regression** (Ausnahmen sind explizit dokumentiert — siehe „Do's and Don'ts"). Einzige Farbquelle ist `frontend-v2/src/lib/colors.ts`; `styles/globals.css` spiegelt dieselben Werte als CSS-Custom-Properties.

**Key Characteristics:**
- Warme Schichtung: Seite #262624, Seitenleiste/Einlass #1F1E1D, Karte #30302E; Zustände (gewählt, Hover) sinken Richtung #141413/#000 — Tiefe durch Flächenton, nie durch Schatten
- Ein Akzent, Clay (#DF8B70): ≤10% jeder Fläche; Text darauf dunkel (#141413), hell weiss auf #A44E31
- Sonst Farbe = Status: vier Statustöne (Grün/Ocker/Rot/Blau); Fehler schlägt Warnung über Buntheit, nicht Helligkeit
- Ein normaler Ablauf ist kein Warnfall: „Wartet auf das Modell“ steht beim Start neutral (grau) und wird erst Ocker, wenn es länger als die Frist dauert (`WAITING_MODEL_GRACE_MS`, 20 s ab Zustellung).
- Runde Radien (6–28px) für Anfassbares, 4px im Raster; 1px-Linien, Corner-Ticks als Positionsmarken
- JetBrains Mono als Signatur: Micro-Labels (`.label-sys`), IDs, Stats, Datastream — Clash Display für Titel/Wordmark, General Sans für UI-Text
- Ruhige Motion: kurze Fades/Slides mit ease-out, kein Bounce, kein Glow

## Colors

Eine ruhige, warm-dunkle Architektur: vier Text-Stufen auf drei Flächen-Tönen, ein Clay-Akzent, vier Statustöne. Werte stehen nur in `styles/globals.css`; die Verhältnisse unten rechnen `theme.contrast.test` und `palette.warm.test` nach.

### Primary (Clay)
- **Clay-Akzent** (dunkel #DF8B70, hell #A44E31): der einzige Akzent, **sparsam**: Primär-/Senden-Aktion, Marke (Wordmark), Fokus-Rahmen, Messmarken. Ausgangston ist Clay #D97757; dunkel im selben Farbton auf L 65,6 % angehoben, damit er als Text auf jeder Fläche inkl. dem gehobenen Hover AA schafft (4.52, tiefster Wert), hell abgedunkelt (gleicher Farbton). Hover-Stufe #E59A82 (dunkel, heller) / #8F4329 (hell, dunkler). Tiefe = immer die dunklere Stufe: dunkel #C6613F, hell #7F3A24 (8.29 auf Weiss). `border-accent` (40 % Clay) für betonte Rahmen.
- **Auswahl ist neutral:** `accent-subtle` ist trotz des Namens **keine** Clay-Tönung, sondern ein neutraler Schleier aus `overlay` (dunkel 8 %, hell 6 %) — gewählte Zeile, aktiver Tab, aktiver Chip. So bleibt Clay selten und die Fläche ruhig; die Auswahl trägt über Schleier + Text/Balken.
- **Lesetext bleibt neutral:** Code in Chat-Nachrichten (Inline-Code und Code-Blöcke, `MarkdownContent`) steht in `text-primary`, Inline-Code auf dem neutralen `accent-subtle`-Schleier. Code ist Inhalt, kein Signal; in einer code-lastigen Antwort würde Clay die Fläche dominieren. Im Lesetext tragen nur Links und die h1-Stufe Clay.
- **On-Accent** (dunkel #141413, 7.08:1; hell #FFFFFF, 5.66:1): Text/Icons auf Clay-Flächen. Dunkel nie Weiss auf Clay.

### Neutral
- **Warme Schichtung, dunkel:** bg-base #1F1E1D (Seitenleiste, Chat-Schublade = `p2-pan`, Einlass, Code) · bg-deep #262624 (Seite) · bg-surface = bg-elevated #30302E (Karten, Eingabe-Insel, Dialoge, Blasen) · bg-hover #383835 (Hover/gedrückt/Chip-Fläche). Jede Stufe hebt an, keine sinkt: viele Bedienelemente nutzen bg-hover als **Ruhe-Fläche**, und eine fast schwarze Fläche unter der Seite las sich als Loch. Nie blaustichig.
- **Warme Schichtung, hell:** #FAF9F5 (Seite) · #F5F4ED (Seitenleiste/Einlass) · #FFFFFF (Karten, elevated) · #E8E6DC (Hover).
- **Text-Treppe** (dunkel #FAF9F5 / #C2C0B6 / #B0AEA5 / #A3A199; hell #141413 / #3D3D3A / #55544F / #686762): primary für Inhalte, secondary für Beschreibungen, muted für Meta/Platzhalter (eigene Mittelstufe zwischen secondary und dim — die Referenz hat drei Töne, MC braucht die vierte Stufe für `p2-dim`, Inbox-Lane und Labels), dim für Deko und inaktive Icons. Kontrast auf der Seite: dunkel 14.39 / 8.31 / 6.82 / 5.86, hell 17.50 / 10.34 / 7.20 / 5.38. dim ist gegenüber der Referenz (#9C9A92 / #73726C) im selben Farbton verschoben, damit er auch auf Hover AA bleibt — **alle ≥4.5:1 auf allen fünf Flächen inkl. bg-hover** (`theme.contrast.test`). text-dim ist trotzdem kein Fliesstext-Ton (K6); er ist nur AA, weil er in der Praxis kleine Meta-Texte trägt. **Kein Text über `opacity` dimmen** — dafür gibt es muted/dim (halbe Deckkraft fiel in beiden Modi unter AA).
- **Warme Rahmen** (dunkel Basis #DEDCD1, hell #1F1E1D, je mit Alpha 0.08 / 0.15 / 0.22): subtle → default → active; 0.15 ist die normale Linie. Rahmen strukturieren, sie schmücken nicht.

### Status & Lanes
- **Online-Grün** (#66BD31 / hell #2A6911), **Warn-Ocker** (#CCA463 / hell #6F5119), **Fehler-Rot** (#FE8484 / hell #A82F2F), **Info-Blau** (#77ADE3 / hell #185DA1), **Offline-Grau** (#4A4944 / hell #D1CFC5): kein Glow. Aus der warmen Referenzpalette (success/danger/info) minimal in der Helligkeit verschoben, sodass jeder Ton als Text ≥4.5:1 auf allen fünf Flächen und auf der eigenen 12-%-Tönung über surface/elevated (Chips) schafft. Status-Tönungen hinter Status-Text höchstens ~10–12 %. „busy"/„in Arbeit" ist ein Info-Zustand (Blau), kein Akzent. Der wartende-auf-Operator-Zustand (`user_test`) trägt den hellsten Neutralton (text-primary), **nicht** Clay. Clay und Fehler-Rot liegen nah (15° vs. 0°, dE ≈ 18): in Kategorie-Karten (Lanes, Runtime-Typen, Vault-Knoten, Kontext-Segmente) kommt der Akzent höchstens einmal vor und nie auf einem Zustand, der sich von „blockiert/fehlgeschlagen" abheben muss (`palette.categories.test`). Fehler nie nur über Farbe zeigen, immer mit Icon/Text. Lane-Zuordnung ausschliesslich über die `LANE`-Map in `colors.ts`.
- **Fehler vor Warnung über Chroma:** Rot (Chroma .215) schlägt Ocker (.095) durch Sättigung, nicht durch Helligkeit — beide bleiben gleich hell.
- **Status-Text-Stufe:** für Fliesstext auf Karten gilt die `STATUS_TEXT`-Map. Im Dunkeln sind alle vier Töne selbst AA (`status-warning-text` = `status-warning`); hell liegen die Text-Stufen eine Spur tiefer.
- **On-Status** (#161616 dunkel, #FFFFFF hell): Text auf voller Status-Fläche (Gefahr-Knopf) — ≥4.5:1 auf jedem Status-Ton.
- **Chart-Töne**: CPU = accent (Clay), RAM = text-muted, Disk = text-dim.

### Named Rules
**Die Eine-Stimme-Regel.** Es gibt genau einen Akzent: Clay. Er belegt ≤10% jeder Fläche. Einen zweiten Akzent einzuführen ist verboten.
**Die Farbe-heisst-Status-Regel.** Ausser dem Clay-Akzent muss alles Bunte etwas bedeuten (die vier Statustöne) — keine dekorative Farbe, kein „nur für die Optik".
**Die Vokabular-Regel.** Farben kommen ausschliesslich aus `colors.ts` (`C`, `STATUS`, `LANE`, `STATUS_TEXT`, `P2`). Lokale Paletten und Inline-Hex in Komponenten sind Regressionen und werden entfernt.
**Die Lila-Null-Regel.** Kein Purple/Violett in irgendeiner Form — auch nicht „nur für diese eine Karte".
**Die Alpha-Regel (ADR-087).** Durchscheinende Farbe nur über `alpha(C.x, 0.13)` — nie `${C.x}22` oder `C.x + "22"`: mit CSS-Variablen ergibt das stillschweigend ungültiges CSS. Der Test `no-hex-alpha-concat` wacht darüber, `no-raw-colors` gegen Roh-Hex/rgba/Tailwind-Palettenklassen.

## Typography

**Display Font:** Clash Display (Seitentitel, Wordmark, KPI-Werte) — self-hosted (`public/fonts/`, Schnitte 400/500/600/700), via `.display` und `--font-display`.
**Body Font:** General Sans (UI-Text) — self-hosted (400/500/600), `--font-sans`, app-weiter Default auf `<body>`.
**Mono Font:** JetBrains Mono (Micro-Labels, IDs, Terminals, Logs, Zahlenkolonnen) — self-hosted (400/700), `--font-mono`, die Signatur-Stimme. Symbols Nerd Font Mono ergänzt Terminal-Glyphen.

**Character:** Eine Ingenieur-Stimme: markante Display-Schrift für Momente, neutrales Sans für Arbeit, Mono für alles, was ein Instrument ansagen würde. Hierarchie entsteht über Grösse + Gewicht (400/500/600), nicht über Farbwechsel.

### Hierarchy
- **Display** (Clash Display, 500–600, -0.02em): Seitentitel (eine pro Seite), grosse KPI-Werte (30px, `.display`), Wordmark.
- **Title** (General Sans, 600, 16px): Sektions- und Modal-/Kartentitel (`h2`).
- **Body** (General Sans, 400, 14px, lh 1.6): Inhalte, Beschreibungen, Kommentare. UI-Detailtext oft 11–13px (neue Schrift nie unter 11 px, siehe K5).
- **Label-sys** (JetBrains Mono, 500, 10px, uppercase, +0.14em, text-muted): Sektions-Marken, Formular-Labels, Meta-Zeilen. Utility `.label-sys` (+ Varianten `--accent`, `--dim`). *Nie im Kopfbereich (K7), höchstens eine pro Bereich (K13); Zurückstufung ausserhalb des Kopfes ist offen.*
- **Mono** (JetBrains Mono, 400, 12px): Task-IDs, Branch-Namen, Terminal-Inhalte, Einheiten-Suffixe an Zahlenfeldern, Metriken.

### Named Rules
**Die Dichte-Regel.** Leitstand-Dichte ist gewollt: 11–14px UI-Text ist Standard, aber jede Stufe unter 13px braucht hohen Kontrast und 500er-Gewicht oder besser. *Dichte heisst viel Inhalt pro Bildschirm, nicht viele Stile: sie gilt für Tabellen und Listen, nicht für Kopfbereiche (K4–K7).*
**Die Verbotene-Fonts-Regel.** Kein Inter/Roboto/Arial/system-ui als UI-Font; die drei self-hosted Familien sind gesetzt. `system-ui` steht nur als Fallback in der Font-Stack.

## Layout

- **App-Shell:** feste Spalte (Desktop) bzw. App-Leiste mit Schubladen-Knopf (Mobile, keine untere Leiste). Die Shell nutzt ausschliesslich das `P2`-Token-Set aus `colors.ts` (auf dieselben System-A-Werte wie `C` gezogen), die Seiten nutzen `C` — beide sind seit v4 ein System.
- **Dichte statt Weite:** kompakte Paddings (Karten 16px, kompakt 12px), enge Zeilenabstände, 1px-Trenner. Sektionen im Formular werden durch eine Mono-Micro-Label-Zeile + 1px-Hairline (`border-subtle`) eröffnet, nicht durch grosse Überschriften.
- **Progressive Disclosure:** selten genutzte Optionen leben hinter einer „Erweitert"-Klappe (Chevron + `Settings2`-Icon, Mono-Uppercase-Label), animiert über Höhe+Opacity (0.15–0.2s).
- **Spacing-Rhythmus:** 4 / 8 / 12 / 16 / 24 / 32 / 64px (`--space-*`). Formularfelder-Abstand 16–20px, Rail-Abstand 20px.
- **Breakpoints:** md 768px (Mobile→Desktop-Wechsel: Bottom-Nav→Sidebar, Modal-slide-up→zentriert), lg 1024px (zweispaltige Layouts wie die Task-Maske hero+rail).
- **Mobile-Disziplin:** Touch-Targets ≥44px, Safe-Areas (`pt-safe`/`pb-safe`, Dynamic Island), Pinch-Zoom nie blockiert, iOS-Input-Font ≥16px gegen Auto-Zoom.

## Komposition (verbindlich)

Farbe und Form regelt der Rest dieser Datei. Dieser Abschnitt regelt, **wie viel** auf einer Fläche steht, **was zuerst** kommt und **woran es sich ausrichtet** — dort entsteht Unruhe. Er gilt für jede sichtbare Änderung in `frontend-v2/`. Wo er älteren Zeilen dieser Datei widerspricht, gilt dieser Abschnitt; die älteren Zeilen sind markiert.

„Bereich" = ein zusammenhängender Block (Kopfbereich, Karte, Tab-Inhalt); im Code künftig `data-region="…"`. „Kopfbereich" = alles vom Seitenkontext bis zur Reiterleiste. Die Messung (`npm run design:budget`) zählt K3–K9 für einen Bereich; K1, K2 und K10–K14 prüft der Blick.

| ID | Regel |
|---|---|
| **K1** | **Eine laute Sache pro Bereich.** Der Titel ist die grösste Schrift der Ansicht und wird am Handy frühestens nach 3 Zeilen gekürzt. Kein Steuerelement ist lauter als der Titel. Probe: im 10-px-Unschärfe-Bild bleibt pro Bereich genau ein Schwerpunkt. |
| **K2** | **Wegnehmen vor Hinzufügen.** Wer einem Kopfbereich etwas hinzufügt, nimmt etwas weg oder zeigt, dass K4 trotzdem hält. Wer etwas lauter macht, sagt, was dafür leiser wurde. |
| **K3** | **Jede Angabe genau einmal, nichts Leeres, nichts Abgeschnittenes.** Werte ohne Inhalt („PR —", „nicht erfasst") werden weggelassen, nicht angezeigt. `…` nur beim Titel. |
| **K4** | **Informations-Budget.** Kopfbereich ≤ 5 Angaben. Erster Handybildschirm (390 × 844) ≤ 7 Angaben und genau 1 hervorgehobene Aktion. In der Titelzeile am Handy höchstens 1 Aktion neben ⋯; alles Weitere (auch Schalter mit Erklärtext) gehört ins ⋯-Menü. |
| **K5** | **Wenige Schriftgrössen und -stärken.** Kopfbereich ≤ 3 Grössen, Ansicht ≤ 4; ≤ 2 Stärken pro Bereich. Nur Werte aus der Schriftskala (`@theme`), keine neuen `text-[Npx]`, `fontSize` inline oder `tracking-[…]` (die Ratsche `design:ratchet` zählt sie). Keine neue Schrift unter 11 px. Buchstabensperrung nur für Grossbuchstaben-Marken, nie für Zahlen oder Dauern. Fliesstext am Desktop höchstens ~72 Zeichen breit. |
| **K6** | **Farbe sparsam.** Pro Bereich ≤ 3 Texttöne (primary/secondary/muted) plus ≤ 1 Statusfarbe. Dasselbe Signal nie doppelt (rote Fläche **und** roter Knopf **und** rotes Wort). `textDim` nie für lesbaren Text. |
| **K7** | **Grossbuchstaben und Mono selten.** Im Kopfbereich steht keine Grossbuchstaben-Marke, auch keine Kennzeile über dem Titel (`AUFGABE · ID · PROJEKT`). Mono nur für Maschinenwerte (ID, Branch, Pfad, Befehl, Zahlen in Spalten), nie für Feldnamen, Dauern oder Fliesstext. |
| **K8** | **Abstand statt Kasten.** Höchstens 2 Ebenen verschachtelter Flächen; im Kopfbereich höchstens 1 Fläche, und nur wenn der Operator handeln muss („braucht dich", „fehlgeschlagen"). Am Handy liegt eine Detailseite nicht in einer Seitenkarte: der Inhalt läuft mit 16 px Rand bis zum Bildschirmrand. Zwischen Gruppen mindestens doppelt so viel Abstand wie innerhalb. |
| **K9** | **Eine linke Kante.** Pro Bereich höchstens 2 Kanten: die Hauptkante und eine Einrückung. Keine Kanten, die nur 3–6 px auseinanderliegen. |
| **K10** | **Ein Begriff pro Sache.** Ein Zustand hat in einer Sprache genau ein Wort, und es kommt aus i18n (kein „Blocked" neben „Blockiert"). Pro Ansicht eine Sprache. Zeiten in festen Formen: „vor 42 min", „seit 5 Tagen". Pro Kopfbereich genau eine Zeitangabe — die, die zum Zustand gehört; das Alter des Objekts steht in den Eigenschaften. Kein interner Fachjargon im Zustandssatz. |
| **K11** | **Rangordnung der Knöpfe.** Drei Stufen: *Haupt* = Akzent-Fläche, höchstens 1× pro Bildschirm · *Neben* = Text ohne Rahmen · *Link*. Zurück und ⋯ sind Symbol-Knöpfe ohne Kasten. Fingerziele ≥ 44 px. Ein Statuspunkt zeigt nur an; ändern geht über ⋯ oder die Eigenschaften. |
| **K12** | **Feste Reihenfolge auf Detailseiten.** Kontext → Titel → Zustandssatz → nächster Schritt → Inhalt → Eigenschaften → Aktivität. Die Kontextleiste (‹ Liste · ⋯) ersetzt auf Detailseiten die Wortmarke der App-Leiste; eine mitlaufende Leiste beim Scrollen *ersetzt* sie, sie kommt nie als dritte Leiste dazu (ohne Springen, `prefers-reduced-motion` beachtet). Der Zustandssatz ist 1 Zeile mit höchstens 1 Trenner `·`. Eigenschaften: am Handy ruhige Liste (Feldname links in `meta`, Wert rechts), ab 1024 px rechte Spalte. Reiter sind eine Reiterleiste in Satzschreibung, kein Select in Grossbuchstaben. |
| **K13** | **Signatur bleibt.** Ruhe heisst nicht beliebig: Clay ist der einzige Akzent; Mono steht nur bei Maschinenwerten, dort aber sorgfältig (Tabellenziffern, Kopier-Symbol); Clash Display nur für Seitentitel; unterhalb des Kopfes darf pro Bereich eine Abschnittsmarke (`label-sys`) stehen. Ein Entwurf, der wie eine beliebige SaaS-Seite aussieht, ist durchgefallen. |
| **K14** | **Zahlen sind ein Boden, kein Ziel — Aufbau braucht den Blick des Operators.** Grüne Messwerte heissen nur „nicht durchgefallen". Wer alles auf eine Grösse setzt, um K5 zu erfüllen, hat die Regel verletzt. Änderungen am **Aufbau** (neuer Block, neue Seite, Umbau eines Kopfbereichs) werden erst gemergt, wenn der Operator das Handy-Bild (390 px, vorher/nachher) gesehen hat. Kein Agent ändert diesen Abschnitt still; neue Regeln werden mit ID vorgeschlagen. |

**Vorgeschlagen (Spec A „Aufgaben-Schritte im Chat", gelten erst, wenn der Operator die Bilder gesehen hat — bis dahin Vorschlag, K14):**

| ID | Regel |
|---|---|
| **K15** | **Arbeitsschritte dürfen kürzen.** In Arbeitsschritt-Zeilen (Kapitel-Satz, Werkzeug-Titel, Zusammenfassung) ist `…` erlaubt, wenn der volle Text einen Tipp entfernt ist. Ausnahme zu K3 „`…` nur beim Titel". |
| **K16** | **Kapitel statt Symbol-Teppich.** Eine Denkphase ist eine Kapitel-Zeile: erster sinnvoller Satz, ohne Symbol, nicht kursiv, auf der Textkante; darunter die ersten 1–2 Werkzeuge + „+N". Symbole nur bei Werkzeug- und Systemzeilen. Agenten-Inhalt bleibt in seiner Sprache (K10 gilt für die Oberfläche), `dir="auto"`. |
| **K17** | **Abgeschlossene Dauern in der Dauer-Form.** Dauern erst ab 1 min, immer mit `formatDuration` („15 min", „1 h 4 min"); Spannen „seit/vor" mit `formatSpan`. Nie `m:ss` für eine abgeschlossene Dauer. Die laufende Denk-Uhr bleibt eine Stoppuhr. |
| **K18** | **Lange Arbeit hat Marken.** Innerhalb einer Aufgabe steht eine leise Uhrzeit nach ≥ 15 min ohne Zeitangabe; jeder weitere Versuch beginnt mit „Versuch n · hh:mm". |
| **K19** | **Eine Zeitleiste, nichts wächst über dem Neuesten.** Aufgaben-Schritte stehen zu ihrer Zeit im Chat; was nach einer Nachricht des Operators entsteht, steht unter ihr (Band und Kapitel werden nur dort geteilt — Werkzeug-, Denk- und Antwortzeilen der Chat-Sitzung stehen unter dem offenen Band, sie teilen es nicht). Ein Folge-Band sagt „läuft weiter“ nur, solange die Aufgabe arbeitet; sonst nur den Titel. Senden springt ans Ende. Aufklappen lässt die angetippte Zeile stehen. Die Form einer Aufgabe (Karte oder Abschnitt) wechselt nie, solange die Ansicht offen ist. Eine Aufgabe, die vor der nächsten Nachricht des Operators endete, endet in ihrem letzten Band — eine neue Frage holt sie nie als weiteres Band nach unten. Der haftende Kopf ist einzeilig. Das Eingabefeld sagt, wohin eine Nachricht geht. |
| **K20** | **Fehlschritt ist kein Fehler** *(Operator-Bild nötig)*. Ein fehlgeschlagener Zwischenschritt zeigt nur einen Warn-Punkt (Ocker), Titel bleibt sekundär, kein roter Rahmen; Rot bleibt dem Scheitern der Aufgabe / des Zugs. Ein Aufgaben-Abschnitt hat zwei Bereiche (`chat-task-head`, `chat-task-steps`) mit je ≤ 1 Statusfarbe: im Schritt-Bereich sind „läuft" neutral und Diff-Zahlen gedämpft. Umschalter: `STEP_FAILED_TONE` in `colors.ts` (eine Zeile). |

Ablauf, Rubrik und Anti-Slop-Liste: [`docs/design/ui-craft.md`](docs/design/ui-craft.md).

**Noch offen (Operator entscheidet, bis dahin gilt der alte Stand):** Schriftstärken-Fix #326 · `label-sys` ausserhalb des Kopfbereichs zurückstufen · Schriftskala und ob 2/6/20 px zur Abstandsskala gehören · die Variante für den Kopf der Task-Detailseite.

## Elevation & Depth

Flach per Doktrin. Tiefe entsteht durch tonale Schichtung (bg-deep → bg-hover), nicht durch Schatten. Schatten existieren nur an Overlays, die physisch über der Seite liegen (Modals, Dropdowns, Drawer) — dunkel und diffus, nie farbig, nie glühend. `backdrop-blur` ist kein Gestaltungsmittel. Kein Glow: ein weisser Halo wäre auf Schwarz das lauteste Element der Seite; Selektion trägt deshalb über Fläche + Rahmen, nicht über Schein.

### Shadow Vocabulary
- **card** (`0 1px 2px rgba(0,0,0,0.3), 0 4px 16px rgba(0,0,0,0.2)`): definierter Token für leicht abhebende Flächen — sparsam; Flächen im Seitenfluss bleiben schattenlos.
- **elevated** (`0 4px 24px rgba(0,0,0,0.5), 0 1px 2px rgba(0,0,0,0.3)`): Modals/Dropdowns/Drawer. Der ResponsiveModal-Panel nutzt exakt diesen Schatten.

### Named Rules
**Die Flach-Regel.** Karten und Sektionen im Seitenfluss tragen keinen Schatten — Rahmen + Flächenton genügen. Wer einen Schatten setzen will, baut in Wahrheit ein Overlay.
**Die Kein-Halo-Regel (v4).** Aktive/selektierte Elemente heben sich über `accent-subtle`-Fläche + Akzent-Rahmen; ein Glow/`box-shadow` in Akzentfarbe ist verboten.
**Die Portal-Regel.** Was über der Seite liegt (Dialog, Menü, Sheet, Popover), wird nach `document.body` gerendert (`createPortal`, Vorbild `components/shared/ConfirmDialog.tsx`, oder ein Radix-`Portal`) — nie im Baum des Aufrufers. Ein Elternteil mit `overflow`, `transform` oder `mask-image` schneidet es sonst unsichtbar ab (Vorfall: Bestätigungsdialog in der Chat-Liste). Ein jsdom-Test sieht das nicht; der Beweis ist der Klick bei 1440 und 390 px.

## Shapes

Runde Formensprache für alles Anfassbare, eckig nur im Raster — plus die
wiedererkennbaren Instrumenten-Marken.

**Die Regel (ADR-076, Operator-Entscheid 23.08.2026):** Rund bekommt, was man
anfässt oder was schwebt. Eckig bleibt, was dicht im Raster liegt — dort kämpft
ein Radius gegen die Kante, kostet Platz, den Daten brauchen, und macht weich,
wo man Präzision liest.

Gewählt wird die **Rolle**, nicht die Zahl. Die Werte hängen an den Tokens in
`globals.css`; eine Nachkalibrierung passiert dort und nirgends sonst.

| Rolle | Klasse | Wert | Wofür |
|---|---|---|---|
| Dicht / Raster | `rounded-dense` | 4px | Tabellenzelle, Terminal, Code-Block, Log-Zeile |
| Marker | `rounded-sm` | 6px | Punkt, Mini-Chip, Badge |
| Bedienelement | `rounded-md` | 10px | Knopf, Eingabefeld |
| Karte | `rounded-lg` | 14px | Listenzeile, Kachel |
| Fläche | `rounded-xl` | 20px | Insel, Panel |
| Schwebend | `rounded-2xl` | 28px | Dialog, Sheet |
| Pill | `rounded-full` | ∞ | Chip, Avatar, Switch-Track |

**Nie eine freie Zahl** (`rounded-[13px]`) und **nie das nackte `rounded`** —
beides umgeht die Skala. Genau das war der Grund für den Bruch: 166 nackte
`rounded` und ein undefiniertes `rounded-2xl` liefen an den Tokens vorbei,
während die Doku „eckig" vorschrieb und die Praxis längst rundete.
- **1px-Linien:** Rahmen, Hairline-Trenner (`border-subtle`), Sektions-Unterkanten. Struktur zeigt sich in Linien, nicht in Flächenschmuck.
- **Corner-Ticks** (`.corner-ticks`): 10px-Eckmarken (oben-links + unten-rechts) in `border-accent` auf hero-artigen/aktiven Panels. Sie folgen dem Radius ihres Trägers (`border-radius: inherit` je Ecke) — sonst schwebte der scharfe Winkel neben der runden Kante. Signatur-Detail — sparsam, max 1–2 pro View.
- **Akzent-Kante:** 2px `accent`-Streifen oben auf Modals/Sheets — die „Gehäuse-Markierung" von Overlays.
- **Status-Dot:** kleiner Punkt (rund; im dichten Raster `dense`) in STATUS-Farbe, immer mit Textlabel — Farbe trägt nie allein.
- **Mono-Datastream:** StatusBar als Instrumentenzeile in JetBrains Mono uppercase.

## Components

Werkzeuge, keine Schmuckstücke: zurückhaltend im Ruhezustand, eindeutig im aktiven Zustand.

### Buttons
- **Shape:** `rounded-md` (10px); echte Pills `rounded-full`
- **Primary:** Clay-Fläche (`accent`) mit `on-accent`-Text (dunkel #141413, hell weiss); Hover = `accent-hover`. Kein Gradient.
- **Ghost / Sekundär:** Transparent, 1px Rahmen (`border-active`), Text secondary; Hover → bg-hover + Text primary.
- **Focus:** global 2px Akzent-Ring mit 2px Offset (`:focus-visible`).
- **Destruktiv:** Fehler-Rot (status-error) nur für endgültige Aktionen, sonst Ghost mit rotem Text.

### Chips / Pills
- **Aktiv-Muster:** `alpha(farbe, 0.13)` Hintergrund + `alpha(farbe, 0.33)` Rahmen + Farbtext (loopMeta/Task-Maske); die `Pill`-Komponente nutzt `alpha(farbe, 0.12)` / `alpha(farbe, 0.15)`. `rounded-sm` (6px) für Badges, `rounded-full` für echte Pills; kein text-shadow.
- **State:** Aktiv-Zustand immer über Fläche UND Rahmen, nie nur über Text. Auswahl-Chips ohne Statusbedeutung nutzen den Akzent als Farbe.

### Cards / Panels
- **Corner:** `rounded-lg` (14px); ganze Inseln/Panels `rounded-xl` (20px)
- **Background:** bg-surface (#30302E dunkel, #FFFFFF hell), eine Stufe über dem Seitengrund
- **Border:** 1px `border` (Alpha 0.15); Hover → bg-elevated + `border-active`
- **Shadow:** keine (Flach-Regel)
- **Padding:** 16px (kompakt 12px)

### Inputs / Fields
- **Style:** bg-deep (Seitenton) Fläche, 1px `border`, md/xl-Radius, Text primary, Platzhalter text-muted
- **Focus:** Rahmen → `${accent}66` + weicher Ring `box-shadow: 0 0 0 3px` in `accent-subtle` (neutraler Schleier, kein Glow). Einfache Felder setzen den Rahmen auf `border-accent`.
- **Label:** `.label-sys` (mono uppercase) oder text-muted, oberhalb des Felds, immer mit `htmlFor`/`id` oder `aria-label`. Zahlenfelder tragen Mono-Einheiten-Suffixe.
- **Auswahlfeld:** `NativeSelect` (`components/shared/NativeSelect.tsx`) statt eines nackten `<select>`: `appearance: none`, eigener Pfeil (lucide `ChevronDown`, text-muted), gleiche Höhe wie die Textfelder daneben (≥ 44 px). WebKit (jedes iPhone) ignoriert sonst `min-height` und zeichnet 27 px. Die native Auswahl (Rad am iPhone) bleibt. Der Rahmen um Auswahl und Pfeil ist genau so hoch wie die Auswahl (`h-fit`): steht im Raster daneben ein Feld mit Meldung, bleibt der Pfeil mittig.
- **Grenzen und Fehler:** Hat das Backend eine Längengrenze, trägt das Feld `maxLength`; ab 90 % zeigt ein Zähler `181/200` (text-muted, rechts unter dem Feld). Lehnt der Server ein Feld ab (422), steht der Grund in der UI-Sprache **unter diesem Feld** (`STATUS_TEXT.error`, Rahmen in derselben Farbe, `aria-invalid` + `aria-describedby`), und der Fokus springt dorthin. Ein Toast nur für das, wofür es kein Feld gibt. Tippen ins Feld nimmt die Meldung weg. Eigene Ablehnungen des Servers kommen in derselben Form (`[{loc, type, msg, ctx}]`) mit einem festen `type`; die Oberfläche formuliert den Text aus dem `type`, das englische `msg` wird nie gezeigt.

### Switch / Toggle
- Track 36×20px, `full`-Radius. An = `accent`-Fläche + `accent`-Rahmen, Thumb 14×14 in `on-accent`. Aus = bg-elevated + `border`, Thumb in text-muted. `role="switch"` + `aria-checked` + `aria-label`.

### Status-Anzeigen (Signature)
- **StatusDot:** Punkt in STATUS-Farbe + Textlabel; Farbe allein trägt nie die Information.
- **Lane-Header & Priority-Marker:** Farben ausschliesslich aus `LANE`; Priorität critical=Rot, high=Ocker, medium=neutral/Akzent, low=text-muted.

### Navigation
- **Sidebar (Desktop):** P2-bg, Einträge ~13px, Gruppen-Marken via `.label-sys`; aktiv = accent-subtle Fläche + heller Akzent-Text/Balken; inaktiv text-secondary, Hover bg-hover. Wordmark in Clash Display.
- **Mobile:** keine untere Leiste (Operator-Entscheid 04.12.2026). Das einzige Menü ist die Schublade hinter dem Seitenleisten-Symbol oben links (App-Leiste und Chat-Kopf): Neuer Chat · Suche, Chat · Modelle · Wissen · Mehr (dieselben Zeilen wie die Desktop-Spalte, `MainNavRows`) · Einstellungen, darunter die Chats. Was auf dich wartet, steht als Zahl an der Chat-Zeile und als Punkt am Schubladen-Knopf. Den Home-Balken hält die Seite selbst frei (`main-content-pb-safe`, im Chat der Composer). Die App-Leiste trägt Schubladen-Knopf + Wortmarke/Titel + Voice — auf Detailseiten wird sie zur Kontextleiste (K12).

## Do's and Don'ts

### Do:
- **Do** jede Farbe aus `colors.ts` beziehen (`C`, `STATUS`, `LANE`, `STATUS_TEXT`, `P2`) — neue Bedeutung ⇒ neues Token, erst dann verwenden.
- **Do** Buntheit ausser dem Clay-Akzent ausschliesslich für Status einsetzen; Struktur trägt über Fläche.
- **Do** Tiefe über Flächenton lösen (Karte = eine Stufe heller als die Seite; Hover/Auswahl sinken ab).
- **Do** Kontraste prüfen: Body/Labels ≥4.5:1; auf Akzent-Flächen immer `on-accent`-Text, auf vollen Status-Flächen `on-status`; text-dim nur für Deko/Meta.
- **Do** jeden interaktiven Zustand über Fläche+Rahmen sichtbar machen: Hover, Fokus-Ring, aktive Chips — nie über einen Glow.
- **Do** `prefers-reduced-motion` respektieren; Motion = kurzes Fade/Slide mit ease-out (`cubic-bezier(0.16,1,0.3,1)`, 100–300ms), nur transform+opacity.
- **Do** Touch-Targets ≥44px und Safe-Areas auf iPhone einhalten.

### Don't:
- **Don't** einen zweiten Akzent einführen — der eine Akzent ist Clay. Cyan/Teal (#00E5FF, #0FA3A3) sind v3-Regressionen.
- **Don't** Lila/Violett in irgendeiner Form — die zentrale Anti-Referenz.
- **Don't** Neon-Glow, farbige Schatten, Akzent-`box-shadow`-Halos, `backdrop-blur` als Deko.
- **Don't** Gradient-Text (`background-clip: text`) oder Farb-Verläufe als Akzent.
- **Don't** lokale Farbpaletten oder Inline-Hex in Komponenten anlegen — auch nicht „nur temporär".
- **Don't** Statusfarben für Deko nutzen oder pro Seite umdeuten.
- **Don't** identische Karten-Grids ohne Varianz, Hero-Metrik-Schablonen, Stock-/Marketing-Metaphern — Arbeitskonsole mit Signatur, keine Landing Page.

> **Dokumentierte Ausnahmen von der Farbe-heisst-Status-Regel** (kein Regressions-Verstoss): externe Marken-Identitäten (`BRAND` — LinkedIn, Sprach-Badges etc.), die Terminal-ANSI-Palette (`XTERM_THEME`, inkl. cyan/magenta — Terminal-Content-Treue) und die frei wählbaren Board-Identitätsfarben (`WORKSPACE_COLORS`, mit bewussten Extras pink/orange/blau — nicht strukturell, kein Purple). Diese sind in `colors.ts` benannt und zentralisiert.
