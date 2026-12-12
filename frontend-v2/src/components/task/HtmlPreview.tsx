"use client";

/**
 * Rendered preview of an HTML file (a landing page an agent built, a bench
 * result) — the page itself instead of its source code.
 *
 * Security boundary — the page is untrusted, model-written content:
 *
 *  - Click to run. Before the tap there is NO frame: the box shows only a
 *    "Run page" button. Nothing of the page is parsed until then — no
 *    script, no markup, no request (a multi-file page's folder URL is not
 *    even minted). A sandboxed frame runs in MC's own process (on iOS
 *    always), so a `for(;;){}` in the page freezes all of MC, and so does
 *    pure markup without any script: an SVG `<use>` tree that expands to
 *    millions of nodes froze MC for more than 45 s even in a frame with
 *    sandbox="" (Chromium and WebKit). In WebKit the page's
 *    `history.back()` moves the whole tab, and every https: image, style or
 *    frame the page loads tells that host that the operator opened it (see
 *    Known limits). None of this may happen just because the operator
 *    opened a deliverable. The tap counts for this page only: other
 *    content, or leaving the preview for the code view, shows the button
 *    again.
 *  - The running page lives in an `<iframe sandbox="allow-scripts">` and
 *    NOTHING else. Without `allow-same-origin` it lives in an opaque origin:
 *    its scripts run, but they cannot read MC's localStorage (the session
 *    token), cookies or DOM. Without `allow-top-navigation*`,
 *    `allow-popups*`, `allow-forms` and `allow-modals` it cannot navigate MC
 *    to a new URL, open windows, submit forms or block the app with alert().
 *  - The content goes in as `srcdoc`, never as a `blob:` URL. A `blob:` URL
 *    would carry MC's origin and runs un-sandboxed the moment someone opens
 *    it in its own tab ("open frame in new tab"); `about:srcdoc` cannot be
 *    opened that way.
 *  - The one exception is a multi-file page of a deliverable (it links its
 *    own `style.css`, `logo.png`, `app.js`, `about.html` — `hasFolderRefs`).
 *    A srcdoc frame has no folder to load those from, so the caller hands in
 *    `folderUrl`: after the tap it mints a short-lived signed URL of the
 *    page's folder (backend `routers/deliverable_view.py`) and the frame
 *    loads FROM it, with the same `sandbox="allow-scripts"`. That URL opens
 *    only this one folder, read-only, for minutes, and the server sends the
 *    sandbox as a CSP header too — so even "open frame in new tab" stays
 *    sandboxed, and the page's sources are its folder plus https:. Minting
 *    fails or takes longer than `HTML_PREVIEW_MINT_TIMEOUT_MS` → srcdoc.
 *    Root-absolute references (`/assets/app.js`, a bundler's default base)
 *    point at MC's own origin, not the folder: such a page renders without
 *    those files.
 *  - MC draws a label above the frame and in the fullscreen header: "Agent
 *    page · isolated preview – never enter passwords here". The page can draw
 *    anything inside its frame, a fake MC login included, but it cannot
 *    paint over MC's own chrome.
 *  - `buildPreviewDocument` puts a guard head in front of a srcdoc page:
 *      · `<base href="about:srcdoc">` — a srcdoc page otherwise resolves
 *        relative URLs against MC's own URL: an in-page link (`#pricing`)
 *        would load MC itself into the frame, and `logo.png` would be fetched
 *        from MC. With this base, `#links` stay in the page and relative
 *        files resolve to nothing (a deliverable's files come from its
 *        folder URL, above).
 *      · `no-referrer` — asks that the page's requests carry no Referer
 *        header. Chromium keeps to it; in WebKit the page can turn it off
 *        again (see Known limits).
 *      · a CSP: inline code and https: libraries and fonts load (many landing
 *        pages use a CDN), the page's own fetch/XHR/WebSocket
 *        (`connect-src`) and forms are off, and plain http: (LAN, MC itself)
 *        is never a source. This is defence in depth, not the boundary — the
 *        sandbox is.
 *      · images: a srcdoc frame also inherits the CSP of the MC page around
 *        it, and both must pass. Caddy sends `img-src 'self' data: blob:`
 *        on MC pages (repo `Caddyfile`, so an image in an agent answer
 *        cannot send data to another host). So in the srcdoc path only
 *        `data:`/`blob:` images show; https: images stay blank even though
 *        `HTML_PREVIEW_CSP` lists them. The folder-URL path (above) is its
 *        own document with its own CSP header and still loads https:
 *        images.
 *      · the preview guard script (`previewGuard.ts`, the same file the
 *        backend puts in front of every folder page): in the opaque origin
 *        reading `localStorage`, `sessionStorage` or `document.cookie` throws
 *        a SecurityError, and a game that reads its high score on its first
 *        line never binds a click (round-1 user test, snake.html). The guard
 *        gives the page stand-ins that live in memory only — nothing is
 *        stored, nothing reaches MC, the sandbox stays as it is. It also
 *        posts one fixed message (`{ mcPreview: "page-error" }`) when the
 *        page still throws; MC then shows a hint in its own chrome below the
 *        frame. The message carries no text of the page, and MC only takes
 *        it from this frame's window — a page sending it on purpose can do
 *        no more than show that hint.
 *
 * Known limits — what the sandbox does NOT take away (checked in Chromium
 * and WebKit, the Safari engine; not on a real iPhone):
 *  - Once started, a page that never yields (an endless loop, or markup that
 *    expands without end) freezes MC's tab — the frame shares MC's process.
 *    A reload brings MC back, and the page then waits for a tap again. The
 *    installed app (standalone, no reload control) has to be closed and
 *    opened again.
 *  - In WebKit a running page can step the TAB's history: `history.back()` or
 *    `history.go(-n)` leaves MC for the page before it, or steps back through
 *    MC's own routes. It can only reach existing history entries, never a URL
 *    of its choice, and no sandbox flag stops it. Chromium blocks it.
 *  - The page shares the tab's history: an in-page `#link` or
 *    `history.pushState` adds entries, so Back first steps through them.
 *    They stay even after the frame is removed (30 pushes → +30 entries,
 *    in both engines), so remounting would not help; browsers throttle a
 *    page that floods the history.
 *  - The page can learn MC's ADDRESS (not its data): its script can read
 *    `location.ancestorOrigins`, which lists MC's origin whatever the
 *    referrer policy says. In WebKit even a page without scripts can: its
 *    own later `<meta name="referrer" content="unsafe-url">` wins over the
 *    guard's no-referrer, and its requests then carry MC's origin as
 *    Referer. Chromium keeps no-referrer.
 *  - Once started, the page loads its https: styles, fonts and frames (and
 *    https: images in the folder-URL path), so those hosts see that it was
 *    opened, when, and from which address and browser.
 *  - Data the page has can leave: through an allowed https: image, script or
 *    frame URL, or by navigating its own frame. `connect-src 'none'` only
 *    stops the page's own fetch/XHR/WebSocket. Hence the label: what the
 *    operator types into the page can be sent out.
 *  - In WebKit the page's requests to MC carry MC's session cookie. The
 *    backend does not take that cookie as a login for a cross-site
 *    subrequest (`_cookie_allowed` in backend/app/auth.py, by Fetch
 *    Metadata). Over plain http on an address other than localhost (a LAN
 *    or tailnet IP) browsers send no Fetch Metadata: there only the CSP
 *    keeps the page's images and scripts off MC (http: is no source), and a
 *    navigation of the page's own frame to MC is not covered. The page can
 *    never read MC's answers (opaque origin, no CORS for it).
 *
 * Shared by every FilePreview caller (task deliverables, folder deliverables,
 * the workspace tab, the Files page), so the boundary is the same everywhere.
 */
