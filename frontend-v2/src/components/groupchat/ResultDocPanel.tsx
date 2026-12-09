"use client";

/**
 * ResultDocPanel — the living result document of a group (ADR-075).
 *
 * No longer a file viewer but a report (rework 22.08.2026).
 * Before, the document ran through as a raw markdown flow: at the top the
 * preamble quote for the lead agent, below it the goal the operator
 * had typed themselves — and the answer only in third place, on the phone
 * two screens deep. Operator finding: "this should be clearer and
 * really remind you of a group chat."
 *
 * Now: verdict in the header zone (no scrolling), sections as collapsible
 * entries, goal at the end. The ordering lives in `parseDocOutline` and is
 * tested there without React.
 *
 * Not obvious: "latest version" is deliberately NOT a snapshot but
 * the file itself (`document(groupId)` without `version`). A snapshot freezes
 * the state at the end of the round, the file may have been written further
 * since. That is why `viewVersion === null` is a state of its own and not simply
 * the last entry of the version list.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { Check, ChevronDown, ChevronRight, Copy, Info } from "lucide-react";
import { api } from "@/lib/api";
import { C } from "@/lib/colors";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { parseDocOutline } from "@/lib/docOutline";

interface ResultDocPanelProps {
  groupId: string;
  /** Version of the most recently written document (from the SSE state) — serves
   *  here as a change signal, not as a display value. */
  latestVersion: number | null;
  /** The group is currently writing the document. */
  updating?: boolean;
}

