"use client";

/**
 * The agent's words: Markdown in Style A. Same renderer and the same rules as
 * the old chat's `MarkdownContent` (its palette is the old one): elements are
 * built once at module level so a re-render never remounts text somebody is
 * selecting, and code and tables scroll in themselves, never the page.
 */
import { createContext, memo, useContext, useId, useMemo } from "react";
import { useTranslations } from "next-intl";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkBreaks from "remark-breaks";
import remarkGfm from "remark-gfm";
import { closeDanglingMarkdown, splitStableMarkdown } from "@/lib/streamingMarkdown";
import { plainProse } from "@/lib/chatCore/steps";
import { useSmoothReveal } from "@/hooks/useSmoothReveal";

const InPre = createContext(false);

function Code({ children }: { children?: React.ReactNode }) {
  if (useContext(InPre)) return <code>{children}</code>;
  return <code className="rounded-sm bg-ui-muted px-1 py-px font-mono text-sm wrap-anywhere">{children}</code>;
}

type Node = { type: string; value?: string; properties?: { alt?: unknown }; children?: Node[] };
/** The words of a link, a picture in it by its description. */
const textOf = (n: unknown): string => {
  const { type, value, properties, children } = (n ?? {}) as Node;
  return type === "text" ? (value ?? "") : typeof properties?.alt === "string" ? properties.alt : (children ?? []).map(textOf).join("");
};

/** Where a link leads, in a word: the host, or the place in this app. */
function goalOf(href: string): string | null {
  try {
    const url = new URL(href, window.location.origin);
    if (url.protocol === "mailto:") return url.pathname;
    return url.origin === window.location.origin ? url.pathname : url.host;
  } catch {
    return null;
  }
}

const InLink = createContext(false);
/**
 * A link says where it leads, unless its own words are that address: they are
 * the agent's and can name another place. No link stands inside a link.
 */
function Address({ href, said, children }: { href?: string; said: string; children?: React.ReactNode }) {
  const goal = href ? goalOf(href) : null;
  if (useContext(InLink) || !href || !goal) return <>{children}</>;
  const own = goalOf(/^[a-z][a-z+.-]*:/i.test(said) ? said : `https://${said}`) === goal && !/\s/.test(said);
  return (
    <>
      <a href={href} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2 wrap-anywhere">
        <InLink.Provider value={true}>{children}</InLink.Provider>
      </a>
      {own || said === goal ? null : <span className="text-sm text-ui-muted-foreground"> ({goal})</span>}
    </>
  );
}

const COMPONENTS: Components = {
  h1: ({ children }) => <h3 className="text-lg font-semibold tracking-tight">{children}</h3>,
  h2: ({ children }) => <h3 className="text-base font-semibold">{children}</h3>,
  h3: ({ children }) => <h4 className="text-base font-medium">{children}</h4>,
  h4: ({ children }) => <h5 className="text-sm font-medium">{children}</h5>,
  p: ({ children }) => <p>{children}</p>,
  // A list of tasks has its boxes, and no dots beside them.
  ul: ({ children, className }) => <ul className={className?.includes("contains-task-list") ? "flex list-none flex-col gap-1 [&_input]:mr-1.5 [&_input]:align-[-0.1em]" : "flex list-disc flex-col gap-1 pl-5 marker:text-ui-muted-foreground"}>{children}</ul>,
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
  // `style`: how the author aligned the column.
  th: ({ children, style }) => <th style={style} className="min-w-16 hairline-b bg-ui-card px-3 py-2 text-left font-medium">{children}</th>,
  td: ({ children, style }) => <td style={style} className="hairline-b px-3 py-2 align-top">{children}</td>,
  blockquote: ({ children }) => <blockquote className="flex flex-col gap-3 border-l-2 pl-3 text-ui-muted-foreground">{children}</blockquote>,
  hr: () => <hr className="hairline-t" />,
  a: ({ href, children, node, ...rest }) =>
    // To a footnote and back: a place in this text, not somewhere else.
    href?.startsWith("#") ? <a id={rest.id} href={href} aria-label={rest["aria-label"]} aria-describedby={rest["aria-describedby"]} className="underline underline-offset-2">{children}</a> : <Address href={href} said={textOf(node)}>{children}</Address>,
  // A picture is not fetched by itself: opening the chat would tell its owner
  // so, and could carry out whatever stands in the address.
  img: ({ src, alt }) => {
    const where = typeof src === "string" ? src : "";
    return <Address href={where} said={alt || where}>{alt || where}</Address>;
  },
};
// A model ends a line where it means one, as people do in a chat.
const PLUGINS = [remarkGfm, remarkBreaks];

const Markdown = memo(function Markdown({ text }: { text: string }) {
  const t = useTranslations("conversation.prose");
  const id = useId();
  // Every text has footnotes of its own: the first of two answers is not the other's.
  const rehype = useMemo(() => ({ clobberPrefix: `${id}-`, footnoteLabel: t("footnotes"), footnoteBackLabel: (n: number) => t("footnoteBack", { n: n + 1 }) }), [id, t]);
  return (
    <ReactMarkdown remarkPlugins={PLUGINS} remarkRehypeOptions={rehype} components={COMPONENTS}>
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

export function Prose({ text: said, growing = false }: { text: string; growing?: boolean }) {
  const text = plainProse(said);
  return <div className={BOX}>{growing ? <Growing text={text} /> : <Markdown text={text} />}</div>;
}
