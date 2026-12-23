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

export function useChatViewPreview(): { on: boolean; known: boolean; save: (next: boolean) => void; saving: boolean } {
  const t = useTranslations("chatView");
  const isAdmin = useIsAdmin();
  const userId = useAppStore((s) => s.currentUser?.id ?? null);
  const qc = useQueryClient();
  const { data, isSuccess, isError } = useQuery({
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
    known: !isAdmin || isSuccess || isError,
    save: (next) => mutation.mutate(next),
    saving: mutation.isPending,
  };
}
