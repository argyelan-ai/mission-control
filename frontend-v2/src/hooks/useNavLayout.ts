"use client";

/**
 * The user's navigation layout (ADR-107 §5–6, Settings › Navigation).
 *
 * Stored per user in `user_settings` under the key `nav.layout` through the
 * existing `GET/PUT /api/v1/settings/{key}` routes — value
 * `{ v: 1, main: [ids], more: [ids], off: [ids] }`. Nothing stored
 * (`value: null`; a 404 from an older backend) means the default
 * (Chat · Models · Knowledge). Whatever is stored is
 * repaired by `resolveLayout` on read, never trusted.
 *
 * A copy per user id sits in `localStorage` (`mc.nav.layout.<user id>`) and
 * is the query's initial data, so the menu does not flash the default before
 * the server answers, and a second account on the same browser never sees
 * the first one's menu. The server value wins when it arrives.
 *
 * `save(next)` is optimistic: cache + query first, then `PUT`; on failure
 * both go back to the previous value and an error toast says so. Two
 * devices: the last write wins (ADR-107 §6).
 */
import { useCallback, useEffect, useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { api } from "@/lib/api";
import { useAppStore } from "@/lib/store";
import { notify } from "@/lib/notify";
import { resolveLayout, type ResolvedNavLayout, type StoredNavLayout } from "@/lib/navLayout";

export const NAV_LAYOUT_SETTING_KEY = "nav.layout";

/** The browser copy of one user's layout. */
export const navLayoutCacheKey = (userId: string) => `mc.nav.layout.${userId}`;

const queryKey = (userId: string | null) => ["settings", NAV_LAYOUT_SETTING_KEY, userId] as const;

function readCache(userId: string | null): unknown {
  if (!userId) return undefined;
  try {
    const raw = localStorage.getItem(navLayoutCacheKey(userId));
    return raw ? JSON.parse(raw) : undefined;
  } catch {
    return undefined;
  }
}

function writeCache(userId: string | null, value: unknown) {
  if (!userId) return;
  try {
    if (value === null || value === undefined) localStorage.removeItem(navLayoutCacheKey(userId));
    else localStorage.setItem(navLayoutCacheKey(userId), JSON.stringify(value));
  } catch {
    /* private mode / quota: the server still holds the layout */
  }
}

/** `null` = nothing stored (`value: null`, or 404 from an older backend).
 *  Other errors throw, so the cached copy stays. */
async function fetchLayout(): Promise<unknown> {
  try {
    const res = await api.settings.get(NAV_LAYOUT_SETTING_KEY);
    return res?.value ?? null;
  } catch (err) {
    // lib/api.ts request() throws "API <status>: …" for HTTP errors.
    if (err instanceof Error && /^API 404\b/.test(err.message)) return null;
    throw err;
  }
}

export interface NavLayoutState {
  /** The stored value as read (repaired only in `layout`); `null`/`undefined` = default. */
  stored: unknown;
  layout: ResolvedNavLayout;
  save: (next: StoredNavLayout) => void;
}

export function useNavLayout(): NavLayoutState {
  const userId = useAppStore((s) => s.currentUser?.id ?? null);
  const qc = useQueryClient();
  const t = useTranslations("settings.navigation");

  const query = useQuery({
    queryKey: queryKey(userId),
    queryFn: fetchLayout,
    enabled: !!userId,
    initialData: () => readCache(userId),
    // The browser copy is only a placeholder: always ask the server once.
    initialDataUpdatedAt: 0,
    // Column, overview and More share this query; one read a minute is plenty.
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const stored = query.data;

  const mutation = useMutation({
    mutationFn: (next: StoredNavLayout) => api.settings.set(NAV_LAYOUT_SETTING_KEY, next),
    onMutate: async (next: StoredNavLayout) => {
      await qc.cancelQueries({ queryKey: queryKey(userId) });
      const previous = qc.getQueryData(queryKey(userId));
      qc.setQueryData(queryKey(userId), next);
      writeCache(userId, next);
      return { previous };
    },
    onError: (_err, _next, ctx) => {
      qc.setQueryData(queryKey(userId), ctx?.previous);
      writeCache(userId, ctx?.previous);
      notify.error(t("saveFailed"));
    },
  });

  // The server's answer refreshes the browser copy (not the placeholder itself).
  const fetchedAt = query.isFetchedAfterMount ? query.dataUpdatedAt : 0;
  useEffect(() => {
    if (fetchedAt) writeCache(userId, qc.getQueryData(queryKey(userId)));
  }, [fetchedAt, userId, qc]);

  const layout = useMemo(() => resolveLayout(stored), [stored]);
  const { mutate } = mutation;
  const save = useCallback((next: StoredNavLayout) => mutate(next), [mutate]);
  return { stored, layout, save };
}
