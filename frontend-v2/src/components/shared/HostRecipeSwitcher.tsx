"use client";

/**
 * HostRecipeSwitcher — der EINE Rezept-Umschalter je Box.
 *
 * Contract 02.09.2026 (docs/plans/2026-09-02-rezept-umschalter-vertrag.md):
 * the device tile (SlotStage) and the detail panel show the same list from
 * the same source — GET /hosts/{host_id}/recipes. That is why the whole
 * switcher lives here in one component and not twice.
 *
 * What the backend says is shown, not recalculated:
 *   - two groups by `topology.nodes` ("This box only" · "Both boxes")
 *   - order running → startable → greyed out
 *   - greyed out = `startable:false`, with `reason` as a sentence IN the row (there is no
 *     hover on a phone, a tooltip would be invisible there)
 *   - "running" only when `running:true`; after the click "starting …" until the
 *     list itself flips — no faked state
 *   - errors (409/422) stay as a sentence until the operator
 *     dismisses them — a toast would be gone before it could be read
 *
 * Two clicks to start (choose → confirm): a start kicks the box's
 * running model out, which must never be a single mis-click.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import { ChevronDown } from "lucide-react";
import { api } from "@/lib/api";
import { pausedRuntimeDetail } from "@/lib/recipeStart";
import { C, STATUS, STATUS_TEXT, alpha } from "@/lib/colors";
import { useHeadConflictText } from "@/components/heads/HeadOccupancy";
import type { HostRecipe } from "@/lib/types";
import { benchEnabled, scheduleBenchAutoTest } from "@/lib/benchLinks";

// One key for all readers — SlotStage, the detail panel and the deploy in the
// model browser invalidate the same cache entry.
export const hostRecipesKey = (hostId: string) => ["hosts", hostId, "recipes"] as const;

/**
 * After a start we poll the list until `running` flips. If a
 * recipe is still not running after this deadline, the "starting …" display is no longer
 * honest (the start probably failed) — then the list again shows
 * only what the backend reports.
 */
const STARTING_TIMEOUT_MS = 15 * 60 * 1000;
const POLL_WHILE_STARTING_MS = 5_000;

export function useHostRecipes(hostId: string | null | undefined, opts?: { poll?: boolean }) {
  return useQuery({
    queryKey: hostRecipesKey(hostId ?? ""),
    queryFn: () => api.hosts.recipes(hostId as string),
    enabled: !!hostId,
    staleTime: 30_000,
    refetchInterval: opts?.poll ? POLL_WHILE_STARTING_MS : false,
    refetchOnWindowFocus: false,
  });
}

// Presentation order within a group. The backend already delivers the
// list sorted like this; we re-sort stably so that the order
// is also right after splitting into two groups.
function rank(r: HostRecipe): number {
  if (r.running) return 0;
  if (r.startable) return 1;
  return 2;
}

export function groupHostRecipes(recipes: HostRecipe[]): { solo: HostRecipe[]; duo: HostRecipe[] } {
  const sorted = [...recipes].sort((a, b) => rank(a) - rank(b));
  return {
    solo: sorted.filter((r) => r.topology.nodes === 1),
    duo: sorted.filter((r) => r.topology.nodes !== 1),
  };
}

/**
 * request() throws `API 409: {"detail":"…"}`. The operator should read the sentence from
 * `detail`, not the JSON around it — that is exactly why the backend sends
 * reasons as sentences (contract: "grey-out reasons are sentences, not codes").
 */
export function humanApiError(err: Error): string {
  const m = /^API \d+: ([\s\S]*)$/.exec(err.message);
  if (!m) return err.message;
  try {
    const parsed = JSON.parse(m[1]) as { detail?: unknown };
    if (typeof parsed.detail === "string" && parsed.detail.trim()) return parsed.detail;
  } catch {
    // not JSON — then the text itself is the message
  }
  return m[1];
}

const MENU_WIDTH = 380;
const MENU_MARGIN = 8;

