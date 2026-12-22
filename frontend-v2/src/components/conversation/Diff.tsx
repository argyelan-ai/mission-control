import type { LineDiff } from "@/lib/chatCore/lineDiff";
import { cn } from "@/lib/utils";

const SIGN = { hunk: "", ctx: " ", add: "+", del: "−" } as const;
const NEW_START = /\+(\d+)/;
const OLD_START = /-(\d+)/;

/** Added and removed lines; the numbers only when the change was measured. */
export function Counts({ stats }: { stats: { additions: number; deletions: number } }) {
  return (
    <span className="font-mono tabular-nums">
      <span className="text-ui-ok">+{stats.additions}</span> <span className="text-ui-destructive">−{stats.deletions}</span>
    </span>
  );
}

/** One change of one file, with line numbers where the change names them. */
export function Diff({ diff, cut }: { diff: LineDiff; cut: string }) {
  let oldNo: number | null = null;
  let newNo: number | null = null;
  const rows = diff.lines.map((l) => {
    if (l.t === "hunk") {
      oldNo = Number(OLD_START.exec(l.text)?.[1]) || null;
      newNo = Number(NEW_START.exec(l.text)?.[1]) || null;
      return { ...l, no: null };
    }
    const no = l.t === "del" ? oldNo : newNo;
    if (l.t !== "add" && oldNo !== null) oldNo++;
    if (l.t !== "del" && newNo !== null) newNo++;
    return { ...l, no };
  });
  return (
    <div tabIndex={0} role="group" aria-label={diff.path ?? undefined} className="max-h-96 overflow-auto rounded-md hairline bg-ui-card py-1 font-mono text-xs leading-relaxed">
      <div className="w-max min-w-full">
        {rows.map((l, i) =>
          l.t === "hunk" ? (
            i > 0 ? <div key={i} aria-hidden className="my-1 hairline-t" /> : null
          ) : (
            <div key={i} className={cn("flex gap-2 pr-3", l.t === "del" && "bg-ui-destructive/10", l.t === "add" && "bg-ui-ok/10")}>
              <span aria-hidden className="w-8 shrink-0 text-right text-ui-dim tabular-nums select-none">{l.no}</span>
              <span className={cn("w-2 shrink-0", l.t === "del" && "text-ui-destructive", l.t === "add" && "text-ui-ok")}>{SIGN[l.t]}</span>
              <span className="whitespace-pre">{l.text}</span>
            </div>
          ),
        )}
      </div>
      {diff.truncated ? <div className="px-3 pt-1 font-sans text-ui-muted-foreground">{cut}</div> : null}
    </div>
  );
}
