"use client";

/**
 * "New chat view (preview)" — one person's switch (Settings › Chat view).
 *
 * Stored per user under `chat.view` through `GET/PUT /api/v1/settings/{key}`,
 * value `{ "preview": true }`. Nothing stored (`value: null`, or a 404 from
 * an older backend) is off. Admins only: for anyone else it is always off.
 *
 * What it changes: only where "New chat" begins a chat (the new view, with a
 * choice back to today's kind in the draft). It never decides where an
 * existing chat opens — a chat in the core opens in the new view with the
 * preview off too (lib/chatDoor.ts), so turning it off strands nothing.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import { useAppStore } from "@/lib/store";
import { useIsAdmin } from "@/hooks/useIsAdmin";

export const CHAT_VIEW_SETTING_KEY = "chat.view";

const queryKey = (userId: string | null) => ["settings", CHAT_VIEW_SETTING_KEY, userId] as const;

/** Only `{preview: true}` is on; anything else stored is off. */
export function previewOf(value: unknown): boolean {
  return !!value && typeof value === "object" && (value as { preview?: unknown }).preview === true;
}

async function fetchPreview(): Promise<boolean> {
  try {
    return previewOf((await api.settings.get(CHAT_VIEW_SETTING_KEY)).value);
  } catch (err) {
    if (err instanceof Error && err.message.startsWith("API 404")) return false;
    throw err;
  }
}

/** How long a send waits for the setting before it decides without it (off). */
const RESOLVE_WAIT_MS = 2_000;

export type ChatViewPreview = {
  on: boolean;
  /** Read (or not an admin). A setting that could not be read is NOT known. */
  known: boolean;
  /** It could not be read: say so and offer `retry` — never show it as "off". */
  failed: boolean;
  retry: () => void;
  /** Read it afresh for a decision now (a send): at most RESOLVE_WAIT_MS.
   *  Fresh, so a switch turned in another tab counts at once. `null`: no
   *  answer in time (or the read failed) — silence, never read as "off". */
  resolve: () => Promise<boolean | null>;
  save: (next: boolean) => void;
  saving: boolean;
};

export function useChatViewPreview(): ChatViewPreview {
  const t = useTranslations("chatView");
  const isAdmin = useIsAdmin();
  const userId = useAppStore((s) => s.currentUser?.id ?? null);
  const qc = useQueryClient();
  const { data, isSuccess, isError, refetch } = useQuery({
    queryKey: queryKey(userId),
    queryFn: fetchPreview,
    enabled: isAdmin && !!userId,
    staleTime: 60_000,
    retry: false,
  });
  const mutation = useMutation({
    mutationFn: (next: boolean) => api.settings.set(CHAT_VIEW_SETTING_KEY, { preview: next }),
    onMutate: async (next: boolean) => {
      const before = qc.getQueryData<boolean>(queryKey(userId));
      qc.setQueryData(queryKey(userId), next);
      return { before };
    },
    onError: (_err, _next, ctx) => {
      qc.setQueryData(queryKey(userId), ctx?.before ?? false);
      notify.error(t("saveFailed"));
    },
  });
  return {
    on: isAdmin && data === true,
    known: !isAdmin || isSuccess,
    failed: isAdmin && isError,
    retry: () => void refetch(),
    resolve: async () => {
      if (!isAdmin || !userId) return false;
      let timer: ReturnType<typeof setTimeout> | undefined;
      const late = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), RESOLVE_WAIT_MS)));
      try {
        return await Promise.race([qc.fetchQuery({ queryKey: queryKey(userId), queryFn: fetchPreview, staleTime: 0, retry: false }), late]);
      } catch {
        return null;
      } finally {
        clearTimeout(timer);
      }
    },
    save: (next) => mutation.mutate(next),
    saving: mutation.isPending,
  };
}