/**
 * Duo start (P3): the recipe runs across two boxes. Which one is the second
 * is decided by the operator in the confirmation row — not secretly by the
 * backend. Three cases, all from real fields:
 *   - several candidates → selection field
 *   - exactly one        → its name as text (nothing to choose)
 *   - none               → start blocked, with the reason as a sentence
 * If the recipe lacks the environment mapping (`env_ready:false`), the start is
 * likewise blocked — MC could not write the .env on the head.
 */
/**
 * Pre-flight hints (P4): the backend checks RAM and disk of all target boxes
 * from telemetry and sends sentences. They block nothing — a hard
 * violation comes as `startable:false` with `reason`. Older backends do not send
 * the field; then there is simply nothing to show.
 */
export function capacityWarnings(recipe: HostRecipe): string[] {
  return recipe.capacity?.warnings ?? [];
}

export function duoStartBlocker(recipe: HostRecipe): "env" | "no-worker" | null {
  if (recipe.topology.nodes === 1) return null;
  if (recipe.env_ready === false) return "env";
  if (recipe.candidate_workers.length === 0) return "no-worker";
  return null;
}

export function HostRecipeSwitcher({
  hostId,
  hostName = null,
  servingName = null,
  compact = false,
  hideWhenEmpty = false,
  label = null,
  primary = false,
  secondary = false,
  blockedBy = null,
  onBlocked,
  onActiveChange,
}: {
  hostId: string;
  /** Name of this box — the success message of a duo start names both boxes. */
  hostName?: string | null;
  /** Name of what the box is currently running — as a fallback label when
   *  no recipe reports `running` (e.g. a model outside the catalogue). */
  servingName?: string | null;
  /** Smaller trigger button, matching the action buttons in the panel. */
  compact?: boolean;
  /** Detail panel: without recipes there is nothing to switch there — the tile
   *  on the other hand always shows the trigger so the row does not disappear. */
  hideWhenEmpty?: boolean;
  /** Runtimes stage v2 (spec §2 zone 4): "Switch model"/"Start model"/"Other
   *  model" instead of the running recipe name — the recipe is already in the
   *  card title there, the trigger is an action, not a second status value. */
  label?: string | null;
  /** Runtimes stage v2: accent surface + dark text instead of the quiet
   *  register row — for the card's primary action (Switch/Start model). */
  primary?: boolean;
  /** Bench W1 P1: on the card that leads with "Testen" the switch is the
   *  second action — a bordered button in the sans voice, 44px tall. */
  secondary?: boolean;
  /** Head launcher §6.7: a head works on this box — switching would cut it
   *  off. The trigger stays clickable, but a click opens nothing: it calls
   *  `onBlocked` so the caller can show the reason at that moment. The
   *  backend guard (409 head_on_box) stays the real protection. */
  blockedBy?: string | null;
  onBlocked?: () => void;
  /** Bench W1 (review M4): the list or the confirmation is open — the card
   *  then demotes its own primary ("Testen"), so the dialog's "Starten" is
   *  the screen's one accent button (K11). */
  onActiveChange?: (active: boolean) => void;
}) {
  const t = useTranslations("runtimes.recipeSwitcher");
  const tBench = useTranslations("benchHome.autoTest");
  const locale = useLocale();
  const headConflictText = useHeadConflictText();
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState<HostRecipe | null>(null);
  const active = open || confirm != null;
  useEffect(() => {
    onActiveChange?.(active);
  }, [active, onActiveChange]);
  // Chosen worker box for the recipe in the confirmation row (duo only).
  const [workerHostId, setWorkerHostId] = useState<string | null>(null);
  const [starting, setStarting] = useState<{ slug: string; name: string; since: number; worker: string | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Bench W1 P1b: "Danach automatisch testen" — on by default, for THIS
  // switch only (reset whenever a recipe is picked). After the switch the
  // planned test (or why it could not be planned) is a quiet line.
  const [autoTest, setAutoTest] = useState(true);
  const [autoTestNote, setAutoTestNote] = useState<
    { kind: "scheduled"; notBefore: string | null } | { kind: "failed" } | null
  >(null);
  const [pos, setPos] = useState<{ top?: number; bottom?: number; left: number; width: number; maxHeight: number } | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  const recipesQuery = useHostRecipes(hostId, { poll: starting != null });
  const recipes = useMemo(() => recipesQuery.data ?? [], [recipesQuery.data]);
  const groups = useMemo(() => groupHostRecipes(recipes), [recipes]);
  const runningRecipe = recipes.find((r) => r.running) ?? null;

  // "starting …" ends as soon as the list reports the recipe as running — or
  // after the deadline, if it obviously is not coming any more.
  useEffect(() => {
    if (!starting) return;
    const nowRunning = recipes.some((r) => r.slug === starting.slug && r.running);
    if (nowRunning || Date.now() - starting.since > STARTING_TIMEOUT_MS) setStarting(null);
  }, [recipes, starting]);

  const startMutation = useMutation({
    // Solo stays a call without a body — only the duo start sends the
    // chosen worker box along ({"worker_host_id"}, contract P3).
    mutationFn: ({ recipe, worker }: { recipe: HostRecipe; worker: string | null; autoTest: boolean }) =>
      worker
        ? api.hosts.startRecipe(hostId, recipe.slug, { worker_host_id: worker })
        : api.hosts.startRecipe(hostId, recipe.slug),
    onMutate: ({ recipe, worker }) => {
      setError(null);
      setConfirm(null);
      setStarting({
        slug: recipe.slug,
        name: recipe.display_name,
        since: Date.now(),
        worker: recipe.candidate_workers.find((w) => w.host_id === worker)?.slug ?? null,
      });
    },
    onSuccess: (result, { recipe, autoTest: wantsTest }) => {
      // The backend names the box it actually took — we show that,
      // not our pre-selection (it might differ).
      if (result?.worker_slug) {
        setStarting((s) => (s ? { ...s, worker: result.worker_slug as string } : s));
      }
      queryClient.invalidateQueries({ queryKey: hostRecipesKey(hostId) });
      queryClient.invalidateQueries({ queryKey: ["runtimes"] });
      // A duo start changes the fleet's occupancy (runtime_hosts) and the
      // remembered autostart slug on the head — both hang off ["hosts"].
      queryClient.invalidateQueries({ queryKey: ["hosts"] });
      // Only after a successful switch, and never able to undo it: a failed
      // schedule is a quiet line, not an error (W1.11).
      if (wantsTest && benchEnabled) {
        scheduleBenchAutoTest(hostId, recipe.slug)
          .then((res) => {
            if (res) setAutoTestNote({ kind: "scheduled", notBefore: res.not_before });
          })
          .catch(() => setAutoTestNote({ kind: "failed" }));
      }
    },
    onError: (err: Error) => {
      setStarting(null);
      const paused = pausedRuntimeDetail(err);
      setError(
        paused
          ? t("startPaused", { slug: paused.runtime_slug })
          : (headConflictText(err) ?? t("startFailed", { message: humanApiError(err) })),
      );
    },
  });

  // A click outside closes the list and the confirmation, so does Escape.
  useEffect(() => {
    if (!open && confirm == null) return;
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (rootRef.current?.contains(target) || menuRef.current?.contains(target)) return;
      setOpen(false);
      setConfirm(null);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        setConfirm(null);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open, confirm]);

  // The list lives in a portal (the tile clips overflow) and
  // is clamped to the window edge — at 390 px phone width it must
  // neither stick out on the right nor be cut off at the bottom.
  useEffect(() => {
    if (!open) return;
    const update = () => {
      const el = triggerRef.current;
      if (!el) return;
      const r = el.getBoundingClientRect();
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const width = Math.min(MENU_WIDTH, vw - MENU_MARGIN * 2);
      const left = Math.max(MENU_MARGIN, Math.min(r.left, vw - width - MENU_MARGIN));
      const spaceBelow = vh - r.bottom - MENU_MARGIN;
      const spaceAbove = r.top - MENU_MARGIN;
      const dropUp = spaceBelow < 240 && spaceAbove > spaceBelow;
      const maxHeight = Math.max(160, Math.min(320, (dropUp ? spaceAbove : spaceBelow) - 4));
      setPos(
        dropUp
          ? { bottom: vh - r.top + 4, left, width, maxHeight }
          : { top: r.bottom + 4, left, width, maxHeight },
      );
    };
    update();
    window.addEventListener("scroll", update, true);
    window.addEventListener("resize", update);
    return () => {
      window.removeEventListener("scroll", update, true);
      window.removeEventListener("resize", update);
    };
  }, [open]);

  if (hideWhenEmpty && recipesQuery.isSuccess && recipes.length === 0) return null;

  const triggerLabel = label ?? runningRecipe?.display_name ?? servingName ?? t("selectRecipe");
  const isPending = startMutation.isPending || starting != null;

  const select = (recipe: HostRecipe) => {
    setOpen(false);
    setConfirm(recipe);
    setAutoTest(true);
    setAutoTestNote(null);
    // Pre-selection = first candidate (the same order the backend
    // would take without input) — the operator can change it.
    setWorkerHostId(recipe.topology.nodes === 1 ? null : recipe.candidate_workers[0]?.host_id ?? null);
  };

  const blocker = confirm ? duoStartBlocker(confirm) : null;
  const startingLabel = starting
    ? starting.worker
      ? hostName
        ? t("startingDuo", { name: starting.name, head: hostName, worker: starting.worker })
        : t("startingDuoNoHead", { name: starting.name, worker: starting.worker })
      : t("starting", { name: starting.name })
    : "";

  return (
    // display:contents — trigger, confirmation and error row are direct
    // children of the surrounding row (flex-wrap). That way "+ model" stays next to the
    // trigger, and the error row breaks as its own row under the whole
    // row instead of only under the trigger.
    <div ref={rootRef} className="contents" data-testid="host-recipe-switcher">
      {confirm == null && !isPending && (
        <button
          ref={triggerRef}
          type="button"
          onClick={() => (blockedBy ? onBlocked?.() : setOpen((v) => !v))}
          aria-haspopup={blockedBy ? undefined : "listbox"}
          aria-expanded={open}
          data-testid="recipe-dropdown-trigger"
          // Primary (runtimes stage v2, spec §2 zone 4 — review #438 second
          // visual check 06.09.2026): own size INDEPENDENT of `compact`
          // — a primary action needs its full height (40px), even when
          // it sits next to compact action buttons. `compact` stays in
          // force only for the quiet register-row trigger (panel/SlotStage)
          // when `primary` is not set.
          data-variant={primary ? "primary" : secondary ? "secondary" : "register"}
          className={`flex items-center justify-center gap-2 rounded-md cursor-pointer max-w-full disabled:opacity-40 disabled:cursor-not-allowed ${
            primary
              ? "h-10 px-3.5 text-sm font-semibold"
              : secondary
                ? "h-11 px-3 text-sm font-medium hover:bg-[var(--color-bg-hover)]"
                : compact
                  ? "h-7 px-2.5 text-[11px]"
                  : "px-3 py-2 text-xs"
          }`}
          style={{
            background: primary ? C.accent : secondary ? "transparent" : C.bgSurface,
            border: `1px solid ${primary ? C.accent : open ? C.borderAccent : secondary ? C.borderActive : C.border}`,
            color: primary ? C.onAccent : C.textPrimary,
          }}
        >
          {/* The running dot belongs to the recipe name in the trigger — with an
              own label (Switch/Start/Other model) there is no
              status statement left that it could accompany. */}
          {runningRecipe && !label && (
            <span aria-hidden className="w-1.5 h-1.5 rounded-full shrink-0" style={{ background: STATUS.online }} />
          )}
          <span className={`truncate max-w-[260px] ${primary || secondary ? "" : "font-mono"}`}>{triggerLabel}</span>
          {primary || secondary ? (
            <ChevronDown size={16} aria-hidden style={{ color: primary ? C.onAccent : C.textSecondary }} />
          ) : (
            <span aria-hidden style={{ color: C.textDim, fontSize: "9px" }}>▾</span>
          )}
        </button>
      )}

      {/* Confirmation replaces the trigger instead of opening a modal — the
          decision stays where it was initiated. */}
      {confirm != null && !isPending && (
        <div
          className="flex items-center gap-2 rounded-md px-3 py-2 text-xs flex-wrap"
          style={{ background: C.bgSurface, border: `1px solid ${C.borderAccent}` }}
          data-testid="recipe-confirm"
        >
          <span className="font-mono truncate max-w-[260px]" style={{ color: C.textPrimary }}>{confirm.display_name}</span>

          {/* Two-box recipe: which box is the second? Sits IN the row,
              right before "Start" — the choice belongs to the decision, not
              in a separate window. */}
          {confirm.topology.nodes !== 1 && blocker == null && (
            <span className="flex items-center gap-1.5" data-testid="recipe-worker-choice">
              <span className="text-[10px] uppercase" style={{ color: C.textMuted, letterSpacing: "0.08em" }}>
                {t("workerLabel")}
              </span>
              {confirm.candidate_workers.length === 1 ? (
                <span className="font-mono text-[11px]" style={{ color: C.textSecondary }} data-testid="recipe-worker-single">
                  {confirm.candidate_workers[0].slug}
                </span>
              ) : (
                <select
                  aria-label={t("workerLabel")}
                  data-testid="recipe-worker-select"
                  value={workerHostId ?? ""}
                  onChange={(e) => setWorkerHostId(e.target.value)}
                  className="rounded-sm px-1.5 py-0.5 font-mono text-[11px] cursor-pointer"
                  style={{ background: C.bgElevated, border: `1px solid ${C.border}`, color: C.textPrimary }}
                >
                  {confirm.candidate_workers.map((w) => (
                    <option key={w.host_id} value={w.host_id}>{w.slug}</option>
                  ))}
                </select>
              )}
            </span>
          )}

          <button
            type="button"
            disabled={blocker != null}
            onClick={() =>
              startMutation.mutate({
                recipe: confirm,
                worker: confirm.topology.nodes === 1 ? null : workerHostId,
                autoTest: benchEnabled && autoTest,
              })
            }
            // The decision button: 44 px, text from the type scale (K11).
            className="inline-flex items-center min-h-11 px-4 rounded-md text-sm font-semibold cursor-pointer disabled:cursor-not-allowed"
            style={{
              background: blocker != null ? C.bgHover : C.accent,
              color: blocker != null ? C.textDim : C.bgDeep,
            }}
            data-testid="recipe-confirm-start"
          >
            {t("confirmStart")}
          </button>
          <button
            type="button"
            onClick={() => setConfirm(null)}
            className="inline-flex items-center min-h-11 px-3 rounded-md text-sm cursor-pointer"
            style={{ color: C.textSecondary }}
          >
            {t("cancel")}
          </button>
          {servingName && blocker == null && (
            <span className="text-[10px]" style={{ color: C.textMuted }}>{t("evictHint", { name: servingName })}</span>
          )}

          {/* Blocked: the reason as a full sentence in the row — whoever sees the button
              greyed out should not have to guess what is missing. */}
          {blocker != null && (
            <span
              className="text-[10px] w-full whitespace-normal"
              style={{ color: STATUS_TEXT.warning }}
              data-testid="recipe-worker-blocked"
              data-blocker={blocker}
            >
              {blocker === "env"
                ? confirm.reason ?? t("workerEnvMissing")
                : confirm.reason ?? t("workerNone")}
            </span>
          )}

          {/* Bench W1 P1b: "Danach automatisch testen" belongs to this
              decision, so it sits in the confirmation, not in a dialog. */}
          {benchEnabled && blocker == null && (
            <span className="flex items-start gap-3 w-full pt-2" data-testid="recipe-autotest">
              <button
                type="button"
                role="switch"
                aria-checked={autoTest}
                aria-labelledby="recipe-autotest-label"
                aria-describedby="recipe-autotest-sentence"
                onClick={() => setAutoTest((v) => !v)}
                className="shrink-0 flex items-center justify-center w-11 h-11 -my-3 -ml-1 cursor-pointer rounded-full"
              >
                <span
                  aria-hidden
                  className="relative block w-9 h-5 rounded-full transition-colors"
                  style={{
                    background: autoTest ? C.accent : C.bgElevated,
                    border: `1px solid ${autoTest ? C.accent : C.border}`,
                  }}
                >
                  <span
                    className="absolute w-3.5 h-3.5 rounded-full transition-[left]"
                    style={{ top: "2px", left: autoTest ? "calc(100% - 16px)" : "2px", background: autoTest ? C.onAccent : C.textMuted }}
                  />
                </span>
              </button>
              <span className="flex flex-col gap-1 min-w-0 whitespace-normal">
                <span id="recipe-autotest-label" className="text-xs font-medium" style={{ color: C.textPrimary }}>
                  {tBench("label")}
                </span>
                <span id="recipe-autotest-sentence" className="text-xs" style={{ color: C.textMuted }}>
                  {autoTest ? tBench("on") : tBench("off")}
                </span>
              </span>
            </span>
          )}

          {/* Pre-flight hints right where the click happens. They block nothing —
              whoever wants the start anyway clicks it; they now just know
              what it may fail on. */}
          {capacityWarnings(confirm).length > 0 && (
            <span
              className="flex flex-col gap-0.5 text-[10px] w-full whitespace-normal"
              style={{ color: STATUS_TEXT.warning }}
              aria-label={t("capacityNotes")}
              data-testid="recipe-confirm-capacity"
            >
              {capacityWarnings(confirm).map((w) => (
                <span key={w}>{w}</span>
              ))}
            </span>
          )}
        </div>
      )}

      {/* Honest intermediate state: the command is out, nothing is running
          yet. Stays until the list reports `running`. */}
      {isPending && (
        <div
          className={`flex items-center gap-2 rounded-md text-xs ${compact ? "h-7 px-2.5" : "px-3 py-2"}`}
          style={{ background: C.bgSurface, border: `1px solid ${C.border}`, color: STATUS_TEXT.warning }}
          data-testid="recipe-starting"
          role="status"
        >
          <span aria-hidden className="w-1.5 h-1.5 rounded-full shrink-0 animate-pulse" style={{ background: STATUS.warning }} />
          <span className="font-mono truncate max-w-[420px]">{startingLabel}</span>
        </div>
      )}

      {autoTestNote && (
        <span
          className="text-xs w-full order-last whitespace-normal"
          style={{ color: C.textMuted }}
          data-testid="recipe-autotest-note"
          role="status"
        >
          {autoTestNote.kind === "failed"
            ? tBench("failed")
            : autoTestNote.notBefore && !Number.isNaN(new Date(autoTestNote.notBefore).getTime())
              ? tBench("scheduledAt", {
                  time: new Intl.DateTimeFormat(locale, { hour: "2-digit", minute: "2-digit" }).format(
                    new Date(autoTestNote.notBefore),
                  ),
                })
              : tBench("scheduled")}
        </span>
      )}

      {recipesQuery.isError && (
        <span className="text-xs w-full order-last" style={{ color: STATUS_TEXT.error }} data-testid="recipe-load-error">
          {t("loadFailed", { message: recipesQuery.error.message })}
        </span>
      )}

      {error && (
        <span
          // order-last: the error row breaks as the LAST row under all
          // neighbours of the surrounding row (e.g. "+ model"), never in between.
          className="flex items-start gap-2 text-xs w-full order-last"
          style={{ color: STATUS_TEXT.error }}
          role="alert"
          data-testid="recipe-start-error"
        >
          <span className="min-w-0">{error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            aria-label={t("dismiss")}
            className="shrink-0 cursor-pointer px-1 leading-none"
            style={{ color: C.textMuted }}
          >
            ×
          </button>
        </span>
      )}

      {open && pos != null && typeof document !== "undefined" &&
        createPortal(
          <div
            ref={menuRef}
            role="listbox"
            aria-label={t("listLabel")}
            data-testid="recipe-dropdown-list"
            className="fixed z-50 rounded-md overflow-y-auto"
            style={{
              top: pos.top,
              bottom: pos.bottom,
              left: pos.left,
              width: pos.width,
              maxHeight: pos.maxHeight,
              background: C.bgElevated,
              border: `1px solid ${C.borderActive}`,
              boxShadow: `0 8px 24px ${alpha(C.shadow, 0.5)}`,
            }}
          >
            {recipesQuery.isLoading && (
              <div className="px-3 py-2.5 text-xs" style={{ color: C.textMuted }}>{t("loading")}</div>
            )}
            {recipesQuery.isSuccess && recipes.length === 0 && (
              <div className="px-3 py-2.5 text-xs" style={{ color: C.textMuted }} data-testid="recipe-empty">
                {t("empty")}
              </div>
            )}
            {recipesQuery.isError && (
              <div className="px-3 py-2.5 text-xs" style={{ color: STATUS_TEXT.error }}>
                {t("loadFailed", { message: recipesQuery.error.message })}
              </div>
            )}
            {groups.solo.length > 0 && (
              <RecipeGroup label={t("groupSolo")} recipes={groups.solo} testId="recipe-group-solo" onSelect={select} t={t} />
            )}
            {groups.duo.length > 0 && (
              <RecipeGroup label={t("groupDuo")} recipes={groups.duo} testId="recipe-group-duo" onSelect={select} t={t} />
            )}
          </div>,
          document.body,
        )}
    </div>
  );
}

function RecipeGroup({
  label,
  recipes,
  testId,
  onSelect,
  t,
}: {
  label: string;
  recipes: HostRecipe[];
  testId: string;
  onSelect: (r: HostRecipe) => void;
  t: ReturnType<typeof useTranslations>;
}) {
  return (
    <div role="group" aria-label={label} data-testid={testId}>
      <div
        className="flex items-baseline gap-2 px-3 pt-2.5 pb-1 text-[9px] font-medium uppercase"
        style={{ color: C.textMuted, letterSpacing: "0.1em" }}
      >
        <span>{label}</span>
        <span className="tabular-nums" style={{ color: C.textDim }}>{recipes.length}</span>
      </div>
      {recipes.map((r) => {
        const disabled = r.running || !r.startable;
        const busy = !r.running && r.busy_hosts.length > 0;
        return (
          <button
            key={r.slug}
            type="button"
            role="option"
            aria-selected={r.running}
            disabled={disabled}
            data-testid={`recipe-option-${r.slug}`}
            data-running={r.running ? "true" : "false"}
            data-startable={r.startable ? "true" : "false"}
            onClick={() => onSelect(r)}
            className="flex flex-col gap-0.5 w-full px-3 py-2 text-left text-xs cursor-pointer disabled:cursor-not-allowed transition-colors enabled:hover:bg-[var(--color-bg-hover)]"
            style={{
              color: r.running ? C.accent : r.startable ? C.textPrimary : C.textDim,
              borderBottom: `1px solid ${C.borderSubtle}`,
            }}
          >
            <div className="flex items-center gap-2 w-full min-w-0">
              {r.running && (
                <span aria-hidden className="w-1.5 h-1.5 rounded-full shrink-0" style={{ background: STATUS.online }} />
              )}
              <span className="font-mono truncate">{r.display_name}</span>
              <span className="ml-auto shrink-0 text-[10px] tabular-nums" style={{ color: C.textMuted }}>
                {r.port != null ? `:${r.port}` : ""}
              </span>
              {r.running && (
                <span className="shrink-0 text-[9px] uppercase" style={{ color: STATUS.online, letterSpacing: "0.08em" }}>
                  {t("running")}
                </span>
              )}
            </div>
            {busy && (
              <span className="text-[10px]" style={{ color: C.textMuted }} data-testid={`recipe-busy-${r.slug}`}>
                {t("busyOn", { hosts: r.busy_hosts.join(", ") })}
              </span>
            )}
            {/* The reason is in the row, not in the tooltip — phone. */}
            {!r.startable && r.reason && (
              <span className="text-[10px] whitespace-normal" style={{ color: C.textMuted }} data-testid={`recipe-reason-${r.slug}`}>
                {r.reason}
              </span>
            )}
            {/* Pre-flight (P4): "probably works, but tight" — hint in
                warning colour so it is not mistaken for a blocker. */}
            {capacityWarnings(r).length > 0 && (
              <span
                className="flex flex-col gap-0.5 text-[10px] whitespace-normal"
                style={{ color: STATUS_TEXT.warning }}
                aria-label={t("capacityNotes")}
                data-testid={`recipe-capacity-${r.slug}`}
              >
                {capacityWarnings(r).map((w) => (
                  <span key={w}>{w}</span>
                ))}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}