import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { useTranslations } from "next-intl";
import { AlertTriangle, Code2, Eye, Loader2, Maximize2, Play, ShieldAlert, X, type LucideIcon } from "lucide-react";
import { C } from "@/lib/colors";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import { PREVIEW_GUARD_SCRIPT } from "./previewGuard";

/** The ONLY sandbox token the running frame gets. Tests pin it exactly. */
export const HTML_PREVIEW_SANDBOX = "allow-scripts";

/** CSP every previewed page runs under (see the file comment). */
export const HTML_PREVIEW_CSP = [
  "default-src 'none'",
  "script-src 'unsafe-inline' 'unsafe-eval' https: data: blob:",
  "style-src 'unsafe-inline' https: data:",
  "img-src https: data: blob:",
  "font-src https: data:",
  "media-src https: data: blob:",
  "frame-src https:",
  "connect-src 'none'",
  "form-action 'none'",
].join("; ");

const GUARD_HEAD =
  '<base href="about:srcdoc">' +
  '<meta name="referrer" content="no-referrer">' +
  `<meta http-equiv="Content-Security-Policy" content="${HTML_PREVIEW_CSP}">` +
  `<script>${PREVIEW_GUARD_SCRIPT}</script>`;

/** What the preview guard posts when the page throws (see the file comment). */
const PAGE_ERROR = "page-error";

