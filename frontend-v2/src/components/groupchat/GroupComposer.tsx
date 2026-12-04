"use client";

/**
 * GroupComposer — the input row of a group room: text field with auto-grow,
 * @-mention palette and send. Deliberately NOT the 1:1 composer: in a
 * group room there is no single CLI whose model, effort or context
 * could be switched — anything that looks like that would be a dummy.
 *
 * Not obvious: the broadcast row inserts the TRANSLATED handle
 * ("@alle" or "@all"). That is only permissible because the backend knows both forms
 * (`group_service.BROADCAST_HANDLES`) — a single-language comparison
 * would have silently sent the message only to the lead in the English UI.
 * Inserted and displayed word must therefore stay identical:
 * a palette that inserts something other than it shows is a
 * trap.
 */

import { useEffect, useRef, useState } from "react";
import { SendHorizonal, Users } from "lucide-react";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { EntityIcon } from "@/components/shared/EntityIcon";

/** Height of the field in lines: one at rest, six as the cap. */
const MAX_ROWS = 6;
/** Must match the field's line-height (14px × 1.5, rounded), otherwise
 *  auto-grow ends in the middle of a line. */
const LINE_HEIGHT_PX = 22;

/** Fallback if the catalog does not supply the broadcast handle. The backend
 *  accepts `alle`/`all`/`everyone` (group_service.BROADCAST_HANDLES) — the
 *  palette therefore inserts the translated handle, not a fixed one. lang-de-ok */
const ALL_HANDLE_FALLBACK = "alle";

export interface GroupComposerMember {
  slug: string;
  name: string;
  emoji: string | null;
}

interface GroupComposerProps {
  members: GroupComposerMember[];
  /** May be sync or async — the room acknowledges the delivery,
   *  not the field. */
  onSend: (text: string) => void | Promise<void>;
  sending?: boolean;
  /** Is a round currently running? Then the message is only delivered at the next
   *  round — sending is still allowed. */
  roundRunning?: boolean;
  disabled?: boolean;
}

interface MentionEntry {
  /** What gets inserted. */
  handle: string;
  /** Human name or the translated word for "all". */
  label: string;
  emoji: string | null;
  isAll: boolean;
}

interface MentionToken {
  query: string;
  /** Index des „@" im Text. */
  start: number;
}

/** Comparison form as in the backend (chat_inbound._fold): case and
 *  separators are dropped. Here it only decides whether the name next to the
 *  handle says anything new at all. */
function fold(value: string): string {
  return value.toLowerCase().replace(/[^a-z0-9]/g, "");
}

/**
 * The started @-word to the left of the cursor — or null.
 *
 * The "@" must be at the start of a word: `mail@example` is an address, not a
 * mention, and must not open the palette.
 */
function readMentionToken(text: string, caret: number): MentionToken | null {
  const pos = Math.max(0, Math.min(caret, text.length));
  const before = text.slice(0, pos);
  const match = /(?:^|\s)@([^\s@]*)$/.exec(before);
  if (!match) return null;
  return { query: match[1], start: before.length - match[1].length - 1 };
}

