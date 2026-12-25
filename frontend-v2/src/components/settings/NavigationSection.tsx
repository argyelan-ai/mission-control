"use client";

/**
 * Settings › Navigation (ADR-107 §5) — the user composes the main menu.
 *
 * Every `nav.page` entry stands here with one of three places: in the
 * navigation (the rows of the desktop column and of the phone's overview), under
 * More, or hidden. "Hidden" only takes the menu entry away — the route and
 * Cmd-K keep working. Chat is required (movable, never hidden); Inbox can be
 * moved but not hidden (approvals arrive there); at most MAIN_MAX rows.
 * Pages linked on another page's landing (Memory, Skills on Knowledge) stand
 * in their own group while that page is in the navigation, with the two
 * choices that are true there (D20).
 *
 * Order of the navigation rows: phone ↑/↓ buttons; desktop a grip to drag
 * (framer-motion Reorder) that also answers ArrowUp/ArrowDown. Every change
 * saves at once (useNavLayout: optimistic, rollback + toast on failure).
 * "Reset" writes the empty layout = the default Chat · Models · Knowledge.
 */
import { useState } from "react";
import { useTranslations } from "next-intl";
import { Reorder, useDragControls } from "framer-motion";
import { ChevronDown, ChevronUp, GripVertical, MoreHorizontal } from "lucide-react";
import { C } from "@/lib/colors";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { useLabel } from "@/extensionPoints/useLabel";
import { navPages, type NavPageEntry, type NavPlacement } from "@/extensionPoints/navPages";
import {
  canPlace,
  DEFAULT_LAYOUT,
  MAIN_MAX,
  moveInMain,
  reorderMain,
  setPlacement,
  type ResolvedNavLayout,
} from "@/lib/navLayout";
import { useNavLayout } from "@/hooks/useNavLayout";
import type { SectionBodyProps } from "./sectionBodies";

type Option = { value: NavPlacement; label: string; disabled?: boolean };

// One row shape for the whole section (the Language section's): 48 px, one
// left edge (K9).
const rowClass = "flex items-center gap-3 min-h-12";
const iconButton =
  "flex items-center justify-center w-11 h-11 rounded-md cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)] disabled:opacity-30 disabled:cursor-default disabled:hover:bg-transparent";

/**
 * Where a page stands, changed through the platform's own picker (the wheel
 * on the iPhone). The group heading already says the place (K3: once), so
 * the row shows only the ⋯ the native select lies over (K11).
 */
function PlaceControl({
  value,
  options,
  ariaLabel,
  onChange,
  testId,
}: {
  value: NavPlacement;
  options: Option[];
  ariaLabel: string;
  onChange: (next: NavPlacement) => void;
  testId: string;
}) {
  return (
    <div
      className={`relative shrink-0 ${iconButton} focus-within:outline focus-within:outline-2 focus-within:outline-[var(--color-border-strong)]`}
      style={{ color: C.textSecondary }}
    >
      <MoreHorizontal size={18} aria-hidden />
      <select
        value={value}
        onChange={(e) => onChange(e.target.value as NavPlacement)}
        aria-label={ariaLabel}
        data-testid={testId}
        className="absolute inset-0 w-full h-full opacity-0 cursor-pointer"
      >
        {options.map((o) => (
          <option key={o.value} value={o.value} disabled={o.disabled}>
            {o.label}
          </option>
        ))}
      </select>
    </div>
  );
}

function PageName({ page, name, hint }: { page: NavPageEntry; name: string; hint?: string }) {
  const Icon = page.menu?.icon ?? page.icon;
  return (
    <>
      <Icon size={18} strokeWidth={1.75} aria-hidden className="shrink-0" style={{ color: C.textSecondary }} />
      <span className="flex-1 min-w-0 flex flex-col py-1">
        <span className="text-base" style={{ color: C.textPrimary }}>
          {name}
        </span>
        {hint && (
          <span className="text-sm" style={{ color: C.textMuted }}>
            {hint}
          </span>
        )}
      </span>
    </>
  );
}

