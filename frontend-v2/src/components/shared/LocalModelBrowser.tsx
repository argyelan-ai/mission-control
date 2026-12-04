"use client";

/**
 * LocalModelBrowser — curated models for OWN hardware on /runtimes.
 *
 * Sister section of the ModelCatalogSection: there is what the provider
 * offers, here is what runs on your own box. The same contract applies in
 * both directions — an entry only says "this recipe EXISTS". The
 * running truth stays runtime.model_identifier; `running` is the hint
 * derived by the backend, deliberately conservative.
 *
 * The deploy creates NO second start path here: it calls the same
 * per-box recipe start as the switcher in the device tile
 * (api.hosts.startRecipe, contract 02.09.2026). Entries without a start command
 * therefore stay deliberately disabled instead of offering a path that fails.
 *
 * ssh_process entries (PR 6) have no runtime row yet and, the first time,
 * are not on the box yet either — they go into the
 * SshProcessDeployDialog (install, then create + start via the existing
 * start endpoint).
 *
 * Styling: exclusively semantic classes from globals.css — as in the
 * ModelCatalogSection, no second design system, no colors.ts constants.
 */

import { useMemo, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import {
  RotateCcw,
  Loader2,
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Rocket,
  Search,
  Eye,
  EyeOff,
  ChevronRight,
  ExternalLink,
} from "lucide-react";
import { api } from "@/lib/api";
import type {
  Host,
  LocalRecipe,
  LocalRegistryRefreshResult,
} from "@/lib/types";
import { hostRecipesKey } from "@/components/shared/HostRecipeSwitcher";
import { useNotificationStore } from "@/lib/store";
import { timeAgo } from "@/lib/utils";
import { SectionOrFragment } from "@/components/shared/Section";
import { CappedList } from "@/components/shared/CappedList";
import { ListRow, MetaChip, MetaText, RowAction } from "@/components/shared/ListRow";
import { OverflowMenu } from "@/components/shared/OverflowMenu";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { SshProcessDeployDialog } from "@/components/shared/SshProcessDeployDialog";
import { pausedRuntimeDetail } from "@/lib/recipeStart";

/**
 * Rough fit check against a box of the Spark class (GB10, 128 GB unified
 * memory, of which realistically ~121 GB usable for weights + KV cache).
 *
 * Deliberately a constant and deliberately only a WARNING: the real host inventory
 * (which box has how much memory) only arrives with PR 4 — until then a
 * hard block would be worse than a hint, because it would prevent correct
 * deploys as soon as someone connects a bigger machine.
 */
const SPARK_CLASS_USABLE_GB = 121;

/** From when an entry is no longer "new" — client-side from first_seen_at. */
const NEW_WINDOW_DAYS = 7;

function isNew(recipe: LocalRecipe, now: number): boolean {
  if (!recipe.first_seen_at) return false;
  const seen = new Date(recipe.first_seen_at).getTime();
  if (Number.isNaN(seen)) return false;
  return now - seen < NEW_WINDOW_DAYS * 24 * 60 * 60 * 1000;
}

/**
 * Two kinds are deployable, via two different paths:
 *   with start command → recipe start on a box (an instance is created in the process)
 *   self-installing    → own dialog: install, create runtime, start
 *
 * The second kind deliberately hangs on the CAPABILITY, not the engine: an
 * entry that says both how it installs itself and how it starts
 * can go through the install dialog — whether a host process (ds4) or
 * a docker-compose stack (sparkinfer) is behind it changes nothing about the flow.
 * Entries without these templates continue to go through the BoxWizard and stay
 * disabled here instead of offering a path that fails.
 */
export function isSelfInstalling(recipe: LocalRecipe): boolean {
  return !!recipe.install_template && !!recipe.launch_template;
}

function isDeployable(recipe: LocalRecipe): boolean {
  if (isSelfInstalling(recipe)) return true;
  // Without a start command no box can start the recipe — whatever the engine.
  return !!recipe.launch_template;
}

// ── Karte ────────────────────────────────────────────────────────────────────

function RecipeCard({
  recipe,
  now,
  onDeploy,
  onToggleEnabled,
  toggling,
}: {
  recipe: LocalRecipe;
  now: number;
  onDeploy: (recipe: LocalRecipe) => void;
  onToggleEnabled: (recipe: LocalRecipe) => void;
  toggling: boolean;
}) {
  const t = useTranslations("runtimes.localRegistry");
  const fresh = isNew(recipe, now);
  const deployable = isDeployable(recipe);
  const tooBig =
    recipe.min_vram_gb != null && recipe.min_vram_gb > SPARK_CLASS_USABLE_GB;

  return (
    <ListRow
      testId="local-recipe-card"
      dataAttrs={{ "data-slug": recipe.slug, "data-engine": recipe.engine }}
      tone={recipe.running ? "ok" : "idle"}
      muted={!recipe.enabled}
      name={recipe.display_name}
      summary={[
        recipe.engine,
        recipe.quant,
        recipe.est_weights_gb != null ? t("sizeGb", { n: recipe.est_weights_gb }) : null,
        recipe.context_len != null
          ? t("contextK", { n: Math.round(recipe.context_len / 1024) })
          : null,
      ]
        .filter(Boolean)
        .join(" · ")}
      chips={
        <>
          {/* Page-wide chip order: state → type → size/detail. */}
          {fresh && (
            <MetaChip tone="accent" testId="local-registry-new-badge">
              {t("newBadge")}
            </MetaChip>
          )}
          {recipe.running && (
            <MetaChip
              tone="ok"
              icon={<CheckCircle2 size={10} />}
              title={t("runningTitle")}
              testId="local-registry-running-badge"
            >
              {t("runningBadge")}
            </MetaChip>
          )}
          {tooBig && (
            <MetaChip
              tone="warn"
              icon={<AlertTriangle size={10} />}
              title={t("fitWarningTitle", {
                needed: recipe.min_vram_gb ?? 0,
                limit: SPARK_CLASS_USABLE_GB,
              })}
              testId="local-registry-fit-warning"
            >
              {t("fitWarning")}
            </MetaChip>
          )}
          {recipe.gb10_validated && (
            <MetaChip tone="idle" title={t("gb10Title")} testId="local-registry-gb10-badge">
              {t("gb10Badge")}
            </MetaChip>
          )}
          <MetaChip tone="idle">{recipe.engine}</MetaChip>
          {recipe.quant && <MetaChip tone="idle">{recipe.quant}</MetaChip>}
          {recipe.arch !== "any" && <MetaChip tone="idle">{recipe.arch}</MetaChip>}
        </>
      }
      meta={
        <>
          <MetaText mono title={recipe.model_identifier}>
            {recipe.model_identifier}
          </MetaText>
          {recipe.est_weights_gb != null && (
            <MetaText className="tabular-nums shrink-0">
              {t("sizeGb", { n: recipe.est_weights_gb })}
            </MetaText>
          )}
          {recipe.context_len != null && (
            <MetaText className="tabular-nums shrink-0">
              {t("contextK", { n: Math.round(recipe.context_len / 1024) })}
            </MetaText>
          )}
          {/* Credit for the recipe author (PR #285) belongs to the row's meta
              line, not to a style of its own. */}
          {recipe.author && (
            <MetaText className="shrink-0">
              <span data-testid="local-registry-author">
                {t("byAuthor")}{" "}
                {recipe.author_url ? (
                  <a
                    href={recipe.author_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="underline underline-offset-2 inline-flex items-center gap-0.5"
                  >
                    {recipe.author}
                    <ExternalLink size={9} aria-hidden />
                  </a>
                ) : (
                  recipe.author
                )}
              </span>
            </MetaText>
          )}
        </>
      }
      action={
        <RowAction
          testId="local-registry-deploy"
          icon={<Rocket size={10} />}
          onClick={() => onDeploy(recipe)}
          disabled={!deployable}
          title={deployable ? t("deployTitle", { name: recipe.display_name }) : t("deployUnavailableTitle")}
        >
          {t("deploy")}
        </RowAction>
      }
      overflow={
        <OverflowMenu
          label={t("rowActions", { name: recipe.display_name })}
          testId={`recipe-more-${recipe.slug}`}
          actions={[
            {
              id: "visibility",
              label: recipe.enabled ? t("hide") : t("unhide"),
              icon: recipe.enabled ? Eye : EyeOff,
              loading: toggling,
              onClick: () => onToggleEnabled(recipe),
            },
          ]}
        />
      }
    />
  );
}

// ── Ergebnis des Registry-Abgleichs ──────────────────────────────────────────

function RefreshSummary({ result }: { result: LocalRegistryRefreshResult }) {
  const t = useTranslations("runtimes.localRegistry");
  const [open, setOpen] = useState(false);
  const problem = result.failed > 0 || result.reasons.length > 0;

  return (
    <div
      data-testid="local-registry-refresh-result"
      className={`mb-3 rounded-md border px-2.5 py-2 text-[11px] text-secondary ${
        problem ? "bg-warn-subtle border-warn" : "bg-surface border-subtle"
      }`}
    >
      <div className="flex items-center gap-1.5">
        {problem ? (
          <AlertTriangle size={12} className="shrink-0 text-warn" />
        ) : (
          <CheckCircle2 size={12} className="shrink-0 text-ok" />
        )}
        <span>
          {t("refreshResult", {
            added: result.added,
            updated: result.updated,
            failed: result.failed,
          })}
        </span>
      </div>

      {result.reasons.length > 0 && (
        <>
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            aria-expanded={open}
            className="mt-1 inline-flex items-center gap-1 text-[11px] text-muted cursor-pointer"
          >
            <ChevronRight
              size={11}
              className={`transition-transform ${open ? "rotate-90" : ""}`}
            />
            {t("refreshReasons", { n: result.reasons.length })}
          </button>
          {open && (
            <ul
              data-testid="local-registry-refresh-reasons"
              className="mt-1 flex flex-col gap-0.5 font-mono text-[10px] text-muted"
            >
              {result.reasons.map((r, i) => (
                <li key={i} className="break-words">
                  {r}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}

// ── Sektion ──────────────────────────────────────────────────────────────────

export function LocalModelBrowser({ embedded = false }: { embedded?: boolean } = {}) {
  const t = useTranslations("runtimes.localRegistry");
  const locale = useLocale();
  const queryClient = useQueryClient();
  const addNotification = useNotificationStore((s) => s.addNotification);

  const [showHidden, setShowHidden] = useState(false);
  const [search, setSearch] = useState("");
  const [engineFilter, setEngineFilter] = useState<string>("");
  const [pending, setPending] = useState<LocalRecipe | null>(null);
  const [installing, setInstalling] = useState<LocalRecipe | null>(null);
  const [targetHostId, setTargetHostId] = useState<string>("");
  const [togglingSlug, setTogglingSlug] = useState<string | null>(null);
  const [refreshResult, setRefreshResult] =
    useState<LocalRegistryRefreshResult | null>(null);

  // Only `enabled` goes to the backend: it decides whether hidden entries
  // are loaded at all. Search and engine filter stay client-side —
  // with <50 entries that is instant instead of a request per keystroke.
  const { data, isLoading, error } = useQuery({
    queryKey: ["local-registry", showHidden],
    queryFn: () =>
      api.localRegistry.list(showHidden ? undefined : { enabled: true }),
  });

  // The /runtimes page already holds this query — here it is a cache hit.
  const hostsQuery = useQuery({
    queryKey: ["hosts"],
    queryFn: () => api.hosts.list(),
  });

  const refreshMutation = useMutation({
    mutationFn: () => api.localRegistry.refresh(),
    onSuccess: (res) => {
      setRefreshResult(res);
      queryClient.invalidateQueries({ queryKey: ["local-registry"] });
    },
    onError: (err: Error) =>
      addNotification({
        type: "error",
        message: t("refreshFailedToast", { message: err.message }),
        persistent: false,
      }),
  });

  const enabledMutation = useMutation({
    mutationFn: ({ slug, enabled }: { slug: string; enabled: boolean }) =>
      api.localRegistry.setEnabled(slug, enabled),
    onSettled: () => setTogglingSlug(null),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["local-registry"] });
    },
    onError: (err: Error) =>
      addNotification({
        type: "error",
        message: t("hideFailedToast", { message: err.message }),
        persistent: false,
      }),
  });

  // Exactly the path of the recipe switcher in the device tile — a deploy
  // is a recipe start on a box, not its own lifecycle.
  const deployMutation = useMutation({
    mutationFn: ({ hostId, slug }: { hostId: string; slug: string }) =>
      api.hosts.startRecipe(hostId, slug),
    onSuccess: (_res, vars) => {
      const host = hostsQuery.data?.find((h) => h.id === vars.hostId);
      addNotification({
        type: "success",
        message: t("deployStarted", {
          name: pending?.display_name ?? vars.slug,
          runtime: host?.display_name ?? vars.hostId,
        }),
        persistent: false,
      });
      setPending(null);
      queryClient.invalidateQueries({ queryKey: ["runtimes"] });
      queryClient.invalidateQueries({ queryKey: hostRecipesKey(vars.hostId) });
      queryClient.invalidateQueries({ queryKey: ["local-registry"] });
    },
    onError: (err: Error) => {
      setPending(null);
      const paused = pausedRuntimeDetail(err);
      addNotification({
        type: "error",
        message: paused
          ? t("startPausedElsewhere", { slug: paused.runtime_slug })
          : t("deployFailed", { message: err.message }),
        persistent: false,
      });
    },
  });

  const recipes = useMemo(() => data?.recipes ?? [], [data]);

  const engines = useMemo(
    () => Array.from(new Set(recipes.map((r) => r.engine))).sort(),
    [recipes],
  );

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return recipes.filter((r) => {
      if (engineFilter && r.engine !== engineFilter) return false;
      if (!needle) return true;
      return (
        r.display_name.toLowerCase().includes(needle) ||
        r.slug.toLowerCase().includes(needle) ||
        r.model_identifier.toLowerCase().includes(needle) ||
        r.tags.some((tag) => tag.toLowerCase().includes(needle))
      );
    });
  }, [recipes, search, engineFilter]);

  // One timestamp per render instead of Date.now() per card — otherwise the
  // 7-day boundary could come out differently within one list.
  const now = Date.now();
  const newCount = useMemo(
    () => visible.filter((r) => isNew(r, now)).length,
    [visible, now],
  );
  const lastUpdated = useMemo(
    () =>
      recipes
        .map((r) => r.updated_at)
        .filter((v): v is string => !!v)
        .sort()
        .pop() ?? null,
    [recipes],
  );

  // The target is a box, not a runtime: the start endpoint creates the
  // instance itself if none exists yet.
  const targetHosts: Host[] = useMemo(
    () => (hostsQuery.data ?? []).filter((h) => h.enabled),
    [hostsQuery.data],
  );

  const openDeploy = (recipe: LocalRecipe) => {
    if (isSelfInstalling(recipe) || recipe.engine === "ssh_process") {
      setInstalling(recipe);
      return;
    }
    setPending(recipe);
    setTargetHostId(targetHosts[0]?.id ?? "");
  };

  return (
    <SectionOrFragment
      embedded={embedded}
      // The Models tab strip already names and counts this surface.
      embeddedTitle={false}
      id="local-models"
      title={t("title")}
      hint={t("subtitle", { time: timeAgo(lastUpdated, locale) })}
      count={recipes.length}
      badge={
        newCount > 0 ? (
          <span
            data-testid="local-registry-new-count"
            className="label-sys text-accent border border-accent bg-accent-subtle rounded-sm px-1.5 py-0.5"
          >
            {newCount} {t("newLabel")}
          </span>
        ) : undefined
      }
      actions={
        <button
          type="button"
          onClick={() => refreshMutation.mutate()}
          disabled={refreshMutation.isPending}
          className="shrink-0 flex items-center gap-1.5 text-xs px-3 py-2 sm:py-1.5 min-h-11 sm:min-h-0 rounded-md border border-subtle bg-surface text-muted transition-all cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {refreshMutation.isPending ? (
            <Loader2 size={11} className="animate-spin" />
          ) : (
            <RotateCcw size={11} />
          )}
          {t("refreshNow")}
        </button>
      }
    >

      {/* Filter bar — only if there is anything to filter at all.
          Filters over an empty registry are pure noise. */}
      {recipes.length > 0 && (
      <>
      {/* Filterleiste */}
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="relative min-w-[180px] flex-1">
          <Search
            size={12}
            className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-dim"
          />
          <input
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            aria-label={t("searchLabel")}
            placeholder={t("searchPlaceholder")}
            className="w-full rounded-md border border-subtle bg-surface py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 pl-7 pr-2.5 text-xs text-primary outline-none"
          />
        </div>
        <select
          value={engineFilter}
          onChange={(e) => setEngineFilter(e.target.value)}
          aria-label={t("engineFilterLabel")}
          className="rounded-md border border-subtle bg-surface px-2 py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 text-xs text-muted cursor-pointer"
        >
          <option value="">{t("engineAll")}</option>
          {engines.map((e) => (
            <option key={e} value={e}>
              {e}
            </option>
          ))}
        </select>
        <label className="flex items-center gap-1.5 min-h-11 sm:min-h-0 px-1 text-xs text-muted cursor-pointer">
          <input
            type="checkbox"
            checked={showHidden}
            onChange={(e) => setShowHidden(e.target.checked)}
            className="cursor-pointer w-4 h-4"
          />
          {t("showHidden")}
        </label>
      </div>
      </>
      )}

      {refreshResult && <RefreshSummary result={refreshResult} />}

      {isLoading && (
        <div className="flex items-center gap-2 py-2 text-muted">
          <Loader2 size={13} className="animate-spin" />
          <span className="text-xs">{t("loading")}</span>
        </div>
      )}

      {error && (
        <div className="flex items-center gap-2 text-xs px-4 py-3 rounded-xl border border-err bg-err-subtle text-err">
          <AlertCircle size={13} />
          {t("loadError")}
        </div>
      )}

      {!isLoading && !error && recipes.length === 0 && (
        <div className="text-xs text-center py-10 text-muted">{t("empty")}</div>
      )}

      {!isLoading && !error && recipes.length > 0 && visible.length === 0 && (
        <div className="text-xs text-center py-10 text-muted">
          {t("emptyFiltered")}
        </div>
      )}

      {visible.length > 0 && (
        <CappedList testId="recipe-list" maxRows={6}>
          {visible.map((r) => (
            <RecipeCard
              key={r.slug}
              recipe={r}
              now={now}
              onDeploy={openDeploy}
              onToggleEnabled={(recipe) => {
                setTogglingSlug(recipe.slug);
                enabledMutation.mutate({
                  slug: recipe.slug,
                  enabled: !recipe.enabled,
                });
              }}
              toggling={togglingSlug === r.slug}
            />
          ))}
        </CappedList>
      )}

      <ConfirmDialog
        open={!!pending}
        danger={false}
        kicker={t("deployKicker")}
        title={pending ? pending.display_name : ""}
        confirmLabel={t("deployConfirm")}
        loading={deployMutation.isPending}
        body={
          pending ? (
            <div className="flex flex-col gap-2">
              <div>
                {t("deployBody")}{" "}
                <span className="font-mono text-primary">{pending.slug}</span>
              </div>
              {targetHosts.length > 0 ? (
                <label className="flex flex-col gap-1">
                  <span className="label-sys label-sys--dim">
                    {t("deployTargetLabel")}
                  </span>
                  <select
                    value={targetHostId}
                    onChange={(e) => setTargetHostId(e.target.value)}
                    aria-label={t("deployTargetLabel")}
                    className="rounded-md border border-subtle bg-surface px-2 py-1.5 text-xs text-primary cursor-pointer"
                  >
                    {targetHosts.map((h) => (
                      <option key={h.id} value={h.id}>
                        {h.display_name}
                      </option>
                    ))}
                  </select>
                </label>
              ) : (
                <div className="text-warn">{t("deployNoRuntimes")}</div>
              )}
              <div className="text-muted">{t("deployEvictHint")}</div>
            </div>
          ) : null
        }
        onConfirm={() => {
          if (!pending || !targetHostId) return;
          deployMutation.mutate({ hostId: targetHostId, slug: pending.slug });
        }}
        onCancel={() => setPending(null)}
      />

      {installing && (
        <SshProcessDeployDialog
          recipe={installing}
          onClose={() => setInstalling(null)}
        />
      )}
    </SectionOrFragment>
  );
}
