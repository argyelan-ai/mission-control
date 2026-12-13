"use client";

/**
 * MarkdownContent — the one markdown renderer of the chat surfaces.
 *
 * Until the group chat (ADR-075) it lived as a local function in ChatMessage.tsx.
 * The group room renders the same content (agent contributions, lead synthesis,
 * result document) and should not look different from the 1:1 chat —
 * a second copy would be exactly the drift that can no longer be found later.
 * Behaviour unchanged; ChatMessage now imports from here.
 */
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { createContext, useContext } from "react";
import { C } from "@/lib/colors";

// ── Markdown renderer — grew out of LegacyMemoryPage's `MarkdownContent`
// (same look for headings, tables, code). One deliberate divergence: the chat
// fence carries its own horizontal scroller on the <pre> (below), because the
// chat is the surface where a wide block can push the whole transcript
// sideways on a phone; the memory page renders inside desktop scrollers.
//
// `compact` is the user-bubble register. Dispatch briefs are full documents
// with h1/h2 sections, and rendering them at document scale inside a chat
// bubble turned the operator's own message into the loudest thing on screen —
// louder than the agent's answer, which is what the reader came for. Compact
// flattens every heading to one weighted body step and drops the display
// rhythm; the content is unchanged, only its volume. ────────────────────────

// A fenced block (<pre><code>) is CODE, whether or not it carries a language tag
// — "```" without a tag is the normal case in everyday agent use. Via the
// context the <code> learns this and renders without inline-pill styling;
// the <pre> itself is the block box and the horizontal scroller.
const InCodeBlock = createContext(false);