/**
 * The page with the guard head in FRONT of everything it brings (doctype,
 * comments, a script before <head>), so nothing of the page runs before it.
 *
 * Nothing is scanned: a srcdoc document is never in quirks mode (HTML spec,
 * "initial" insertion mode — the quirks rules skip iframe srcdoc documents),
 * so the page's doctype need not come first. Checked in Chromium and WebKit:
 * with the guard before an HTML 4.01 Transitional doctype the page stays in
 * standards mode (CSS1Compat), the CSP meta sits in <head> and is enforced,
 * and the page's own `<html lang>`, `<title>` and styles still apply.
 */
export function buildPreviewDocument(html: string): string {
  return GUARD_HEAD + html;
}

// ── Does the page need the files next to it? ───────────────────────────────

/**
 * A reference that resolves into the page's own folder: `style.css`,
 * `img/a.png`, `../shared/x.js`, `about.html`. Not: `#anchors`, `?query`,
 * any `scheme:` (https:, data:, mailto:, javascript:), `//host` and
 * `/root` paths — the last two point at a host or at MC's origin, never at
 * the folder.
 */
function isFolderRef(raw: string): boolean {
  const v = raw.trim();
  if (!v || v.startsWith("#") || v.startsWith("?") || v.startsWith("/")) return false;
  return !/^[a-z][a-z0-9+.-]*:/i.test(v);
}

/** `url(…)` and `@import "…"` targets in CSS text. A forward-only scan: each
 *  step moves on, so it stays linear on any input (no regex backtracking). */
function cssHasFolderRef(css: string): boolean {
  const lower = css.toLowerCase();
  for (let i = lower.indexOf("url("); i !== -1; ) {
    const end = css.indexOf(")", i + 4);
    if (end === -1) break; // no ")" left: no later url( can close either
    const inner = css.slice(i + 4, end).trim();
    const target = inner.length >= 2 && (inner[0] === '"' || inner[0] === "'") && inner.endsWith(inner[0])
      ? inner.slice(1, -1)
      : inner;
    if (isFolderRef(target)) return true;
    i = lower.indexOf("url(", end + 1);
  }
  for (let i = lower.indexOf("@import"); i !== -1; i = lower.indexOf("@import", i + 7)) {
    let j = i + 7;
    while (j < css.length && " \t\n\r\f".includes(css[j])) j++;
    const quote = css[j];
    if (quote !== '"' && quote !== "'") continue; // url() form: covered above
    const end = css.indexOf(quote, j + 1);
    if (end !== -1 && isFolderRef(css.slice(j + 1, end))) return true;
  }
  return false;
}