export function ResultDocPanel({ groupId, latestVersion, updating = false }: ResultDocPanelProps) {
  const t = useTranslations("sessions.groups");

  const [snapshotRounds, setSnapshotRounds] = useState<number[]>([]);
  /** null = current file state, otherwise the round of the snapshot shown. */
  const [viewVersion, setViewVersion] = useState<number | null>(null);
  /** null = never loaded yet; "" = loaded and empty (also the error case). */
  const [content, setContent] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [openIds, setOpenIds] = useState<Set<string>>(new Set());
  const [noteOpen, setNoteOpen] = useState(false);

  // Group switch: deliberately reset during render and not in the effect.
  // An effect runs only AFTER rendering — so for one frame the
  // document of the old group would sit under the header of the new one.
  const [renderedGroupId, setRenderedGroupId] = useState(groupId);
  if (renderedGroupId !== groupId) {
    setRenderedGroupId(groupId);
    setViewVersion(null);
    setContent(null);
    setOpenIds(new Set());
    setNoteOpen(false);
  }

  useEffect(() => {
    let cancelled = false;
    api.groups
      .rounds(groupId)
      .then((res) => {
        if (cancelled) return;
        setSnapshotRounds(
          (res.rounds ?? [])
            .filter((r) => r.has_doc_snapshot)
            .map((r) => r.round_no)
            .sort((a, b) => a - b),
        );
      })
      .catch(() => {
        if (!cancelled) setSnapshotRounds([]);
      });
    return () => {
      cancelled = true;
    };
  }, [groupId, latestVersion]);

  // The stream reports a new version before `/rounds` carries the snapshot.
  // Without this merging in, the timeline would lose a
  // point at exactly this moment and bring it back — a flicker that the
  // user reads as an error.
  const versions = useMemo(() => {
    if (latestVersion == null || snapshotRounds.includes(latestVersion)) return snapshotRounds;
    return [...snapshotRounds, latestVersion].sort((a, b) => a - b);
  }, [snapshotRounds, latestVersion]);

  // A frozen snapshot never changes — only the live state is reloaded on
  // a new version.
  const liveKey = viewVersion == null ? latestVersion : null;

  useEffect(() => {
    let cancelled = false;
    const load =
      viewVersion == null ? api.groups.document(groupId) : api.groups.document(groupId, viewVersion);
    load
      .then((doc) => {
        if (!cancelled) setContent(doc?.content ?? "");
      })
      .catch(() => {
        // Silent: a missing document is the normal case before the first
        // round, not an incident that the user would need to be lectured about.
        if (!cancelled) setContent("");
      });
    return () => {
      cancelled = true;
    };
  }, [groupId, viewVersion, liveKey]);

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(timer);
  }, [copied]);

  const outline = useMemo(() => parseDocOutline(content ?? ""), [content]);
  const hasContent = content != null && !outline.empty;

  const handleCopy = useCallback(async () => {
    if (!content) return;
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
    } catch {
      // Without HTTPS (and in jsdom) `navigator.clipboard` does not exist at all.
      // Then nothing happens — a success message would be a lie.
    }
  }, [content]);

  const toggleSection = useCallback((id: string) => {
    setOpenIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  return (
    <div className="flex flex-col h-full min-h-0">
      {/* Header row only on the desktop: on the phone the sheet already carries
          a title row "Result" — the second one below said the same thing
          again and cost ~120px of height on a screen where height is
          scarce (finding in the phone screenshot 22.08.2026). The
          rewrite hint therefore moves into the header zone, where both
          devices see it. */}
      <div
        className="hidden md:flex items-center gap-2 px-3 py-2 border-b shrink-0"
        style={{ borderColor: C.border }}
      >
        <span
          className="text-[11px] font-mono uppercase tracking-wider"
          style={{ color: C.textMuted }}
        >
          {t("resultPanel")}
        </span>
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto">
        {content == null ? null : !hasContent ? (
          <div className="flex items-center justify-center h-full min-h-[160px] px-6 text-center">
            <p className="text-[13px]" style={{ color: C.textDim }}>
              {t("resultEmpty")}
            </p>
          </div>
        ) : (
          <>
            {/* ── Header zone: the answer, without scrolling ──────────────
                That is the whole point of the rework. Whoever opens the panel
                wants to know ONE thing: where the group stands. */}
            <div className="px-4 pt-4 pb-3 border-b" style={{ borderColor: C.borderSubtle }}>
              <div
                className="flex items-center gap-2 text-[11px] font-mono uppercase tracking-wider mb-1.5"
                style={{ color: C.textMuted }}
              >
                {t("resultVerdictLabel")}
                {updating && (
                  <span className="normal-case tracking-normal animate-pulse" aria-live="polite">
                    {t("resultUpdating")}
                  </span>
                )}
              </div>
              <p
                data-testid="result-verdict"
                className="text-[15px] leading-[1.5] font-medium"
                style={{ color: outline.lead ? C.textPrimary : C.textMuted }}
              >
                {outline.lead ?? t("resultNoVerdict")}
              </p>

              {/* Timeline instead of stepper: on the phone a row of
                  tappable dots fits on one line, a `‹ 2 of 3 ›` looks
                  lost there. And you see at a glance HOW MANY
                  rounds there were — the number alone does not say that. */}
              {versions.length > 0 && (
                <div className="mt-3 flex items-center gap-1 flex-wrap" data-testid="result-timeline">
                  {versions.map((round) => {
                    const active = viewVersion === round;
                    return (
                      <button
                        key={round}
                        type="button"
                        onClick={() => setViewVersion(round)}
                        aria-current={active}
                        aria-label={t("resultOlderVersion", { round })}
                        className="px-2 py-0.5 rounded-md font-mono text-[11px] tabular-nums cursor-pointer transition-colors"
                        style={{
                          background: active ? C.accentSubtle : "transparent",
                          color: active ? C.accent : C.textMuted,
                          border: `1px solid ${active ? C.borderAccent : C.border}`,
                        }}
                      >
                        {t("resultRoundLabel", { round })}
                      </button>
                    );
                  })}
                  <button
                    type="button"
                    data-testid="result-newest"
                    onClick={() => setViewVersion(null)}
                    aria-current={viewVersion == null}
                    className="px-2 py-0.5 rounded-md font-mono text-[11px] cursor-pointer transition-colors"
                    style={{
                      background: viewVersion == null ? C.accentSubtle : "transparent",
                      color: viewVersion == null ? C.accent : C.textMuted,
                      border: `1px solid ${viewVersion == null ? C.borderAccent : C.border}`,
                    }}
                  >
                    {t("resultLiveLabel")}
                  </button>
                </div>
              )}
            </div>

            {/* ── Sections as entries ──────────────────────────────
                All closed. The answer is at the top; whoever wants the evidence opens
                a section deliberately instead of scrolling past everything. */}
            <div data-testid="result-sections">
              {outline.sections.map((section) => {
                const open = openIds.has(section.id);
                return (
                  <div key={section.id} className="border-b" style={{ borderColor: C.borderSubtle }}>
                    <button
                      type="button"
                      onClick={() => toggleSection(section.id)}
                      aria-expanded={open}
                      aria-label={open ? t("resultSectionCollapse") : t("resultSectionExpand")}
                      data-testid="result-section-toggle"
                      className="w-full flex items-start gap-2 px-4 py-3 text-left bg-transparent border-0 cursor-pointer"
                    >
                      {open ? (
                        <ChevronDown size={14} className="shrink-0 mt-0.5" style={{ color: C.textDim }} />
                      ) : (
                        <ChevronRight size={14} className="shrink-0 mt-0.5" style={{ color: C.textDim }} />
                      )}
                      <span className="min-w-0 flex-1">
                        <span
                          className="block text-[13px] font-medium"
                          style={{ color: section.isGoal ? C.textMuted : C.textPrimary }}
                        >
                          {section.title || t("resultPanel")}
                        </span>
                        {/* The preview of the section the verdict comes
                            from would be word for word the same as the header zone — the same
                            sentence twice on top of each other reads as an error. */}
                        {!open && section.preview && section.preview !== outline.lead && (
                          <span
                            className="block truncate text-[12px] mt-0.5"
                            style={{ color: C.textMuted }}
                          >
                            {section.preview}
                          </span>
                        )}
                      </span>
                    </button>
                    {open && (
                      <div
                        data-testid="result-section-body"
                        className="px-4 pb-4 pl-10 text-[14px] leading-[1.7] max-w-[76ch] min-w-0 [&>*:last-child]:mb-0"
                      >
                        <MarkdownContent content={section.body} />
                      </div>
                    )}
                  </div>
                );
              })}
            </div>

            {/* The engine preamble at the very bottom and collapsed: it explains
                to the lead agent its duties. For the reader it is interesting once
                and never again afterwards — but throwing it away would be
                dishonest, so it stays here. */}
            {outline.note && (
              <div className="px-4 py-3">
                <button
                  type="button"
                  onClick={() => setNoteOpen((v) => !v)}
                  aria-expanded={noteOpen}
                  data-testid="result-note-toggle"
                  className="flex items-center gap-1.5 bg-transparent border-0 p-0 cursor-pointer font-mono text-[11px]"
                  style={{ color: C.textMuted }}
                >
                  <Info size={12} className="shrink-0" style={{ color: C.textDim }} />
                  {t("resultNote")}
                </button>
                {noteOpen && (
                  <p
                    data-testid="result-note-body"
                    className="mt-1.5 ml-5 text-[12px] leading-[1.6]"
                    style={{ color: C.textMuted }}
                  >
                    {outline.note}
                  </p>
                )}
              </div>
            )}
          </>
        )}
      </div>

      <div
        className="flex items-center px-3 py-2 border-t shrink-0"
        style={{ borderColor: C.border }}
      >
        <button
          type="button"
          data-testid="result-copy"
          onClick={handleCopy}
          disabled={!hasContent}
          className="inline-flex items-center gap-1.5 px-2 py-1 rounded-md text-[12px] font-medium transition-colors disabled:opacity-40 cursor-pointer disabled:cursor-default"
          style={{ border: `1px solid ${C.border}`, color: C.textSecondary }}
        >
          {copied ? <Check size={12} /> : <Copy size={12} />}
          {copied ? t("resultCopied") : t("resultCopy")}
        </button>
      </div>
    </div>
  );
}
