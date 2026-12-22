"use client";

/**
 * The agent's words: Markdown in Style A. Same renderer and the same rules as
 * the old chat's `MarkdownContent` (its palette is the old one): elements are
 * built once at module level so a re-render never remounts text somebody is
 * selecting, and code and tables scroll in themselves, never the page.
 */
import { createContext, memo, useContext, useMemo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { closeDanglingMarkdown, splitStableMarkdown } from "@/components/chat/streamingMarkdown";
import { useSmoothReveal } from "@/components/chat/useSmoothReveal";

const InPre = createContext(false);

function Code({ children }: { children?: React.ReactNode }) {
  if (useContext(InPre)) return <code>{children}</code>;
  return <code className="rounded-sm bg-ui-muted px-1 py-px font-mono text-sm wrap-anywhere">{children}</code>;
}

const COMPONENTS: Components = {
  h1: ({ children }) => <h3 className="text-lg font-semibold tracking-tight">{children}</h3>,
  h2: ({ children }) => <h3 className="text-base font-semibold">{children}</h3>,
  h3: ({ children }) => <h4 className="text-base font-medium">{children}</h4>,
  h4: ({ children }) => <h5 className="text-sm font-medium">{children}</h5>,
  p: ({ children }) => <p>{children}</p>,
  ul: ({ children }) => <ul className="flex list-disc flex-col gap-1 pl-5 marker:text-ui-muted-foreground">{children}</ul>,
  ol: ({ children, start }) => <ol start={start} className="flex list-decimal flex-col gap-1 pl-6 marker:text-ui-muted-foreground">{children}</ol>,
  pre: ({ children }) => (
    <InPre.Provider value={true}>
      <pre tabIndex={0} className="overflow-x-auto rounded-md hairline bg-ui-card px-3 py-2 font-mono text-xs leading-relaxed">{children}</pre>
    </InPre.Provider>
  ),
  code: Code,
  table: ({ children }) => (
    <div tabIndex={0} role="group" className="overflow-x-auto rounded-md hairline">
      <table className="w-full text-sm wrap-normal [&_code]:wrap-normal">{children}</table>
    </div>
  ),
  th: ({ children }) => <th className="min-w-16 hairline-b bg-ui-card px-3 py-2 text-left font-medium">{children}</th>,
  td: ({ children }) => <td className="hairline-b px-3 py-2 align-top">{children}</td>,
  blockquote: ({ children }) => <blockquote className="flex flex-col gap-3 border-l-2 pl-3 text-ui-muted-foreground">{children}</blockquote>,
  hr: () => <hr className="hairline-t" />,
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2 wrap-anywhere">
      {children}
    </a>
  ),
};
// An address in the agent's text is not fetched by itself: opening the chat
// would tell its owner so, and could carry out whatever stands in the address.
COMPONENTS.img = ({ src, alt }) => (typeof src === "string" ? <a href={src} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2 wrap-anywhere">{alt || src}</a> : null);
const PLUGINS = [remarkGfm];

const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <ReactMarkdown remarkPlugins={PLUGINS} components={COMPONENTS}>
      {text}
    </ReactMarkdown>
  );
});

const BOX = "flex min-w-0 flex-col gap-3 text-base leading-relaxed wrap-anywhere";

function Growing({ text }: { text: string }) {
  const shown = useSmoothReveal(text);
  // Finished blocks are parsed once; only the block being written is redone.
  const { stable, tail } = useMemo(() => splitStableMarkdown(shown), [shown]);
  return (
    <>
      {stable ? <Markdown text={stable} /> : null}
      <Markdown text={closeDanglingMarkdown(tail)} />
    </>
  );
}

export function Prose({ text, growing = false }: { text: string; growing?: boolean }) {
  return <div className={BOX}>{growing ? <Growing text={text} /> : <Markdown text={text} />}</div>;
}