const URL_ATTRS = ["src", "href", "xlink:href", "poster", "data"] as const;

/**
 * Does this page load files from its own folder (stylesheet, image, script,
 * another page of the site, a module import)? Then it needs its folder URL;
 * a srcdoc frame would show it without them.
 *
 * Parsed with DOMParser: an inert document — no script runs, nothing loads.
 * A script that builds file URLs at run time (`img.src = "a.png"`) is not
 * seen; a page that needs it and has no other reference stays on srcdoc.
 */
export function hasFolderRefs(html: string): boolean {
  if (!html || typeof DOMParser === "undefined") return false;
  const doc = new DOMParser().parseFromString(html, "text/html");
  for (const el of Array.from(doc.querySelectorAll("*"))) {
    for (const name of URL_ATTRS) {
      const v = el.getAttribute(name);
      if (v !== null && isFolderRef(v)) return true;
    }
    const srcset = el.getAttribute("srcset");
    if (srcset && srcset.split(",").some((c) => isFolderRef(c.trim().split(/\s+/)[0] ?? ""))) return true;
    const style = el.getAttribute("style");
    if (style && cssHasFolderRef(style)) return true;
  }
  for (const style of Array.from(doc.querySelectorAll("style"))) {
    if (cssHasFolderRef(style.textContent ?? "")) return true;
  }
  // Module imports (`import x from "./lib.js"`, `import("../a.js")`) — a
  // browser only resolves relative module specifiers that start with ./ or ../
  for (const script of Array.from(doc.querySelectorAll("script:not([src])"))) {
    const code = script.textContent ?? "";
    if (/["'`]\.\.?\//.test(code)) return true;
  }
  return false;
}

// ── Sandboxed frame ────────────────────────────────────────────────────────

/**
 * How long the loading state may cover the frame at most. `load` waits for
 * every subresource — one stalled CDN image or font would otherwise leave an
 * opaque "Loading page…" over a page that rendered long ago.
 */
export const HTML_PREVIEW_LOADING_CAP_MS = 2000;

/**
 * How long minting the folder URL may take before the page goes in as
 * srcdoc after all (without its files, but visible). A request that never
 * answers — a stalled DB pool, a lost connection — would otherwise leave
 * the spinner up forever: the loading cap only starts with the frame.
 */
export const HTML_PREVIEW_MINT_TIMEOUT_MS = 5000;

/** Mints the signed folder URL of a multi-file page (see the file comment). */
export type FolderUrl = () => Promise<string>;

/** Where the frame's page comes from: still asking for the folder URL,
 *  the folder URL, or the srcdoc. */
type FrameSource = { kind: "minting" } | { kind: "url"; url: string } | { kind: "srcdoc" };
/** The page a frame shows: its source and document (both kept by identity). */
type FramePage = { source: FrameSource; doc: string };

function SandboxedFrame({ doc, title, folderUrl }: { doc: string; title: string; folderUrl?: FolderUrl }) {
  const t = useTranslations("filePreview.html");
  const wantsFolder = folderUrl !== undefined;
  const [source, setSource] = useState<FrameSource>(wantsFolder ? { kind: "minting" } : { kind: "srcdoc" });

  // The parent hands in a new inline function on every render; the URL is
  // minted once per page (and once more for each fullscreen copy) — through
  // the latest function, never per render.
  const folderUrlRef = useRef(folderUrl);
  useLayoutEffect(() => {
    folderUrlRef.current = folderUrl;
  });
  useEffect(() => {
    const mint = folderUrlRef.current;
    if (!wantsFolder || !mint) {
      setSource((s) => (s.kind === "srcdoc" ? s : { kind: "srcdoc" }));
      return;
    }
    let active = true;
    // First answer wins: the URL, a refusal, or the timeout. A late URL
    // after the timeout does not swap the page under the reader.
    const settle = (next: FrameSource) => {
      if (!active) return;
      active = false;
      window.clearTimeout(timeout);
      setSource(next);
    };
    const timeout = window.setTimeout(() => settle({ kind: "srcdoc" }), HTML_PREVIEW_MINT_TIMEOUT_MS);
    setSource((s) => (s.kind === "minting" ? s : { kind: "minting" }));
    mint().then(
      (url) => settle({ kind: "url", url }),
      () => settle({ kind: "srcdoc" }), // no folder view: the page without its files
    );
    return () => {
      active = false;
      window.clearTimeout(timeout);
    };
  }, [doc, wantsFolder]);

  const [loaded, setLoaded] = useState(false);
  useEffect(() => {
    setLoaded(false);
    if (source.kind === "minting") return; // the cap starts with the frame
    const cap = window.setTimeout(() => setLoaded(true), HTML_PREVIEW_LOADING_CAP_MS);
    return () => window.clearTimeout(cap);
  }, [doc, source]);

  // The guard's "page-error" — only from THIS frame's window, only the one
  // fixed word (file comment). It belongs to the page that sent it: stays
  // until dismissed, and goes when the frame loads another page (another
  // source or document — round-2 r1 NICE-11).
  const frameRef = useRef<HTMLIFrameElement>(null);
  const framePageRef = useRef<FramePage>({ source, doc });
  useLayoutEffect(() => {
    framePageRef.current = { source, doc };
  });
  const [pageErrorOf, setPageErrorOf] = useState<FramePage | null>(null);
  const pageError = pageErrorOf !== null && pageErrorOf.source === source && pageErrorOf.doc === doc;
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      const own = frameRef.current?.contentWindow;
      if (!own || e.source !== own) return;
      const data = e.data as { mcPreview?: unknown } | null;
      if (data && typeof data === "object" && data.mcPreview === PAGE_ERROR) setPageErrorOf(framePageRef.current);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);

  // The frame's own box, then MC's hint row under it: the hint takes its
  // height from the frame and never lies over the page's bottom edge, where
  // games put their touch controls.
  return (
    <div className="absolute inset-0 flex flex-col">
      <div className="relative flex-1 min-h-0">
        {source.kind !== "minting" && (
          <iframe
            // A new element when the source changes: an iframe with both src
            // and srcdoc would show the srcdoc.
            key={source.kind === "url" ? source.url : "srcdoc"}
            ref={frameRef}
            title={title}
            sandbox={HTML_PREVIEW_SANDBOX}
            {...(source.kind === "url" ? { src: source.url } : { srcDoc: doc })}
            referrerPolicy="no-referrer"
            onLoad={() => setLoaded(true)}
            className="absolute inset-0 block w-full h-full border-0"
            // The page's own ground, as in a browser tab: a page without a
            // background is white (the system colour Canvas), a page that asks
            // for a dark scheme gets a dark canvas from the browser.
            style={{ colorScheme: "light", background: "Canvas" }}
          />
        )}
        {!loaded && (
          <div
            role="status"
            className="absolute inset-0 flex items-center justify-center gap-2 text-xs"
            style={{ background: C.bgDeep, color: C.textMuted }}
          >
            <Loader2 size={16} className="animate-spin" aria-hidden="true" />
            {t("loading")}
          </div>
        )}
      </div>
      {pageError && <PageErrorHint onDismiss={() => setPageErrorOf(null)} />}
    </div>
  );
}

/**
 * MC's own row below the frame when the page reported an error: the
 * operator sees that the page broke, not a page that silently does nothing.
 * The frame gives up the row's height; nothing of the page is covered. Fixed text — the page's own error text never shows here.
 */
function PageErrorHint({ onDismiss }: { onDismiss: () => void }) {
  const t = useTranslations("filePreview.html");
  return (
    <div
      role="status"
      data-testid="html-preview-page-error"
      className="shrink-0 flex items-start gap-2 pl-3 pr-1 py-1 text-xs"
      style={{ background: C.bgSurface, borderTop: `1px solid ${C.border}`, color: C.textSecondary }}
    >
      <AlertTriangle size={14} className="shrink-0 mt-3" style={{ color: C.warning }} aria-hidden="true" />
      <p className="flex-1 min-w-0 py-2">{t("pageError")}</p>
      <button
        type="button"
        onClick={onDismiss}
        aria-label={t("dismissPageError")}
        title={t("dismissPageError")}
        className="inline-flex items-center justify-center shrink-0 min-h-11 min-w-11 rounded-md cursor-pointer transition-colors"
        style={{ color: C.textSecondary }}
        onMouseEnter={(e) => (e.currentTarget.style.color = C.textPrimary)}
        onMouseLeave={(e) => (e.currentTarget.style.color = C.textSecondary)}
      >
        <X size={16} aria-hidden="true" />
      </button>
    </div>
  );
}

// ── Before the tap ─────────────────────────────────────────────────────────

/**
 * What the box shows before the tap: the "Run page" button and one line on
 * why — and NO frame. Nothing of the page is parsed here: a still with
 * scripts off was not enough, because pure markup can freeze MC and the
 * page's images and styles already reach the hosts it picks (file comment).
 */
function RunPanel({ onRun }: { onRun: () => void }) {
  const t = useTranslations("filePreview.html");
  return (
    <div className="flex flex-col items-center justify-center gap-2 h-full min-h-40 px-4 py-8 text-center">
      <button
        type="button"
        onClick={onRun}
        className="inline-flex items-center justify-center gap-2 min-h-11 px-4 rounded-md text-sm font-medium cursor-pointer transition-colors"
        style={{ background: C.accent, color: C.onAccent }}
        onMouseEnter={(e) => (e.currentTarget.style.background = C.accentHover)}
        onMouseLeave={(e) => (e.currentTarget.style.background = C.accent)}
      >
        <Play size={16} aria-hidden="true" />
        {t("run")}
      </button>
      <p className="text-xs" style={{ color: C.textSecondary }}>
        {t("runHint")}
      </p>
    </div>
  );
}

/** The Run button before the tap, the running page after it. */
function PageFrame({
  doc,
  name,
  running,
  onRun,
  folderUrl,
}: {
  doc: string;
  name: string;
  running: boolean;
  onRun: () => void;
  folderUrl?: FolderUrl;
}) {
  const t = useTranslations("filePreview.html");
  // The frame (and with it the folder-URL mint) only exists after the tap.
  return running ? (
    <SandboxedFrame doc={doc} title={t("frameTitle", { name })} folderUrl={folderUrl} />
  ) : (
    <RunPanel onRun={onRun} />
  );
}

/**
 * "Agent page · isolated preview – never enter passwords here". MC's own
 * chrome, outside the frame: the page can fake a login form inside its
 * frame, but it cannot paint over this line.
 */
function IsolationLabel() {
  const t = useTranslations("filePreview.html");
  return (
    <p className="flex items-start gap-2 text-xs" style={{ color: C.textSecondary }}>
      <ShieldAlert size={14} className="shrink-0 my-px" style={{ color: C.warning }} aria-hidden="true" />
      <span>{t("isolationLabel")}</span>
    </p>
  );
}

// ── Preview / Code switch ──────────────────────────────────────────────────

type View = "preview" | "code";
const VIEWS: { id: View; icon: LucideIcon }[] = [
  { id: "preview", icon: Eye },
  { id: "code", icon: Code2 },
];

function ViewSwitch({ view, onChange }: { view: View; onChange: (v: View) => void }) {
  const t = useTranslations("filePreview.html");
  const refs = useRef<Record<View, HTMLButtonElement | null>>({ preview: null, code: null });

  function onKey(e: KeyboardEvent<HTMLButtonElement>, current: View) {
    const step = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowUp" ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const i = VIEWS.findIndex((v) => v.id === current);
    const next = VIEWS[(i + step + VIEWS.length) % VIEWS.length].id;
    onChange(next);
    refs.current[next]?.focus();
  }

  return (
    <div
      role="radiogroup"
      aria-label={t("viewLabel")}
      className="inline-flex rounded-full p-1"
      style={{ border: `1px solid ${C.border}` }}
    >
      {VIEWS.map(({ id, icon: Icon }) => {
        const active = id === view;
        return (
          <button
            key={id}
            ref={(el) => { refs.current[id] = el; }}
            type="button"
            role="radio"
            aria-checked={active}
            tabIndex={active ? 0 : -1}
            onClick={() => onChange(id)}
            onKeyDown={(e) => onKey(e, id)}
            className="inline-flex items-center gap-2 min-h-11 md:min-h-8 px-3 rounded-full text-sm cursor-pointer transition-colors"
            style={{
              background: active ? C.bgElevated : "transparent",
              color: active ? C.textPrimary : C.textSecondary,
            }}
          >
            <Icon size={14} aria-hidden="true" />
            {t(id)}
          </button>
        );
      })}
    </div>
  );
}

// ── Fullscreen ─────────────────────────────────────────────────────────────

/**
 * Esc for the topmost layer only. The fullscreen view opens over dialogs that
 * close on Esc themselves (the task modal, slide-over panels — all through
 * `useEscapeKey`, a window listener in the bubble phase that was bound
 * before this one). A second bubble listener cannot keep them from firing,
 * so this one listens in the CAPTURE phase on window — the first stop of
 * every key event — and stops the event there: one Esc closes one layer.
 *
 * Bound once, calling the latest handler through a ref, like `useEscapeKey`:
 * re-binding per render can lose a real key press mid-dispatch (see there).
 */
function useTopLayerEscape(onEscape: () => void) {
  const handlerRef = useRef(onEscape);
  useLayoutEffect(() => {
    handlerRef.current = onEscape;
  });

  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      handlerRef.current();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, []);
}