function MainRow({
  page,
  name,
  hint,
  index,
  count,
  control,
  onMove,
  onDragEnd,
}: {
  page: NavPageEntry;
  name: string;
  hint?: string;
  index: number;
  count: number;
  control: React.ReactNode;
  onMove: (delta: -1 | 1) => void;
  onDragEnd: () => void;
}) {
  const t = useTranslations("settings.navigation");
  const drag = useDragControls();
  return (
    <Reorder.Item
      as="li"
      value={page.id}
      dragListener={false}
      dragControls={drag}
      onDragEnd={onDragEnd}
      data-testid={`nav-row-${page.id}`}
      className={`${rowClass} relative rounded-lg`}
      // Lifted while dragged, so the row reads above its neighbours.
      whileDrag={{ backgroundColor: C.bgElevated }}
    >
      {/* Desktop: drag by the grip; the grip is a button, so the keyboard
          moves the row with ArrowUp / ArrowDown. */}
      <button
        type="button"
        aria-label={t("dragAria", { page: name })}
        data-testid={`nav-grip-${page.id}`}
        onPointerDown={(e) => drag.start(e)}
        onKeyDown={(e) => {
          if (e.key === "ArrowUp" || e.key === "ArrowDown") {
            e.preventDefault();
            onMove(e.key === "ArrowUp" ? -1 : 1);
          }
        }}
        // Glyph flush left, so the grip's dots stand on the group heading's edge (K9).
        className="hidden md:flex items-center justify-start w-6 h-11 -ml-1 rounded-md cursor-grab active:cursor-grabbing touch-none"
        style={{ color: C.textMuted }}
      >
        <GripVertical size={16} aria-hidden />
      </button>
      <PageName page={page} name={name} hint={hint} />
      {/* Phone: two buttons, 44 px each (K11). */}
      <span className="md:hidden flex shrink-0">
        <button
          type="button"
          className={iconButton}
          aria-label={t("moveUpAria", { page: name })}
          data-testid={`nav-up-${page.id}`}
          disabled={index === 0}
          onClick={() => onMove(-1)}
          style={{ color: C.textSecondary }}
        >
          <ChevronUp size={18} aria-hidden />
        </button>
        <button
          type="button"
          className={iconButton}
          aria-label={t("moveDownAria", { page: name })}
          data-testid={`nav-down-${page.id}`}
          disabled={index === count - 1}
          onClick={() => onMove(1)}
          style={{ color: C.textSecondary }}
        >
          <ChevronDown size={18} aria-hidden />
        </button>
      </span>
      {control}
    </Reorder.Item>
  );
}

function Group({
  id,
  title,
  note,
  children,
}: {
  id: string;
  title: string;
  note?: string;
  children: React.ReactNode;
}) {
  const headingId = `settings-navigation-${id}`;
  return (
    <section className="pt-6 first:pt-0" data-region={`settings-navigation-${id}`} data-testid={`nav-group-${id}`}>
      <h3 id={headingId} className="text-sm font-medium pb-1" style={{ color: C.textSecondary }}>
        {title}
      </h3>
      {children}
      {note && (
        <p className="text-sm pt-1" style={{ color: C.textMuted }} data-testid={`nav-group-${id}-note`}>
          {note}
        </p>
      )}
    </section>
  );
}