export function GroupComposer({
  members,
  onSend,
  sending = false,
  roundRunning = false,
  disabled = false,
}: GroupComposerProps) {
  const t = useTranslations("sessions.groups");
  const [text, setText] = useState("");
  const [caret, setCaret] = useState(0);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [paletteIndex, setPaletteIndex] = useState(0);
  const [focused, setFocused] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  /** Cursor position that must be set after the next render — a
   *  mention lands in the middle of the sentence, the cursor belongs after it. */
  const pendingCaret = useRef<number | null>(null);

  const entries: MentionEntry[] = [
    {
      handle: (t("composerMentionAll") || ALL_HANDLE_FALLBACK).trim(),
      label: t("composerMentionAll"),
      emoji: null,
      isAll: true,
    },
    ...members.map((m) => ({ handle: m.slug, label: m.name, emoji: m.emoji, isAll: false })),
  ];

  const token = readMentionToken(text, caret);
  const query = token ? token.query.toLowerCase() : "";
  // Prefix search against handle AND name: the operator types the slug sometimes, the
  // name they see in the member list at other times.
  const matches = token
    ? entries.filter(
        (e) =>
          e.handle.toLowerCase().startsWith(query) || e.label.toLowerCase().startsWith(query),
      )
    : [];
  const paletteVisible = paletteOpen && matches.length > 0;
  const highlighted = Math.min(paletteIndex, Math.max(matches.length - 1, 0));

  const trimmed = text.trim();
  const canSend = trimmed.length > 0 && !sending && !disabled;

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    const previous = el.style.height;
    el.style.height = "auto";
    // A hidden field measures 0 (the mobile view keeps the other
    // column mounted with `display: none`). Writing that value back
    // would pin the field permanently to padding height.
    if (el.scrollHeight === 0) {
      el.style.height = previous;
      return;
    }
    el.style.height = `${Math.min(el.scrollHeight, MAX_ROWS * LINE_HEIGHT_PX)}px`;
  }, [text]);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el || pendingCaret.current === null) return;
    el.setSelectionRange(pendingCaret.current, pendingCaret.current);
    pendingCaret.current = null;
  }, [text]);

  function send() {
    if (!canSend) return;
    setText("");
    setCaret(0);
    setPaletteOpen(false);
    // Errors belong to the room (toast + resubmission), not to the field. Only
    // catch here so a rejected delivery does not leave an unhandled
    // promise warning in the console.
    void Promise.resolve(onSend(trimmed)).catch(() => {});
  }

  function applyMention(entry: MentionEntry) {
    if (!token) return;
    const insert = `@${entry.handle} `;
    const next = text.slice(0, token.start) + insert + text.slice(caret);
    const pos = token.start + insert.length;
    pendingCaret.current = pos;
    setText(next);
    setCaret(pos);
    setPaletteOpen(false);
    textareaRef.current?.focus();
  }

  function handleChange(e: React.ChangeEvent<HTMLTextAreaElement>) {
    const value = e.target.value;
    const pos = e.target.selectionStart ?? value.length;
    setText(value);
    setCaret(pos);
    setPaletteOpen(readMentionToken(value, pos) !== null);
    setPaletteIndex(0);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (paletteVisible) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setPaletteIndex(Math.min(highlighted + 1, matches.length - 1));
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setPaletteIndex(Math.max(highlighted - 1, 0));
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        // While the palette is in charge, the highlighted entry wins over both
        // default meanings — otherwise Enter sends off half a mention.
        e.preventDefault();
        applyMention(matches[highlighted]);
        return;
      }
      if (e.key === "Escape") {
        // Only closes the palette; the typed "@…" stays.
        e.preventDefault();
        setPaletteOpen(false);
        return;
      }
    }

    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  }

  return (
    <div className="relative px-3 pt-2 pb-3 md:px-4 md:pb-4">
      {paletteVisible && (
        <div
          role="listbox"
          data-testid="mention-palette"
          // `position: absolute` is set INLINE, not just as a utility class:
          // `.corner-ticks` in globals.css sets `position: relative` as
          // unlayered CSS and thereby beats Tailwind's `@layer
          // utilities` — in the 1:1 composer exactly that once tore the palette
          // into the middle of the screen.
          className="absolute bottom-full left-3 right-3 z-20 mb-2 min-w-[220px] overflow-hidden rounded-xl"
          style={{
            position: "absolute",
            backgroundColor: C.bgElevated,
            border: `1px solid ${C.border}`,
            boxShadow: "var(--shadow-elevated)",
          }}
        >
          <div className="max-h-56 overflow-y-auto p-1.5">
            {matches.map((entry, i) => {
              // The name is only shown next to it if it says more than the
              // handle — "@alpha Alpha" is noise, "@alle all" is not.
              const showLabel = fold(entry.label) !== fold(entry.handle);
              return (
                <button
                  key={entry.handle}
                  type="button"
                  role="option"
                  aria-selected={i === highlighted}
                  data-testid={`mention-item-${entry.handle}`}
                  onMouseEnter={() => setPaletteIndex(i)}
                  // Prevents the text field from losing focus before
                  // the click replaces the text.
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => applyMention(entry)}
                  className="flex w-full cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-left"
                  style={{
                    backgroundColor: i === highlighted ? C.accentSubtle : "transparent",
                  }}
                >
                  {entry.isAll ? (
                    <Users size={16} strokeWidth={1.75} style={{ color: C.textMuted, flexShrink: 0 }} aria-hidden />
                  ) : (
                    <EntityIcon value={entry.emoji} size={16} style={{ color: C.textMuted }} />
                  )}
                  <span className="font-mono text-xs" style={{ color: C.accent }}>
                    @{entry.handle}
                  </span>
                  {showLabel && (
                    <span className="truncate text-[11px]" style={{ color: C.textMuted }}>
                      {entry.label}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* One container for field and button so that the whole thing is read as one element
          instead of as a toolbar under a textbox. */}
      <div
        className="flex items-end gap-2 rounded-xl transition-colors"
        style={{
          backgroundColor: C.bgElevated,
          border: `1px solid ${focused ? C.textMuted : C.border}`,
        }}
      >
        <textarea
          ref={textareaRef}
          value={text}
          onChange={handleChange}
          onKeyDown={handleKeyDown}
          onSelect={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
          onFocus={() => setFocused(true)}
          onBlur={() => setFocused(false)}
          rows={1}
          disabled={disabled}
          placeholder={t("composerPlaceholder")}
          aria-label={t("composerPlaceholder")}
          // 16px on the phone is not a matter of taste: anything smaller makes
          // iOS Safari zoom into the page on focus.
          className="min-w-0 flex-1 resize-none bg-transparent px-3.5 py-3 text-[16px] leading-[1.5] outline-none placeholder:text-[var(--color-text-muted)] md:text-[14px]"
          style={{
            color: C.textPrimary,
            caretColor: C.accent,
            // Inline, not as a class: the `:focus-visible` rule in
            // globals.css is unlayered CSS and beats every
            // Tailwind utility — otherwise a bright halo sits in the field.
            outline: "none",
            maxHeight: MAX_ROWS * LINE_HEIGHT_PX,
          }}
        />

        <button
          type="button"
          onClick={send}
          disabled={!canSend}
          aria-label={t("composerPlaceholder")}
          className="mb-2 mr-2 inline-flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-lg transition-opacity disabled:cursor-not-allowed"
          style={{
            backgroundColor: C.accent,
            color: C.onAccent,
            opacity: canSend ? 1 : 0.35,
          }}
        >
          <SendHorizonal size={15} strokeWidth={2} aria-hidden />
        </button>
      </div>

      {roundRunning && (
        // Calm and honest: the message goes out, it just does not arrive
        // in the middle of the running round. No warning tone, this is not an error.
        <div className="px-1.5 pt-1.5 text-[11px]" style={{ color: C.textMuted }} aria-live="polite">
          {t("composerQueuedNote")}
        </div>
      )}
    </div>
  );
}