function FullscreenView({
  doc,
  name,
  running,
  onRun,
  folderUrl,
  onClose,
}: {
  doc: string;
  name: string;
  running: boolean;
  onRun: () => void;
  folderUrl?: FolderUrl;
  onClose: () => void;
}) {
  const t = useTranslations("filePreview.html");
  const closeRef = useRef<HTMLButtonElement>(null);
  useBodyScrollLock(true);

  // Focus moves into the dialog and back to the opening button afterwards.
  useEffect(() => {
    const before = document.activeElement as HTMLElement | null;
    closeRef.current?.focus();
    return () => before?.focus?.();
  }, []);

  // Escape closes — while focus is in MC. Inside the page the page owns the
  // keyboard (a sandboxed frame never hands keys up), so the close button
  // stays visible at all times.
  useTopLayerEscape(onClose);

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label={t("fullscreenTitle", { name })}
      className="fixed inset-0 z-[200] flex flex-col"
      style={{ background: C.bgDeep }}
    >
      {/* MC's chrome: the label and which file this is. The page below can
          fill the rest of the screen, never this bar. */}
      <div
        className="flex items-center gap-2 pl-4 pr-2 pt-safe shrink-0"
        style={{ borderBottom: `1px solid ${C.border}` }}
      >
        <div className="flex-1 min-w-0 flex flex-col gap-1 py-2">
          <IsolationLabel />
          <span className="truncate font-mono text-xs" style={{ color: C.textMuted }}>
            {name}
          </span>
        </div>
        <button
          ref={closeRef}
          type="button"
          onClick={onClose}
          aria-label={t("closeFullscreen")}
          title={t("closeFullscreen")}
          className="inline-flex items-center justify-center shrink-0 min-h-11 min-w-11 rounded-md cursor-pointer transition-colors"
          style={{ color: C.textSecondary }}
          onMouseEnter={(e) => (e.currentTarget.style.color = C.textPrimary)}
          onMouseLeave={(e) => (e.currentTarget.style.color = C.textSecondary)}
        >
          <X size={20} aria-hidden="true" />
        </button>
      </div>
      <div className="relative flex-1 min-h-0">
        <PageFrame doc={doc} name={name} running={running} onRun={onRun} folderUrl={folderUrl} />
      </div>
    </div>,
    document.body,
  );
}