// The element map is built ONCE per register at module level, never inside
// the render. react-markdown uses each entry as a component TYPE; an inline
// object literal made new function identities on every render, so React saw
// a different type each time and unmounted and remounted the whole rendered
// message. The chat re-renders on every stream tick and every poll (every few
// seconds even when idle), and a remount throws away the text nodes a
// selection is anchored in: a drag-selection or the iOS long-press selection
// vanished under the finger, so chat text could hardly be copied (operator
// finding 13.12.2026; measured on main: a selection was gone after ~7 s idle).
function buildComponents(compact: boolean): Components {
  const headingClass = compact ? "text-[14px] font-semibold mb-1 mt-2.5" : null;
  return {
    // Headings carry their level in COLOUR, not only in
    // size — just as Claude Code does in the terminal. Three equally
    // coloured levels read in a long answer as a single
    // level, and the outline is lost (operator request
    // 01.09.2026). The accent colour leads, then two text levels.
    h1: ({ children }) => <h1 className={headingClass ?? "text-lg font-bold mb-3 mt-4"} style={{ color: C.accent }}>{children}</h1>,
    h2: ({ children }) => <h2 className={headingClass ?? "text-base font-semibold mb-2 mt-4"} style={{ color: "var(--color-text-primary)" }}>{children}</h2>,
    h3: ({ children }) => <h3 className={headingClass ?? "text-sm font-semibold mb-1.5 mt-3"} style={{ color: "var(--color-text-secondary)" }}>{children}</h3>,
    // Leading is set here rather than inherited: `leading-relaxed` (1.625)
    // used to win over the container's value, so the reading measure and
    // the line spacing disagreed.
    p: ({ children }) => (
      <p
        className={compact ? "mb-2 leading-[1.6]" : "mb-3 leading-[1.7]"}
        style={{ color: compact ? "var(--color-text-secondary)" : "var(--color-text-body)" }}
      >
        {children}
      </p>
    ),
    ul: ({ children }) => (
      <ul
        className={compact ? "mb-2 pl-4 space-y-1" : "mb-3 pl-4 space-y-1.5"}
        style={{ color: compact ? "var(--color-text-secondary)" : "var(--color-text-body)" }}
      >
        {children}
      </ul>
    ),
    ol: ({ children }) => (
      <ol
        className={compact ? "mb-2 pl-4 space-y-1 list-decimal" : "mb-3 pl-4 space-y-1.5 list-decimal"}
        style={{ color: compact ? "var(--color-text-secondary)" : "var(--color-text-body)" }}
      >
        {children}
      </ol>
    ),
    li: ({ children }) => (
      <li className={compact ? "text-[14px] leading-[1.6] list-disc" : "text-[14px] leading-[1.7] list-disc"}>
        {children}
      </li>
    ),
    pre: ({ children }) => (
      // The scroller sits here, not on the <code>: a fenced block
      // without a language tag never reaches the inline branch as "isBlock" —
      // and a <pre> without its own scroller drags the whole transcript
      // sideways with `white-space: pre`, even though its lines contain only
      // spaces (operator finding 19.09.2026, iPhone:
      // scrollWidth 568 vs clientWidth 390). overflow-wrap does not help in a
      // <pre> — no wrap point, no line break.
      <InCodeBlock.Provider value={true}>
        <pre
          className="block px-4 py-3 rounded-dense text-xs font-mono mb-3 overflow-x-auto"
          // Code is reading content, not a signal: neutral text tone, so a
          // code-heavy answer stays calm (operator request 28.11.2026).
          style={{ background: "var(--color-bg-elevated)", color: C.textPrimary, border: "1px solid var(--color-border)" }}
        >
          {children}
        </pre>
      </InCodeBlock.Provider>
    ),
    code: ({ children, className }) => {
      return useContext(InCodeBlock) ? (
        <code className="block text-xs font-mono" style={{ color: C.textPrimary }}>
          {children}
        </code>
      ) : (
        // `overflow-wrap: anywhere` is load-bearing, not cosmetic: inline
        // code in a transcript is usually an unbreakable token (a path, a
        // flag, a container name). At 390px those ran past the right edge
        // and — since the page itself must never scroll sideways — got
        // clipped, so the end of the identifier was simply unreadable.
        // Neutral veil (chat elements redesign 01.12.2026): code is
        // reading content, never an accent tint.
        <code className="px-1.5 py-0.5 rounded-sm text-xs font-mono"
          style={{ background: C.bgHover, color: C.textPrimary, overflowWrap: "anywhere" }}>
          {children}
        </code>
      );
    },
    // Tables scroll in their own box: a wide table must not
    // push the page sideways (guaranteed on a phone otherwise).
    table: ({ children }) => (
      <div className="mb-3 overflow-x-auto" style={{ border: `1px solid ${C.border}`, borderRadius: "var(--radius-md, 6px)" }}>
        <table className="w-full text-[13px]" style={{ borderCollapse: "collapse" }}>{children}</table>
      </div>
    ),
    thead: ({ children }) => (
      <thead style={{ background: "var(--color-bg-elevated)" }}>{children}</thead>
    ),
    th: ({ children }) => (
      <th className="px-3 py-2 text-left font-semibold" style={{ color: "var(--color-text-primary)", borderBottom: `1px solid ${C.border}` }}>{children}</th>
    ),
    td: ({ children }) => (
      <td className="px-3 py-2 align-top" style={{ color: "var(--color-text-body)", borderTop: `1px solid ${C.borderSubtle}` }}>{children}</td>
    ),
    del: ({ children }) => (
      <del style={{ color: "var(--color-text-secondary)" }}>{children}</del>
    ),
    blockquote: ({ children }) => (
      // A quiet left rule in the neutral line tone — no coloured box,
      // no fill (chat elements redesign 01.12.2026).
      <blockquote className="pl-3 mb-3" style={{ borderLeft: `2px solid ${C.border}`, color: "var(--color-text-secondary)" }}>
        {children}
      </blockquote>
    ),
    strong: ({ children }) => <strong className="font-semibold" style={{ color: "var(--color-text-primary)" }}>{children}</strong>,
    hr: () => <hr className={compact ? "my-2.5" : "my-4"} style={{ borderColor: "var(--color-border)" }} />,
    a: ({ href, children }) => (
      // Same reason as inline code: a bare URL is one long token.
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        className="underline"
        style={{ color: C.accent, overflowWrap: "anywhere" }}
      >
        {children}
      </a>
    ),
  };
}

const FULL_COMPONENTS = buildComponents(false);
const COMPACT_COMPONENTS = buildComponents(true);

const REMARK_PLUGINS = [remarkGfm];

export function MarkdownContent({ content, compact = false }: { content: string; compact?: boolean }) {
  return (
    <ReactMarkdown
      // Without GFM react-markdown knows neither tables nor ~~strikethrough~~
      // nor task lists — the pipe rows of a table ended up as
      // running text in the chat (operator finding 01.09.2026). Agents write
      // their results often as a table; that is no side note.
      remarkPlugins={REMARK_PLUGINS}
      components={compact ? COMPACT_COMPONENTS : FULL_COMPONENTS}
    >
      {content}
    </ReactMarkdown>
  );
}
