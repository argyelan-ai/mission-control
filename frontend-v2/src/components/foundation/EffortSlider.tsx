"use client";

/**
 * Effort slider of Style A: one stop per level the model really reports, never
 * a guessed one. Its grey-to-violet colours are the only ones of their kind in
 * the app (DESIGN.md, "Style A"; operator decision 2026-12-22).
 *
 * `value` is what the program confirmed, not what was wished for: the caller
 * changes it after the confirmation and sets `disabled` in between. No value,
 * or one the model does not list, means "not reported": the stops are shown and
 * can be chosen, but nothing looks chosen (ADR-117 §4.3).
 *
 * A native range input lies on top, so dragging, tapping, arrow keys and
 * screen readers work; everything visible is drawn below it.
 */

import { useEffect, useRef, type CSSProperties } from "react";
import { useTranslations } from "next-intl";
import { useEffortWord } from "@/lib/effortWord";
import { cn } from "@/lib/utils";

export interface EffortSliderProps {
  /** Levels in ascending order, as reported for this model. Render nothing for an empty list. */
  levels: string[];
  /** The confirmed level; leave out while none is reported. */
  value?: string;
  onValueChange: (level: string) => void;
  /** The level the model uses by itself, if reported. */
  defaultLevel?: string;
  /** All colours flow (the mode above the highest level). */
  flowing?: boolean;
  disabled?: boolean;
  /** The end of a choice: the finger is lifted, the key is released, or a word
   *  is tapped. While dragging only `onValueChange` is called, so a caller that
   *  sends something sends it once. Without it every change is final. */
  onCommit?: (level: string) => void;
  /** Little width: only the chosen level is named, between the two ends. */
  narrow?: boolean;
}

export function EffortSlider({ levels, value, onValueChange, defaultLevel, flowing, disabled, onCommit, narrow }: EffortSliderProps) {
  const t = useTranslations("sessions");
  const word = useEffortWord();
  const moved = useRef<string | null>(null);
  const end = () => {
    const level = moved.current;
    moved.current = null;
    if (level) onCommit?.(level);
  };
  // Some browsers report a tap on the track only after the finger is lifted.
  // The browser's own "change" (React's is its "input") comes last everywhere,
  // but once per step while an arrow key is held: there the key's end counts.
  const range = useRef<HTMLInputElement>(null);
  const keyDown = useRef(false);
  const endRef = useRef(end);
  useEffect(() => {
    endRef.current = end;
  });
  const drawn = levels.length > 0;
  useEffect(() => {
    const el = range.current;
    const settled = () => {
      if (!keyDown.current) endRef.current();
    };
    el?.addEventListener("change", settled);
    return () => el?.removeEventListener("change", settled);
  }, [drawn]);
  if (!drawn) return null;

  const index = value === undefined ? -1 : levels.indexOf(value);
  const known = index >= 0;
  const at = (i: number) => (levels.length === 1 ? 0.5 : i / (levels.length - 1));
  const left = (i: number) => ({ left: `${at(i) * 100}%` });
  // Not reported: the field gets one more position, left of the lowest level and
  // clipped away. Its value then differs from every level, so choosing the lowest
  // one is a change too (a range input is silent when its value stays the same).
  const extra = known ? 0 : levels.length === 1 ? 1 : 1 / (levels.length - 1);
  const start = known ? 0 : at(0) - extra;
  const inputStyle: CSSProperties = known
    ? { left: "-12px", width: "calc(100% + 24px)" }
    : { left: `calc(${start * 100}% - 12px)`, width: `calc(${(at(levels.length - 1) - start) * 100}% + 24px)`, clipPath: `inset(0 0 0 calc((100% - 24px) * ${extra / (at(levels.length - 1) - start)}))` };

  return (
    <div
      data-base-ui-swipe-ignore
      data-level={known ? value : undefined}
      className={cn("ui-effort", disabled && "opacity-50")}
      style={known ? ({ "--ui-effort-glow": `${Math.round(18 * at(index))}px`, "--ui-effort-speed": `${(3.4 - 2 * at(index)).toFixed(2)}s` } as CSSProperties) : undefined}
    >
      <div className="relative mx-5 h-8 touch:h-11">
        <div className="ui-effort-track absolute top-1/2 h-2.5 w-[calc(100%+20px)] -translate-x-[10px] -translate-y-1/2 overflow-hidden rounded-full bg-ui-muted touch:h-3">
          {known ? (
            <div className={cn("ui-effort-fill relative h-full overflow-hidden rounded-full", flowing && "ui-effort-flow")} style={{ width: `calc(10px + (100% - 20px) * ${at(index)})` }}>
              <span className="ui-effort-light" />
            </div>
          ) : null}
        </div>
        {levels.map((l, i) => (
          <span key={l} style={left(i)} className={cn("absolute top-1/2 size-1 -translate-x-1/2 -translate-y-1/2 rounded-full", i < index ? "bg-ui-background/60" : "bg-ui-foreground/40")} />
        ))}
        {known ? <span style={left(index)} className="ui-effort-thumb absolute top-1/2 size-5 rounded-full border-2 border-ui-popover bg-ui-foreground touch:size-6.5" /> : null}
        <input
          ref={range}
          type="range"
          min={known ? 0 : -1}
          max={levels.length - 1}
          step={1}
          value={index}
          disabled={disabled}
          onChange={(e) => {
            const level = levels[Number(e.target.value)];
            if (onCommit) moved.current = level;
            onValueChange(level);
          }}
          onPointerUp={end}
          onKeyDown={() => {
            keyDown.current = true;
          }}
          onPointerCancel={end}
          onKeyUp={() => {
            keyDown.current = false;
            end();
          }}
          onBlur={() => {
            keyDown.current = false;
            end();
          }}
          aria-label={t("effortLevel")}
          aria-valuetext={known ? word(value) : t("effortNotReported")}
          style={inputStyle}
          className="absolute inset-y-0 m-0 h-full cursor-pointer opacity-0 disabled:cursor-default"
        />
      </div>
      {narrow ? (
        <div aria-hidden className="mx-2.5 grid grid-cols-[1fr_auto_1fr] gap-2 text-xs text-ui-muted-foreground">
          <span>{t("effortFaster")}</span>
          <span className="ui-effort-word font-medium">{known ? word(value) : null}</span>
          <span className="text-right">{t("effortSmarter")}</span>
        </div>
      ) : (
      <div aria-hidden className="relative mx-5 h-8 text-xs touch:h-11">
        {levels.map((l, i) => (
          <button key={l} type="button" tabIndex={-1} disabled={disabled} onClick={() => {
            onValueChange(l);
            onCommit?.(l);
          }} style={left(i)} className={cn("absolute top-0 -translate-x-1/2 text-center whitespace-nowrap touch:min-h-11 touch:min-w-11", i === index ? "ui-effort-word font-medium" : "text-ui-muted-foreground")}>
            {word(l)}
            {l === defaultLevel ? <span className="block text-ui-dim">{word("default")}</span> : null}
          </button>
        ))}
      </div>
      )}
    </div>
  );
}
