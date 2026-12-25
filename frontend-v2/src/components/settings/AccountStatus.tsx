"use client";

import { useRouter } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { LogOut } from "lucide-react";
import { useAppStore } from "@/lib/store";
import { api, signOut } from "@/lib/api";

export type HealthTone = "ok" | "warn" | "err";

/** The system's health in words, from the core parts (database, Redis). */
export function useSystemHealth(): { tone: HealthTone; words: string } {
  const t = useTranslations("shell");
  const { data: status, isError } = useQuery({
    queryKey: ["system-status"],
    queryFn: api.system.status,
    refetchInterval: 30_000,
  });
  const dbOk = status?.components?.database?.status === "ok";
  const redisOk = status?.components?.redis?.status === "ok";
  if (isError || (status && !dbOk && !redisOk)) return { tone: "err", words: t("systemNoContact") };
  if (!status) return { tone: "warn", words: t("systemChecking") };
  if (dbOk && redisOk) return { tone: "ok", words: t("systemOk") };
  return { tone: "warn", words: !dbOk ? t("systemDbDegraded") : t("systemRedisDegraded") };
}

const TONE: Record<HealthTone, string> = {
  ok: "var(--color-p2-ok)",
  warn: "var(--color-p2-wrn)",
  err: "var(--color-p2-err)",
};

/**
 * Who is signed in, the system's health and log out — on the settings page,
 * since the sidebar foot is one "Settings" row (template 24.12.2026).
 */
export function AccountStatus({ className = "" }: { className?: string }) {
  const tNav = useTranslations("nav");
  const router = useRouter();
  const currentUser = useAppStore((s) => s.currentUser);
  const health = useSystemHealth();
  return (
    <div data-testid="account-status" className={`flex items-center gap-4 text-sm ${className}`}>
      {currentUser && (
        <span className="min-w-0 flex flex-col">
          <span className="truncate" style={{ color: "var(--color-text-primary)" }}>
            {currentUser.name}
          </span>
          {currentUser.email && (
            <span className="truncate text-xs" style={{ color: "var(--color-text-muted)" }}>
              {currentUser.email}
            </span>
          )}
        </span>
      )}
      <span
        data-testid="account-health"
        data-tone={health.tone}
        className="flex items-center gap-2 text-xs"
        style={{ color: "var(--color-text-secondary)" }}
      >
        <span aria-hidden className="size-1.5 rounded-full shrink-0" style={{ background: TONE[health.tone] }} />
        {health.words}
      </span>
      <button
        type="button"
        onClick={() => {
          signOut();
          router.replace("/login");
        }}
        className="flex items-center gap-2 min-h-11 px-3 rounded-lg cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
        style={{ color: "var(--color-text-secondary)" }}
      >
        <LogOut size={16} aria-hidden />
        {tNav("logout")}
      </button>
    </div>
  );
}