export function NavigationSection(_: SectionBodyProps) {
  const t = useTranslations("settings.navigation");
  const label = useLabel();
  const { stored, layout, save } = useNavLayout();
  const [dragOrder, setDragOrder] = useState<string[] | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);
  const [announce, setAnnounce] = useState("");

  const nameOf = (p: NavPageEntry) => label(p.menu?.label ?? p.label);
  const byName = (a: NavPageEntry, b: NavPageEntry) => nameOf(a).localeCompare(nameOf(b));
  const mainIds = new Set(layout.main.map((p) => p.id));
  const onLanding = (p: NavPageEntry) => !!p.landing && mainIds.has(p.landing);
  // One group per landing parent in the navigation (today: Knowledge).
  const landingGroups = layout.main
    .map((parent) => ({
      parent,
      pages: [...layout.more, ...layout.off].filter((p) => p.landing === parent.id).sort(byName),
    }))
    .filter((g) => g.pages.length > 0);
  const more = layout.more.filter((p) => !onLanding(p)).sort(byName);
  const off = layout.off.filter((p) => !onLanding(p)).sort(byName);
  const full = layout.main.length >= MAIN_MAX;

  const place = (id: string, to: NavPlacement) => save(setPlacement(stored, id, to));
  const move = (page: NavPageEntry, delta: -1 | 1) => {
    const next = moveInMain(stored, page.id, delta);
    save(next);
    const at = next.main.indexOf(page.id);
    setAnnounce(t("movedTo", { page: nameOf(page), position: at + 1, count: next.main.length }));
  };

  const hintOf = (p: NavPageEntry): string | undefined => {
    if (p.required) return t("hintRequired");
    if (p.hideable === false) return t("hintInbox");
    return undefined;
  };

  const optionsFor = (p: NavPageEntry, l: ResolvedNavLayout): Option[] => {
    const navOption = { value: "main" as const, label: t("placeMain"), disabled: !canPlace(l, p, "main") };
    if (onLanding(p)) {
      const parent = navPages.get(p.landing!);
      return [navOption, { value: "more", label: t("placeLanding", { page: parent ? nameOf(parent) : "" }) }];
    }
    const opts: Option[] = [navOption, { value: "more", label: t("placeMore") }];
    if (canPlace(l, p, "off")) opts.push({ value: "off", label: t("placeOff") });
    return opts;
  };

  const control = (p: NavPageEntry, value: NavPlacement) =>
    p.required ? (
      // Chat never leaves the navigation: no picker (its hint says so); the
      // empty slot keeps the rows' right edge in line.
      <span className="shrink-0 w-11" aria-hidden />
    ) : (
      <PlaceControl
        value={value}
        options={optionsFor(p, layout)}
        ariaLabel={t("placeAria", { page: nameOf(p) })}
        testId={`nav-place-${p.id}`}
        onChange={(to) => place(p.id, to)}
      />
    );

  const plainRow = (p: NavPageEntry, value: NavPlacement) => (
    <li key={p.id} className={rowClass} data-testid={`nav-row-${p.id}`}>
      {/* Desktop: the grip's room, so every icon stands on one edge (K9). */}
      <span className="hidden md:block w-6 -ml-1 shrink-0" aria-hidden />
      <PageName page={p} name={nameOf(p)} hint={hintOf(p)} />
      {control(p, value)}
    </li>
  );

  const order = dragOrder ?? layout.main.map((p) => p.id);
  const mainById = new Map(layout.main.map((p) => [p.id, p]));

  return (
    // A list, not a form: kept narrow on the desktop so ⋯ stands near the
    // names and the lead stays under ~72 characters (K5).
    <div data-region="settings-navigation" data-testid="settings-navigation" className="max-w-xl">
      <div className="mb-6">
        <h2 className="text-base font-semibold" style={{ color: C.textPrimary }}>
          {t("title")}
        </h2>
        <p className="text-sm mt-1" style={{ color: C.textMuted }}>
          {t("lead")}
        </p>
      </div>

      <Group id="main" title={t("groupMain")} note={full ? t("full", { max: MAIN_MAX }) : undefined}>
        <Reorder.Group
          as="ul"
          axis="y"
          values={order}
          onReorder={setDragOrder}
          aria-labelledby="settings-navigation-main"
        >
          {order.map((id, i) => {
            const p = mainById.get(id);
            if (!p) return null;
            return (
              <MainRow
                key={id}
                page={p}
                name={nameOf(p)}
                hint={hintOf(p)}
                index={i}
                count={order.length}
                control={control(p, "main")}
                onMove={(delta) => move(p, delta)}
                onDragEnd={() => {
                  if (dragOrder) save(reorderMain(stored, dragOrder));
                  setDragOrder(null);
                }}
              />
            );
          })}
        </Reorder.Group>
      </Group>

      {landingGroups.map(({ parent, pages }) => (
        <Group key={parent.id} id={`landing-${parent.id}`} title={t("groupLanding", { page: nameOf(parent) })}>
          <ul aria-labelledby={`settings-navigation-landing-${parent.id}`}>{pages.map((p) => plainRow(p, "more"))}</ul>
        </Group>
      ))}
      {more.length > 0 && (
        <Group id="more" title={t("groupMore")}>
          <ul aria-labelledby="settings-navigation-more">{more.map((p) => plainRow(p, "more"))}</ul>
        </Group>
      )}
      {off.length > 0 && (
        <Group id="off" title={t("groupOff")}>
          <ul aria-labelledby="settings-navigation-off">{off.map((p) => plainRow(p, "off"))}</ul>
        </Group>
      )}

      <div className="pt-6 pb-6">
        <button
          type="button"
          data-testid="nav-reset"
          onClick={() => setConfirmReset(true)}
          className="min-h-11 px-3 -ml-3 rounded-md text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
          style={{ color: C.textSecondary }}
        >
          {t("reset")}
        </button>
      </div>

      <p role="status" aria-live="polite" className="sr-only">
        {announce}
      </p>

      <ConfirmDialog
        open={confirmReset}
        kicker={t("title")}
        title={t("resetTitle")}
        body={t("resetBody")}
        confirmLabel={t("reset")}
        cancelLabel={t("cancel")}
        danger={false}
        onCancel={() => setConfirmReset(false)}
        onConfirm={() => {
          save(DEFAULT_LAYOUT);
          setConfirmReset(false);
        }}
      />
    </div>
  );
}
