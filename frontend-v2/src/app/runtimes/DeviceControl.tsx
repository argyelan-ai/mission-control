"use client";

/**
 * Device control — GPU mode, built into the host row
 * (docs/plans/2026-09-01-geraete-steuerung-vertrag.md, work package C).
 *
 * WHY in the slot stage:
 * The device view is the "fleet" tab — that is where the boxes are, that is
 * where the operator looks. The host list in the "infra" tab is administration
 * (create, pair, delete); an operating switch was in the wrong place there
 * twice. The switch now sits in the tile of the box whose clock speed it
 * sets — next to its live values.
 *
 * WHERE EXACTLY, and where NOT:
 * In the slot tile (box with runtimes) and in the worker tile (paired
 * box without its own runtime). NOT on a sleeping or unreachable box, and
 * not on one that MC cannot control at all —
 * a switch that cannot do anything is a lie.
 *
 * HONESTY RULE (file header of SlotStage.tsx): real fields only. The four
 * reference values per level are NOT a live measurement of this box — they are
 * therefore shown with "≈" and under the heading "measured", while the real
 * live values sit next to them in the telemetry column.
 *
 * WHY two expansion levels:
 * Space is tight in a row. Collapsed, the switch carries exactly as much
 * as the choice requires — the four levels, what each costs in power, and
 * the sentence that none of them writes more slowly. Whoever wants to see the
 * measurement expands it: there the full chart shows the "generation" row
 * dead straight while "power" falls like a staircase. You see the point
 * before you read it.
 *
 * WHY both target and actual state are visible:
 * MC does not send a command but stores a target state that the device
 * picks up at its next heartbeat (up to 15 s). The filled tab shows the
 * actual state, the dashed outline the target. That is not an error,
 * just waiting time — hence info blue, never red.
 *
 * ANIMATION: only `transform` and `opacity`. Animating `width`/`height`
 * forces a new layout on every frame and visibly stutters.
 */

import { useEffect, useState } from "react";
import { motion, useReducedMotion } from "framer-motion";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, ChevronDown, Loader2, Lock } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { api } from "@/lib/api";
import {
  GPU_MODES,
  type DesiredState,
  type Device,
  type DeviceStatus,
  type DeviceStatusReason,
  type GpuMode,
} from "@/lib/types";
import { C, STATUS_TEXT, alpha } from "@/lib/colors";
import type { Tone } from "@/components/shared/ListRow";

// ── Measured values ───────────────────────────────────────────────────────────
// Operator measurement 2026-08-16, Qwen38-27B on one box (contract, section
// "GPU modes"). Hard-wired and not computed from telemetry: it is
// a reference measurement meant to explain what the choice costs — not a
// live number. Live values sit next to it in the row.
//
// ASSUMPTION (flagged in the report): the contract states "+7 % for eco,
// +11 % for eco+" without a baseline. We read normal/boost as the base value.
export interface ModeFacts {
  clockMhz: number | null; // null = frei (nvidia-smi -rgc)
  tokensPerSec: number;
  watt: number;
  tempC: number;
  /** Overhead when reading in, versus normal/boost, in percent. */
  prefillPenaltyPct: number;
  /** boost throttles under sustained load and can shut down hard. */
  risky?: boolean;
}

export const MODE_FACTS: Record<GpuMode, ModeFacts> = {
  "eco+": { clockMhz: 1800, tokensPerSec: 19.8, watt: 27.1, tempC: 69, prefillPenaltyPct: 11 },
  eco: { clockMhz: 2000, tokensPerSec: 20.4, watt: 32.5, tempC: 74, prefillPenaltyPct: 7 },
  normal: { clockMhz: 2200, tokensPerSec: 19.6, watt: 39.9, tempC: 81, prefillPenaltyPct: 0 },
  boost: { clockMhz: null, tokensPerSec: 20.3, watt: 59.5, tempC: 87, prefillPenaltyPct: 0, risky: true },
};

// Row scales. Each row grows from 0 up to its own upper bound —
// the same rule for all three, so no row becomes artificially dramatic.
const ROW_MAX = { tokens: 25, watt: 65, temp: 95 } as const;

const MODE_LABEL_KEY: Record<GpuMode, string> = {
  "eco+": "modeEcoPlus",
  eco: "modeEco",
  normal: "modeNormal",
  boost: "modeBoost",
};

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** What a step does, in one line — the button's tooltip (round-2 user test:
 *  the chosen step was only a colour and nothing said what a step costs).
 *  Same reference measurement as the bars, never a live figure. */
function modeHint(t: Translate, mode: GpuMode): string {
  const f = MODE_FACTS[mode];
  const values = { mode: t(MODE_LABEL_KEY[mode]), watt: Math.round(f.watt), temp: f.tempC, pct: f.prefillPenaltyPct };
  if (f.risky) return t("modeHintRisky", values);
  return f.prefillPenaltyPct > 0 ? t("modeHintPrefill", values) : t("modeHint", values);
}

// Traffic light — colors and texts come from the status the backend computes
// (services/device_state.py). Nothing is recomputed here.
/** Traffic light → tone of the host row, so the dot on the left carries the device state. */
export const STATUS_ROW_TONE: Record<DeviceStatus, Tone> = {
  green: "ok",
  yellow: "warn",
  red: "error",
  grey: "idle",
};