// ── Main ───────────────────────────────────────────────────────────────────

interface HtmlPreviewProps {
  /** The page source (already fetched with the Bearer header). */
  html: string;
  /** File name, for the frame title and the fullscreen header. */
  name: string;
  /** The source view for the "Code" switch (FilePreview's code renderer). */
  code: ReactNode;
  /** Deliverables only: mints the signed URL of the page's folder, used when
   *  the page links files next to it (see the file comment). Without it —
   *  workspace tab, Files page — every page goes in as srcdoc. */
  folderUrl?: FolderUrl;
}

export function HtmlPreview({ html, name, code, folderUrl }: HtmlPreviewProps) {
  const t = useTranslations("filePreview.html");
  const [view, setView] = useState<View>("preview");
  const [fullscreen, setFullscreen] = useState(false);
  const doc = useMemo(() => buildPreviewDocument(html), [html]);
  // Only scanned where a folder URL exists at all (deliverables).
  const canServeFolder = folderUrl !== undefined;
  const needsFolder = useMemo(() => canServeFolder && hasFolderRefs(html), [html, canServeFolder]);
  const frameFolderUrl = needsFolder ? folderUrl : undefined;

  // Click to run: the document the operator started, or null. Bound to the
  // document itself, so other content — the same component handed another
  // file — arrives with the Run button and never inherits the tap.
  const [runningDoc, setRunningDoc] = useState<string | null>(null);
  const running = runningDoc === doc;
  const run = () => setRunningDoc(doc);

  function changeView(next: View) {
    setView(next);
    // The code view unmounts the page; back on the preview it waits for
    // the next tap again.
    if (next !== "preview") setRunningDoc(null);
  }

  return (
    <div data-region="html-preview">
      <div className="flex items-center justify-between gap-2 mb-2">
        <ViewSwitch view={view} onChange={changeView} />
        {view === "preview" && (
          <button
            type="button"
            onClick={() => setFullscreen(true)}
            className="inline-flex items-center gap-2 min-h-11 md:min-h-8 px-3 rounded-md text-sm cursor-pointer transition-colors"
            style={{ color: C.textSecondary }}
            onMouseEnter={(e) => (e.currentTarget.style.color = C.textPrimary)}
            onMouseLeave={(e) => (e.currentTarget.style.color = C.textSecondary)}
          >
            <Maximize2 size={14} aria-hidden="true" />
            {t("fullscreen")}
          </button>
        )}
      </div>

      {view === "preview" ? (
        <div className="rounded-dense overflow-hidden" style={{ border: `1px solid ${C.border}` }}>
          <div className="px-3 py-2" style={{ background: C.bgSurface, borderBottom: `1px solid ${C.border}` }}>
            <IsolationLabel />
          </div>
          {/* Running: 60 % of the screen on a phone, never so small that a
              page is a strip. Before the tap only the Run button: a short box,
              nothing empty to scroll past. */}
          <div
            className={`relative w-full ${running ? "h-[60vh] min-h-[320px] max-h-[720px]" : "min-h-40"}`}
          >
            {/* One copy of the page (or of the Run button) at a time: while
                the fullscreen view is open the inline one is unmounted, the
                box keeps its height so the page underneath does not jump. */}
            {!fullscreen && <PageFrame doc={doc} name={name} running={running} onRun={run} folderUrl={frameFolderUrl} />}
          </div>
        </div>
      ) : (
        code
      )}

      {fullscreen && (
        <FullscreenView
          doc={doc}
          name={name}
          running={running}
          onRun={run}
          folderUrl={frameFolderUrl}
          onClose={() => setFullscreen(false)}
        />
      )}
    </div>
  );
}
