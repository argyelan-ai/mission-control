"use client";

/**
 * Effort slider of Style A: one stop per level the model really reports, never
 * a guessed one. Its grey-to-violet colours are the only ones of their kind in
 * the app (DESIGN.md, "Style A"; operator decision 2026-12-22).
 *
 * `value` is what the program confirmed, not what was wished for: the caller
 * changes it after the confirmation and sets `disabled` in between.
 *
 * A native range input lies on top, so dragging, tapping, arrow keys and
 * screen readers work; everything visible is drawn below it.
 */

import type { CSSProperties } from "react";
import { useTranslations } from "next-intl";
import { useEffortWord } from "@/lib/effortWord";
import { cn } from "@/lib/utils";

export interface EffortSliderProps {
  /** Levels in ascending order, as reported for this model. Render nothing for an empty list. */
  levels: string[];
  value: string;
  onValueChange: (level: string) => void;
  /** The level the model uses by itself, if reported. */
  defaultLevel?: string;
  /** All colours flow (the mode above the highest level). */
  flowing?: boolean;
  disabled?: boolean;
}

export function EffortSlider({ levels, value, onValueChange, defaultLevel, flowing, disabled }: EffortSliderProps) {
  const t = useTranslations("sessions");
  const word = useEffortWord();
  if (!levels.length) return null;

  const index = Math.max(0, levels.indexOf(value));
  const at = (i: number) => (levels.length === 1 ? 0.5 : i / (levels.length - 1));
  const left = (i: number) => ({ left: `${at(i) * 100}%` });
  const level = levels[index];

  return (
    <div
      data-base-ui-swipe-ignore
      data-level={level}
      className={cn("ui-effort", disabled && "opacity-50")}
      style={{ "--ui-effort-glow": `${Math.round(18 * at(index))}px`, "--ui-effort-speed": `${(3.4 - 2 * at(index)).toFixed(2)}s` } as CSSProperties}
    >
      <div className="relative mx-5 h-8 touch:h-11">
        <div className="absolute top-1/2 h-2.5 w-[calc(100%+20px)] -translate-x-[10px] -translate-y-1/2 overflow-hidden rounded-full bg-ui-muted touch:h-3">
          <div className={cn("ui-effort-fill relative h-full overflow-hidden rounded-full", flowing && "ui-effort-flow")} style={{ width: `calc(10px + (100% - 20px) * ${at(index)})` }}>
            <span className="ui-effort-light" />
          </div>
        </div>
        {levels.map((l, i) => (
          <span key={l} style={left(i)} className={cn("absolute top-1/2 size-1 -translate-x-1/2 -translate-y-1/2 rounded-full", i < index ? "bg-ui-background/60" : "bg-ui-foreground/40")} />
        ))}
        <span style={left(index)} className="ui-effort-thumb absolute top-1/2 size-5 rounded-full border-2 border-ui-popover bg-ui-foreground touch:size-6" />
        <input
          type="range"
          min={0}
          max={levels.length - 1}
          step={1}
          value={index}
          disabled={disabled}
          onChange={(e) => onValueChange(levels[Number(e.target.value)])}
          aria-label={t("effortLevel")}
          aria-valuetext={word(level)}
          className="absolute inset-y-0 -left-3 m-0 h-full w-[calc(100%+24px)] cursor-pointer opacity-0 disabled:cursor-default"
        />
      </div>
      <div aria-hidden className="relative mx-5 h-8 text-xs">
        {levels.map((l, i) => (
          <span key={l} style={left(i)} className={cn("absolute top-0 -translate-x-1/2 text-center whitespace-nowrap", i === index ? "ui-effort-word font-medium" : "text-ui-muted-foreground")}>
            {word(l)}
            {l === defaultLevel ? <span className="block text-ui-dim">{word("default")}</span> : null}
          </span>
        ))}
      </div>
    </div>
  );
}