const REASON_LABEL_KEY: Record<DeviceStatusReason, string> = {
  no_agent: "reasonNoAgent",
  last_error: "reasonLastError",
  no_device_state: "reasonNoDeviceState",
  pending: "reasonPending",
  stale: "reasonStale",
  in_sync: "reasonInSync",
};

/** The device reports every 15 s — that is how long "being applied" may be shown. */
const HEARTBEAT_SECONDS = 15;

// ── Switch honesty (review M7) ───────────────────────────────────────────────
// The switch may only be operable when a click can actually do something.
// In three states it is visible but ineffective — then it is
// LOCKED (not hidden: the operator should see that it exists) and
// a sentence says what is missing:
//   no_device_state  old agent that reports no state → light red, a
//                    click would sit on "being applied" forever
//   stale            agent no longer reports; `reachable` of the host
//                    metric only drops after 60 s, the light already from 120 s —
//                    in between the switch would be an empty promise
//   gpu_mode unknown agent is running, but the control scripts are missing on the box
//                    → currentMode=null, a target would never be met
// The `reason` values come ready-made from the backend (services/device_state.py);
// nothing is recomputed here.
export type SwitchLock = "no_device_state" | "stale" | "unknown_mode";

export function switchLockFor(device: Device): SwitchLock | null {
  if (device.reason === "no_device_state") return "no_device_state";
  if (device.reason === "stale") return "stale";
  if (device.device_state?.gpu_mode === "unknown") return "unknown_mode";
  return null;
}

/** Age of the last report as short text: seconds, minutes from 10 minutes on. */
function ageLabel(locale: string, ageS: number): string {
  if (ageS >= 600) return `${Math.round(ageS / 60).toLocaleString(locale)} min`;
  return `${Math.round(ageS).toLocaleString(locale)} s`;
}

// Fixed row heights of the full view: the label column on the left must line up
// to the pixel with the bar rows on the right, otherwise the chart falls apart
// into two lists.
const H = { head: 30, row: 80, foot: 26 } as const;

// Height of the reference line above the generation row — computed from the
// measured values so it cannot lie. `- 8` = paddingBottom of the row.
const GEN_BAR_AREA = H.row - 8;
const GEN_MEAN_PCT =
  (Object.values(MODE_FACTS).reduce((a, f) => a + f.tokensPerSec, 0) /
    Object.keys(MODE_FACTS).length /
    ROW_MAX.tokens) *
  100;
const GEN_REFERENCE_TOP = H.head + GEN_BAR_AREA * (1 - GEN_MEAN_PCT / 100);

// ── kleine Bausteine ─────────────────────────────────────────────────────────

