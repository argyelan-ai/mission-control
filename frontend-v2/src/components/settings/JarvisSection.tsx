"use client";

/**
 * Settings › Jarvis (ADR-115 PR 2) — what Jarvis may READ when the
 * navigation mic calls it. One "Read" switch per area of MC; chat text is a
 * switch of its own inside "Agents & chats" (off by default). The "Act"
 * switches come with the action registry (ADR-115 PR 7).
 *
 * Only areas that have read tools in this version get a switch; the others
 * are named in one line below (K3: no switch that does nothing). Every
 * change saves at once through the one route that writes these switches
 * (`PUT /api/v1/voice/live/jarvis/switches`) — Jarvis itself can never
 * change them. The section exists only while MC has Jarvis on
 * (`useJarvisView`), so with the switch off Settings is unchanged.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { api, type JarvisReadSwitch, type JarvisView } from "@/lib/api";
import { C } from "@/lib/colors";
import { notify } from "@/lib/notify";
import { NightSwitch } from "@/components/night/NightSwitch";
import type { SectionBodyProps } from "./sectionBodies";

export const JARVIS_QUERY_KEY = ["voice-jarvis"] as const;

/** Jarvis's view, or null while MC has Jarvis off (404) or unreachable. */
export function useJarvisView(enabled = true) {
  return useQuery<JarvisView | null>({
    queryKey: JARVIS_QUERY_KEY,
    queryFn: () => api.voiceLive.jarvis().catch(() => null),
    enabled,
    retry: false,
    staleTime: 60_000,
  });
}

const rowClass = "flex items-center gap-3 min-h-12";

function SwitchRow({
  label,
  hint,
  checked,
  onChange,
  indent = false,
  testId,
}: {
  label: string;
  hint?: string;
  checked: boolean;
  onChange: (next: boolean) => void;
  indent?: boolean;
  testId: string;
}) {
  const hintId = hint ? `${testId}-hint` : undefined;
  return (
    <li className={`${rowClass} ${indent ? "pl-4" : ""}`}>
      <span className="flex-1 min-w-0">
        <span className="block text-base" style={{ color: C.textPrimary }}>
          {label}
        </span>
        {hint && (
          <span id={hintId} className="block text-sm" style={{ color: C.textMuted }}>
            {hint}
          </span>
        )}
      </span>
      <NightSwitch checked={checked} onChange={onChange} label={label} describedBy={hintId} testId={testId} />
    </li>
  );
}

export function JarvisSection(_props: SectionBodyProps) {
  const t = useTranslations("settings.jarvis");
  const qc = useQueryClient();
  const { data: view } = useJarvisView();

  const mutation = useMutation({
    mutationFn: (read: Partial<Record<JarvisReadSwitch, boolean>>) => api.voiceLive.jarvisSwitches(read),
    onMutate: async (read) => {
      await qc.cancelQueries({ queryKey: JARVIS_QUERY_KEY });
      const before = qc.getQueryData<JarvisView | null>(JARVIS_QUERY_KEY);
      if (before) {
        qc.setQueryData<JarvisView>(JARVIS_QUERY_KEY, {
          ...before,
          areas: before.areas.map((a) => (a.id in read ? { ...a, read: !!read[a.id] } : a)),
          chat_text: read.chat_text ?? before.chat_text,
        });
      }
      return { before };
    },
    onError: (_e, _read, ctx) => {
      if (ctx?.before) qc.setQueryData(JARVIS_QUERY_KEY, ctx.before);
      notify.error(t("saveFailed"));
    },
    // MC's answer is the truth (chat text and its area move together).
    onSuccess: (res) => qc.setQueryData(JARVIS_QUERY_KEY, res),
  });

  if (!view) return null;
  const available = view.areas.filter((a) => a.available);
  const later = view.areas.filter((a) => !a.available);
  const chatsOn = view.areas.find((a) => a.id === "agents_chats")?.read ?? false;

  return (
    <div data-region="settings-jarvis" data-testid="settings-jarvis">
      {/* Same head as every other Settings section. */}
      <div className="mb-6">
        <h2 className="text-base font-semibold" style={{ color: C.textPrimary }}>
          {view.name}
        </h2>
        <p className="text-sm mt-1" style={{ color: C.textMuted }}>
          {t("intro", { name: view.name })}
        </p>
      </div>
      <section aria-labelledby="settings-jarvis-read">
        <h3 id="settings-jarvis-read" className="text-sm font-medium pb-1" style={{ color: C.textSecondary }}>
          {t("readGroup")}
        </h3>
        <ul>
          {available.map((area) => (
            <JarvisAreaRows
              key={area.id}
              id={area.id}
              label={t(`areas.${area.id}`)}
              read={area.read}
              onChange={(next) => mutation.mutate({ [area.id]: next })}
            >
              {area.id === "agents_chats" && (
                <SwitchRow
                  label={t("chatText")}
                  hint={t("chatTextHint")}
                  checked={chatsOn && view.chat_text}
                  onChange={(next) => mutation.mutate({ chat_text: next })}
                  indent
                  testId="jarvis-read-chat_text"
                />
              )}
            </JarvisAreaRows>
          ))}
        </ul>
        {later.length > 0 && (
          <p className="text-sm pt-2" style={{ color: C.textMuted }} data-testid="jarvis-later-areas">
            {t("laterAreas", { areas: later.map((a) => t(`areas.${a.id}`)).join(", ") })}
          </p>
        )}
        <p className="text-sm pt-2" style={{ color: C.textMuted }}>
          {t("onlyYou", { name: view.name })}
        </p>
      </section>
    </div>
  );
}

function JarvisAreaRows({
  id,
  label,
  read,
  onChange,
  children,
}: {
  id: string;
  label: string;
  read: boolean;
  onChange: (next: boolean) => void;
  children?: React.ReactNode;
}) {
  return (
    <>
      <SwitchRow label={label} checked={read} onChange={onChange} testId={`jarvis-read-${id}`} />
      {children}
    </>
  );
}