function num(locale: string, value: number, digits = 1): string {
  return value.toLocaleString(locale, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

/** Live values of the device as one line — for the header of the host row. */
export function deviceLiveSummary(
  device: Device,
  locale: string,
  units: { watt: string; temp: string },
): string | null {
  const s = device.device_state;
  if (!s) return null;
  const parts = [
    s.gpu_clock_mhz != null ? `${s.gpu_clock_mhz} MHz` : null,
    s.gpu_power_w != null ? `${num(locale, s.gpu_power_w)} ${units.watt}` : null,
    s.gpu_temp_c != null ? `${s.gpu_temp_c} ${units.temp}` : null,
  ].filter(Boolean);
  return parts.length > 0 ? parts.join(" · ") : null;
}

// ── Full view: switch and chart in one object ────────────────────────────────

function Bar({
  pct,
  active,
  tone,
  flat,
  testId,
}: {
  pct: number;
  active: boolean;
  /** "speed" = the row that does NOT change — it carries the accent. */
  tone: "speed" | "cost";
  /** Reduced motion: set the state without a transition. */
  flat: boolean;
  testId: string;
}) {
  // Scale instead of animating height: `height` forces a new layout on EVERY frame
  // and stutters. `transform` runs on the GPU. The bar is
  // therefore always full height and squeezed down from the baseline.
  const scale = Math.min(Math.max(pct, 0), 100) / 100;
  const background =
    tone === "speed"
      ? active
        ? C.accent
        : C.accentDeep
      : active
        ? C.textSecondary
        : C.textDim;
  return (
    // Baseline: the bars visibly stand on a floor, otherwise they float
    // and the heights cannot be compared.
    <div
      className="flex-1 flex items-end justify-center"
      style={{ height: "100%", borderBottom: `1px solid ${C.borderActive}` }}
    >
      <motion.div
        data-testid={testId}
        className="rounded-t-[3px]"
        // Not the full column width: otherwise you read blocks, not bars.
        style={{ width: "34%", height: "100%", transformOrigin: "bottom" }}
        initial={false}
        animate={{ scaleY: scale, background }}
        transition={flat ? { duration: 0 } : { duration: 0.4, ease: [0.16, 1, 0.3, 1] }}
      />
    </div>
  );
}

/** Row label. Sits on the baseline so name and bar foot
 *  are at the same height — otherwise the label floats in the middle and
 *  visually belongs to no row. */
function RowLabel({ name, unit }: { name: string; unit: string }) {
  return (
    <div
      className="flex flex-col justify-end"
      style={{ height: H.row, paddingBottom: 8, lineHeight: 1.25 }}
    >
      <span className="text-[11px]" style={{ color: C.textMuted }}>{name}</span>
      <span className="text-[9px]" style={{ color: C.textDim }}>{unit}</span>
    </div>
  );
}

function ModeScale({
  current,
  target,
  pending,
  disabled,
  onPick,
}: {
  /** Actual state from the device. null = the device has not reported anything yet. */
  current: GpuMode | null;
  /** Target state (optimistic), if one is set. */
  target: GpuMode | null;
  pending: boolean;
  disabled: boolean;
  onPick: (mode: GpuMode) => void;
}) {
  const t = useTranslations("runtimes.devices");
  const reduce = useReducedMotion();
  const flat = !!reduce;

  // The filled tab ALWAYS marks the actual state. If no actual state is known,
  // it falls under the target. If BOTH are open, nothing is highlighted
  // at all — a tab on "eco" would claim a setting that
  // nobody made.
  const selected = current ?? target;
  const solidIndex = selected ? GPU_MODES.indexOf(selected) : -1;
  const targetIndex = target ? GPU_MODES.indexOf(target) : -1;
  const showTarget = pending && targetIndex >= 0 && targetIndex !== solidIndex;

  const highlighted = showTarget ? targetIndex : solidIndex;

  return (
    <div>
      {/* Scale label: cool/economical on the left, hot/fast on the right. */}
      <div
        className="flex items-center justify-between mb-2 text-[10px] uppercase"
        style={{ letterSpacing: "0.06em", color: C.textDim }}
      >
        <span>{t("scaleLow")}</span>
        <span
          aria-hidden
          className="flex-1 mx-3"
          style={{ height: "1px", background: `linear-gradient(90deg, ${C.border}, ${C.borderActive})` }}
        />
        <span>{t("scaleHigh")}</span>
      </div>

      <div className="flex">
        {/* Label column — same heights as the bar rows. */}
        <div className="shrink-0 w-[64px] sm:w-[76px] flex flex-col">
          <div style={{ height: H.head }} />
          <RowLabel name={t("rowGeneration")} unit={t("unitTokens")} />
          <RowLabel name={t("rowPower")} unit={t("unitWatt")} />
          <RowLabel name={t("rowHeat")} unit={t("unitTemp")} />
          <div
            className="flex items-center text-[10px]"
            style={{ height: H.foot, color: C.textDim }}
          >
            {t("rowPrefill")}
          </div>
        </div>

        {/* Spaltenfeld mit gleitendem Reiter darunter. */}
        <div className="relative flex-1" role="radiogroup" aria-label={t("modeGroupLabel")}>
          {solidIndex >= 0 && (
            <motion.div
              data-testid="mode-indicator"
              aria-hidden
              className="absolute top-0 bottom-0 rounded-lg pointer-events-none"
              style={{
                width: "25%",
                left: 0,
                background: C.bgElevated,
                border: `1px solid ${C.borderActive}`,
              }}
              initial={false}
              animate={{ x: `${solidIndex * 100}%` }}
              transition={flat ? { duration: 0 } : { type: "spring", stiffness: 420, damping: 34 }}
            />
          )}

          {/* Dashed outline = target, while the device catches up.
              Breathes slowly — waiting, not an error. */}
          {showTarget && (
            <motion.div
              data-testid="mode-target-outline"
              aria-hidden
              className="absolute top-0 bottom-0 rounded-lg pointer-events-none"
              style={{ width: "25%", left: 0, border: `1px dashed ${C.info}`, background: alpha(C.info, 0.06) }}
              initial={false}
              animate={
                flat
                  ? { x: `${targetIndex * 100}%`, opacity: 1 }
                  : { x: `${targetIndex * 100}%`, opacity: [0.45, 1, 0.45] }
              }
              transition={
                flat
                  ? { duration: 0 }
                  : {
                      x: { type: "spring", stiffness: 420, damping: 34 },
                      opacity: { duration: 2.2, repeat: Infinity, ease: "easeInOut" },
                    }
              }
            />
          )}

          {/* Reference line above the generation row: it touches all four
              bars. Computed from the measured values, not set — if the
              levels were different speeds, the line would visibly miss. */}
          <div
            aria-hidden
            className="absolute pointer-events-none"
            style={{ left: 0, right: 0, top: GEN_REFERENCE_TOP, borderTop: `1px dashed ${C.borderAccent}` }}
          />

          <div className="relative grid grid-cols-4">
            {GPU_MODES.map((mode, i) => {
              const f = MODE_FACTS[mode];
              const active = i === highlighted;
              return (
                <button
                  key={mode}
                  type="button"
                  role="radio"
                  aria-checked={current === mode}
                  aria-label={t(MODE_LABEL_KEY[mode])}
                  title={modeHint(t, mode)}
                  disabled={disabled}
                  onClick={() => onPick(mode)}
                  data-testid={`mode-${mode}`}
                  data-active={active ? "true" : "false"}
                  className="flex flex-col text-center rounded-lg cursor-pointer disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-1"
                  style={{ ["--tw-ring-color" as string]: C.borderAccent }}
                >
                  <span
                    className="flex items-center justify-center gap-1 text-[12px]"
                    style={{
                      height: H.head,
                      fontWeight: active ? 600 : 500,
                      color: active ? C.textPrimary : C.textMuted,
                    }}
                  >
                    {f.risky && (
                      <AlertTriangle
                        size={10}
                        aria-hidden
                        style={{ color: active ? STATUS_TEXT.warning : C.textDim }}
                      />
                    )}
                    {t(MODE_LABEL_KEY[mode])}
                  </span>

                  <span className="flex" style={{ height: H.row, paddingBottom: 8 }}>
                    <Bar testId={`bar-generation-${mode}`} pct={(f.tokensPerSec / ROW_MAX.tokens) * 100} active={active} tone="speed" flat={flat} />
                  </span>
                  <span className="flex" style={{ height: H.row, paddingBottom: 8 }}>
                    <Bar testId={`bar-power-${mode}`} pct={(f.watt / ROW_MAX.watt) * 100} active={active} tone="cost" flat={flat} />
                  </span>
                  <span className="flex" style={{ height: H.row, paddingBottom: 8 }}>
                    <Bar testId={`bar-heat-${mode}`} pct={(f.tempC / ROW_MAX.temp) * 100} active={active} tone="cost" flat={flat} />
                  </span>

                  <span
                    className="flex items-center justify-center tabular-nums text-[10px]"
                    style={{
                      height: H.foot,
                      color: f.prefillPenaltyPct > 0 ? C.textMuted : C.textDim,
                    }}
                  >
                    {f.prefillPenaltyPct > 0 ? `+${f.prefillPenaltyPct} %` : "±0 %"}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}

function FactsReadout({ mode }: { mode: GpuMode }) {
  const t = useTranslations("runtimes.devices");
  const locale = useLocale();
  const f = MODE_FACTS[mode];
  const items = [
    { k: "factGeneration", v: `${num(locale, f.tokensPerSec)} ${t("unitTokens")}` },
    { k: "factPrefill", v: f.prefillPenaltyPct > 0 ? `+${f.prefillPenaltyPct} %` : `±0 %` },
    { k: "factPower", v: `${num(locale, f.watt)} ${t("unitWatt")}` },
    { k: "factHeat", v: `${f.tempC} ${t("unitTemp")}` },
  ];
  return (
    <div className="grid grid-cols-2 sm:grid-cols-4 gap-x-4 gap-y-2 mt-3">
      {items.map((it) => (
        <div key={it.k} className="flex flex-col">
          <span className="text-[10px]" style={{ color: C.textDim }}>{t(it.k)}</span>
          <span className="tabular-nums text-[15px] font-semibold" style={{ color: C.textPrimary }}>
            {it.v}
          </span>
        </div>
      ))}
    </div>
  );
}

// ── Compact view: the switch as it appears in the row ────────────────────────

/**
 * Four segments with the power value per level and a bar whose length carries
 * the consumption. The staircase from left to right is half the message;
 * the other half is the sentence below, because it cannot be drawn on this
 * surface (equal-height bars would look like a drawing error).
 */
function CompactModeSwitch({
  current,
  target,
  pending,
  disabled,
  onPick,
}: {
  current: GpuMode | null;
  target: GpuMode | null;
  pending: boolean;
  disabled: boolean;
  onPick: (mode: GpuMode) => void;
}) {
  const t = useTranslations("runtimes.devices");
  const locale = useLocale();
  const reduce = useReducedMotion();
  const flat = !!reduce;

  const selected = current ?? target;
  const solidIndex = selected ? GPU_MODES.indexOf(selected) : -1;
  const targetIndex = target ? GPU_MODES.indexOf(target) : -1;
  const showTarget = pending && targetIndex >= 0 && targetIndex !== solidIndex;
  const highlighted = showTarget ? targetIndex : solidIndex;

  return (
    <div
      className="relative rounded-lg overflow-hidden"
      style={{ background: C.bgBase, border: `1px solid ${C.border}` }}
      role="radiogroup"
      aria-label={t("modeGroupLabel")}
    >
      {solidIndex >= 0 && (
        <motion.div
          data-testid="compact-indicator"
          aria-hidden
          className="absolute top-0 bottom-0 rounded-md pointer-events-none"
          style={{
            width: "25%",
            left: 0,
            background: C.bgElevated,
            border: `1px solid ${C.borderActive}`,
          }}
          initial={false}
          animate={{ x: `${solidIndex * 100}%` }}
          transition={flat ? { duration: 0 } : { type: "spring", stiffness: 420, damping: 34 }}
        />
      )}

      {showTarget && (
        <motion.div
          data-testid="compact-target-outline"
          aria-hidden
          className="absolute top-0 bottom-0 rounded-md pointer-events-none"
          style={{ width: "25%", left: 0, border: `1px dashed ${C.info}`, background: alpha(C.info, 0.06) }}
          initial={false}
          animate={
            flat
              ? { x: `${targetIndex * 100}%`, opacity: 1 }
              : { x: `${targetIndex * 100}%`, opacity: [0.45, 1, 0.45] }
          }
          transition={
            flat
              ? { duration: 0 }
              : {
                  x: { type: "spring", stiffness: 420, damping: 34 },
                  opacity: { duration: 2.2, repeat: Infinity, ease: "easeInOut" },
                }
          }
        />
      )}

      <div className="relative grid grid-cols-4">
        {GPU_MODES.map((mode, i) => {
          const f = MODE_FACTS[mode];
          const active = i === highlighted;
          return (
            <button
              key={mode}
              type="button"
              role="radio"
              aria-checked={current === mode}
              aria-label={t(MODE_LABEL_KEY[mode])}
              title={modeHint(t, mode)}
              disabled={disabled}
              onClick={() => onPick(mode)}
              data-testid={`compact-mode-${mode}`}
              data-active={active ? "true" : "false"}
              className="flex flex-col items-center justify-center gap-1 px-1 py-1.5 min-h-11 sm:min-h-0 cursor-pointer disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-1"
              style={{ ["--tw-ring-color" as string]: C.borderAccent }}
            >
              {/* One line from sm up — the slot tile is full, every extra
                  line costs real space there. On a phone, with four
                  columns "boost" and "≈60 W" do not fit side by side (they were
                  cut off), so they stack. The "≈" visibly separates the
                  reference measurement from the live values in the
                  telemetry column next to it (HONESTY RULE). */}
              <span
                className="flex flex-col sm:flex-row items-center sm:gap-1 leading-none text-[11px]"
                style={{
                  fontWeight: active ? 600 : 500,
                  color: active ? C.textPrimary : C.textMuted,
                }}
              >
                <span className="flex items-center gap-1 whitespace-nowrap">
                  {f.risky && (
                    <AlertTriangle
                      size={9}
                      aria-hidden
                      style={{ color: active ? STATUS_TEXT.warning : C.textDim }}
                    />
                  )}
                  {t(MODE_LABEL_KEY[mode])}
                </span>
                <span
                  className="tabular-nums whitespace-nowrap text-[9px] font-normal"
                  style={{ color: active ? C.textMuted : C.textDim }}
                >
                  ≈{num(locale, f.watt, 0)} {t("unitWatt")}
                </span>
              </span>
              {/* Power staircase: length carries the consumption. Set statically and
                  scaled via transform — no layout, no stutter. */}
              <span
                aria-hidden
                data-testid={`compact-bar-${mode}`}
                className="w-full rounded-full"
                style={{
                  height: "4px",
                  background: active ? C.accentDeep : C.textDim,
                  opacity: active ? 1 : 0.8,
                  transform: `scaleX(${f.watt / ROW_MAX.watt})`,
                  transformOrigin: "left",
                }}
              />
            </button>
          );
        })}
      </div>
    </div>
  );
}

// ── Der Streifen in der Slot-Kachel ─────────────────────────────────────────

/**
 * The state + click logic behind the mode switch — extracted so that
 * `DeviceModeStrip` (full row with label/details/chart) and
 * `CompactDeviceModeSwitch` (runtimes stage v2, bare set of four for
 * `stage/MemberRow.tsx`) share the same lock/catch-up/mutation logic
 * instead of maintaining it twice. Pure state logic, no JSX.
 */
/**
 * Exported (Cockpit PR 5, spec §4.2): the mode list in the cockpit shares
 * the same lock/catch-up/mutation logic with the set of four on the card, instead of
 * inventing a second state that could drift apart — "card
 * (set of four) and cockpit show the same state" (spec §4).
 */
export function useDeviceModeControl(device: Device, canControl: boolean) {
  const queryClient = useQueryClient();

  const state = device.device_state;
  const currentMode: GpuMode | null =
    state && state.gpu_mode !== "unknown" ? (state.gpu_mode as GpuMode) : null;

  // Optimistic target: the click should be visible immediately, even though the device
  // only reacts at the next heartbeat. Once the server has confirmed,
  // `device.desired_state` leads again — otherwise a change by someone else
  // (another user, second tab) would be silently overwritten here.
  const [optimistic, setOptimistic] = useState<GpuMode | null>(null);
  const [pickedAt, setPickedAt] = useState<number | null>(null);
  const [elapsed, setElapsed] = useState(0);

  const targetMode: GpuMode | null = optimistic ?? device.desired_state?.gpu_mode ?? null;

  // Locked = a click could not do anything. Then there is also no
  // "being applied": the waiting would never end, and the lock hint
  // says instead what has to happen first.
  const lock = switchLockFor(device);
  const pending = !lock && !!targetMode && targetMode !== currentMode;

  useEffect(() => {
    if (optimistic && currentMode === optimistic) {
      setOptimistic(null);
      setPickedAt(null);
    }
  }, [optimistic, currentMode]);

  useEffect(() => {
    if (!pending || pickedAt === null) return;
    const id = setInterval(() => setElapsed((Date.now() - pickedAt) / 1000), 250);
    return () => clearInterval(id);
  }, [pending, pickedAt]);

  const mutation = useMutation({
    // PUT replaces the target state completely — the other settings
    // (oom_guard, mtu, …) must be included, otherwise a mode change deletes them.
    mutationFn: (mode: GpuMode) => {
      const next: DesiredState = { ...(device.desired_state ?? {}), gpu_mode: mode };
      return api.nodes.setDesiredState(device.host_id, next);
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["devices"] }),
    onError: () => {
      // Failed means: there is no target. The dashed outline
      // has to go, otherwise the operator waits for something that never comes.
      setOptimistic(null);
      setPickedAt(null);
    },
  });

  const pick = (mode: GpuMode) => {
    if (!canControl || lock || mode === targetMode) return;
    setOptimistic(mode);
    setPickedAt(Date.now());
    setElapsed(0);
    mutation.mutate(mode);
  };

  const remaining = Math.max(0, Math.ceil(HEARTBEAT_SECONDS - elapsed));
  const progressPct = Math.min(100, (elapsed / HEARTBEAT_SECONDS) * 100);
  const shownMode: GpuMode | null = targetMode ?? currentMode;

  return { state, currentMode, targetMode, lock, pending, mutation, pick, remaining, progressPct, shownMode, pickedAt };
}

/**
 * CompactDeviceModeSwitch — the bare set of four without label/details/chart,
 * for the runtimes stage v2 (spec §2 zone 3: "compact mode set of four").
 * Shares click logic/locks/pending with `DeviceModeStrip` via
 * `useDeviceModeControl` — only the presentation differs (no box, no
 * "details" button, no watts).
 */
/**
 * MiniModeSwitch — the four plain text segments from the mockup (`.seg.sm`),
 * for `CompactDeviceModeSwitch` (runtimes stage v2 zone 3). Second
 * visual check 2026-09-06 (review #438 finding A): `CompactModeSwitch`
 * (watt numbers, power staircase bars, warning triangle at boost, dark pill box)
 * is the row from the CURRENT slot tile (`DeviceModeStrip`) — the stage
 * explicitly demands ONLY the four mode names as a narrow, calm
 * segment bar, without any hint of measured values. No watt/bar/icon here
 * is intentional, not a forgotten expansion level.
 */
function MiniModeSwitch({
  current,
  target,
  pending,
  disabled,
  onPick,
}: {
  current: GpuMode | null;
  target: GpuMode | null;
  pending: boolean;
  disabled: boolean;
  onPick: (mode: GpuMode) => void;
}) {
  const t = useTranslations("runtimes.devices");
  const selected = current ?? target;
  const showTarget = pending && target != null && target !== selected;
  const highlighted = showTarget ? target : selected;

  return (
    <div
      className="inline-flex rounded-[3px] overflow-hidden"
      style={{ border: `1px solid ${C.border}` }}
      role="radiogroup"
      aria-label={t("modeGroupLabel")}
    >
      {GPU_MODES.map((mode, i) => {
        const active = mode === highlighted;
        return (
          <button
            key={mode}
            type="button"
            role="radio"
            aria-checked={current === mode}
            aria-label={t(MODE_LABEL_KEY[mode])}
            title={modeHint(t, mode)}
            disabled={disabled}
            onClick={() => onPick(mode)}
            data-testid={`mini-mode-${mode}`}
            data-active={active ? "true" : "false"}
            className="font-mono uppercase px-2.5 flex items-center justify-center cursor-pointer disabled:cursor-not-allowed min-h-11 sm:min-h-0"
            style={{
              fontSize: "11px",
              letterSpacing: "0.04em",
              height: "30px",
              background: active ? C.accentSubtle : "transparent",
              color: active ? C.accent : C.textMuted,
              borderRight: i < GPU_MODES.length - 1 ? `1px solid ${C.border}` : "none",
            }}
          >
            {t(MODE_LABEL_KEY[mode])}
          </button>
        );
      })}
    </div>
  );
}

export function CompactDeviceModeSwitch({
  device,
  canControl,
}: {
  device: Device;
  canControl: boolean;
}) {
  const { currentMode, targetMode, lock, pending, mutation, pick } = useDeviceModeControl(device, canControl);
  return (
    <div style={lock ? { opacity: 0.5 } : undefined} data-testid="compact-device-mode-switch">
      <MiniModeSwitch
        current={currentMode}
        target={lock ? null : targetMode}
        pending={pending}
        disabled={!canControl || !!lock || mutation.isPending}
        onPick={pick}
      />
    </div>
  );
}

export function DeviceModeStrip({
  device,
  canControl,
}: {
  device: Device;
  canControl: boolean;
}) {
  const t = useTranslations("runtimes.devices");
  const locale = useLocale();
  const reduce = useReducedMotion();

  const [open, setOpen] = useState(false);

  const { state, currentMode, targetMode, lock, pending, mutation, pick, remaining, progressPct, shownMode, pickedAt } =
    useDeviceModeControl(device, canControl);

  return (
    <div
      data-testid="device-control"
      data-slug={device.slug}
      className="flex flex-col gap-2 px-4 py-2.5"
      style={{ borderTop: `1px solid ${C.borderSubtle}`, background: C.bgBase }}
    >
      <div className="flex flex-col sm:flex-row sm:items-center gap-1.5 sm:gap-2.5">
        {/* Says what the strip is — the tile already carries two other
            switches (recipe, start/stop), it must not blur with them.
            Also visible on the phone, there above the switch: four mode
            names without a heading do not explain themselves. */}
        <span
          className="shrink-0 text-[10px] font-medium uppercase"
          style={{ color: C.textDim, letterSpacing: "0.08em" }}
        >
          {t("stripLabel")}
        </span>
        {/* Locked: visibly dimmed, and without a target marker — a tab
            on the target would claim a setting that the box never
            confirmed. */}
        <div className="flex-1 min-w-0" style={lock ? { opacity: 0.55 } : undefined}>
          <CompactModeSwitch
            current={currentMode}
            target={lock ? null : targetMode}
            pending={pending}
            disabled={!canControl || !!lock || mutation.isPending}
            onPick={pick}
          />
        </div>
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          data-testid="device-toggle-detail"
          className="shrink-0 flex items-center gap-1 rounded-md px-2 min-h-11 sm:min-h-7 cursor-pointer text-[11px]"
          style={{ color: C.textMuted, border: `1px solid ${C.border}` }}
        >
          {t("details")}
          <ChevronDown
            size={12}
            aria-hidden
            className="transition-transform duration-150 motion-reduce:transition-none"
            style={{ transform: open ? "rotate(180deg)" : "none" }}
          />
        </button>
      </div>

      {/* Collapsed (default, operator request 2026-09-03): only the
          switch row. What is below — explanatory sentence, lock/catch-up
          hints, chart — is opened by the details button. So that a lock,
          an ongoing catch-up or an error does not become invisible,
          a short chip then appears in the row: one word, not a paragraph. */}
      {!open && (lock || pending || device.last_error || mutation.isError || shownMode === "boost") && (
        <div className="flex flex-wrap items-center gap-1.5 -mt-0.5">
          {lock && (
            <span
              data-testid="device-status-chip"
              data-kind="lock"
              className="inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 text-[10px] font-medium"
              style={{ color: STATUS_TEXT.warning, border: `1px solid ${alpha(C.warning, 0.33)}` }}
            >
              <Lock size={10} aria-hidden />
              {t("chipLocked")}
            </span>
          )}
          {pending && (
            <span
              data-testid="device-status-chip"
              data-kind="pending"
              className="inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 text-[10px] font-medium tabular-nums"
              style={{ color: C.info, border: `1px solid ${alpha(C.info, 0.33)}` }}
            >
              {mutation.isPending && <Loader2 size={10} className="animate-spin" aria-hidden />}
              {t("pendingTo", { mode: t(MODE_LABEL_KEY[targetMode as GpuMode]) })}
              {pickedAt !== null && remaining > 0 ? ` · ${remaining} s` : ""}
            </span>
          )}
          {(device.last_error || mutation.isError) && (
            <span
              data-testid="device-status-chip"
              data-kind="error"
              className="inline-flex items-center rounded-sm px-1.5 py-0.5 text-[10px] font-medium"
              style={{ color: STATUS_TEXT.error, border: `1px solid ${alpha(C.error, 0.33)}` }}
            >
              {t("chipError")}
            </span>
          )}
          {!lock && shownMode === "boost" && (
            <span
              data-testid="device-status-chip"
              data-kind="boost"
              className="inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 text-[10px] font-medium"
              style={{ color: STATUS_TEXT.warning, border: `1px solid ${alpha(C.warning, 0.33)}` }}
            >
              <AlertTriangle size={10} aria-hidden />
              {t("chipBoost")}
            </span>
          )}
        </div>
      )}

      {open && (<>
      {/* The key message — visible once the details are open. Without it nobody
          understands why one would voluntarily choose the most economical level. With
          "Measured:" in front, so it is not read as a live value of this box
          (HONESTY RULE). */}
      <p className="text-[11px]" style={{ color: C.textSecondary, lineHeight: 1.45 }}>
        {shownMode
          ? t("sameSpeedShort", { tokens: `${num(locale, MODE_FACTS[shownMode].tokensPerSec)} ${t("unitTokens")}` })
          : t("sameSpeed")}
      </p>

      {/* Locked — one sentence on what is missing. Warning ochre: the box is not broken,
          MC just cannot set it right now. The switch stays visible,
          so it is clear that it exists. */}
      {lock && (
        <div
          data-testid="device-lock-hint"
          data-lock={lock}
          className="flex items-start gap-2 rounded-lg px-2.5 py-1.5"
          style={{ background: alpha(C.warning, 0.06), border: `1px solid ${alpha(C.warning, 0.2)}` }}
        >
          <Lock size={11} aria-hidden style={{ color: STATUS_TEXT.warning, marginTop: 2 }} />
          <span className="text-[11px]" style={{ color: STATUS_TEXT.warning, lineHeight: 1.45 }}>
            {lock === "no_device_state" && t("lockNoDeviceState")}
            {lock === "stale" &&
              (device.age_s != null
                ? t("lockStale", { age: ageLabel(locale, device.age_s) })
                : t("lockStaleNever"))}
            {lock === "unknown_mode" && (
              <>
                {t("lockUnknownMode")}{" "}
                <code className="font-mono text-[10px]">--install --allow-control</code>{" "}
                {t("lockUnknownModeTail")}
              </>
            )}
          </span>
        </div>
      )}

      {/* Nachziehen — Info-Blau, mit sichtbarem Fortschritt statt Spinner. */}
      {pending && (
        <div
          data-testid="device-pending"
          className="rounded-lg px-2.5 py-1.5"
          style={{ background: alpha(C.info, 0.06), border: `1px solid ${alpha(C.info, 0.2)}` }}
        >
          <div className="flex items-center gap-2 text-[11px]" style={{ color: C.info }}>
            {mutation.isPending && <Loader2 size={11} className="animate-spin" aria-hidden />}
            <span>
              {t("pendingTo", { mode: t(MODE_LABEL_KEY[targetMode as GpuMode]) })}
              {pickedAt !== null && remaining > 0 ? ` · ${t("pendingSeconds", { seconds: remaining })}` : ""}
            </span>
          </div>
          {/* Progress only if we know when the switch happened. If the
              target came from elsewhere, any fill would be a guess — a full bar
              would look like "done". */}
          {pickedAt !== null && (
            <div className="mt-1 rounded-full overflow-hidden" style={{ height: "2px", background: alpha(C.info, 0.15) }}>
              {/* scaleX instead of width: re-laying out every frame for 15 seconds
                  would be visible. */}
              <div
                style={{
                  height: "100%",
                  background: C.info,
                  width: "100%",
                  transform: `scaleX(${progressPct / 100})`,
                  transformOrigin: "left",
                  transition: reduce ? "none" : "transform 0.25s linear",
                }}
              />
            </div>
          )}
          <p className="mt-1 text-[10px]" style={{ color: C.textDim }}>
            {t("pendingHint")}
          </p>
        </div>
      )}

      {/* boost is the only level that endangers the box — say it exactly once,
          calmly, and only when it is selected. */}
      {shownMode === "boost" && (
        <div
          data-testid="device-boost-warning"
          className="flex items-start gap-2 rounded-lg px-2.5 py-1.5"
          style={{ background: alpha(C.warning, 0.06), border: `1px solid ${alpha(C.warning, 0.2)}` }}
        >
          <AlertTriangle size={11} aria-hidden style={{ color: STATUS_TEXT.warning, marginTop: 2 }} />
          <span className="text-[11px]" style={{ color: STATUS_TEXT.warning, lineHeight: 1.45 }}>
            {t("boostRiskHint")}
          </span>
        </div>
      )}

      {device.last_error && (
        <div
          data-testid="device-last-error"
          className="rounded-lg px-2.5 py-1.5 text-[11px]"
          style={{ background: alpha(C.error, 0.06), border: `1px solid ${alpha(C.error, 0.15)}`, color: STATUS_TEXT.error }}
        >
          {t("deviceError", { error: device.last_error })}
        </div>
      )}

      {mutation.isError && (
        <div
          data-testid="device-apply-failed"
          className="rounded-lg px-2.5 py-1.5 text-[11px]"
          style={{ background: alpha(C.error, 0.06), border: `1px solid ${alpha(C.error, 0.15)}`, color: STATUS_TEXT.error }}
        >
          {t("applyFailed")}
        </div>
      )}

      {!state && !lock && (
        <p data-testid="device-no-report" className="text-[11px]" style={{ color: C.textMuted }}>
          {t("notReporting")}
        </p>
      )}

      {!canControl && (
        <p className="text-[10px]" style={{ color: C.textDim }}>{t("readOnlyHint")}</p>
      )}

      {/* Volle Ansicht: das Diagramm, das die Behauptung „gleich schnell"
          belegt, statt sie nur zu behaupten. */}
      {(
        <div
          data-testid="device-detail"
          className="rounded-lg px-3 py-3 mt-0.5"
          style={{ background: C.bgSurface, border: `1px solid ${C.border}` }}
        >
          <ModeScale
            current={currentMode}
            target={lock ? null : targetMode}
            pending={pending}
            disabled={!canControl || !!lock || mutation.isPending}
            onPick={pick}
          />
          <p className="mt-3 text-[11px]" style={{ color: C.textSecondary, lineHeight: 1.45 }}>
            {t("sameSpeed")}
          </p>
          {shownMode && <FactsReadout mode={shownMode} />}
          <p className="mt-2 text-[10px]" style={{ color: C.textDim }}>
            {t("measuredNote")}
          </p>
        </div>
      )}
      </>)}
    </div>
  );
}

// ── Device data for the host list ────────────────────────────────────────────

/**
 * All devices at once, as a map host_id → device.
 *
 * One query for the whole list instead of one per row: the backend serves
 * `/nodes/devices` exactly for this. Only paired boxes are included — a
 * host without a node agent does not appear and therefore gets no
 * switch either (and no empty area where one could be).
 */
export function useDevices(): Map<string, Device> {
  const { data } = useQuery<Device[]>({
    queryKey: ["devices"],
    queryFn: api.nodes.devices,
    // The agent reports every 15 s — polling more often gains nothing,
    // less often would leave "being applied" up for too long.
    refetchInterval: 10_000,
  });
  const map = new Map<string, Device>();
  for (const d of data ?? []) map.set(d.host_id, d);
  return map;
}

export { REASON_LABEL_KEY };
