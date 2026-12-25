"use client";

import { useState, useMemo, useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { motion, AnimatePresence } from "framer-motion";
import { format } from "date-fns";
import { de } from "date-fns/locale";
import { AlertTriangle } from "lucide-react";
import { api } from "@/lib/api";
import { useAppStore } from "@/lib/store";
import { useAgentStream, useActivityStream } from "@/lib/sse";
import { notify } from "@/lib/notify";
import { CreateTaskModal } from "@/components/shared/CreateTaskModal";
import PipelineView from "@/components/pipeline/PipelineView";
import AppShell from "@/components/layout/AppShell";
import { SystemHealthSection } from "@/components/homepage/SystemHealthSection";
import { ActivityHistoryPanel } from "@/components/homepage/ActivityHistoryPanel";
import { LastNightCard } from "@/components/night/LastNightCard";
import { DailyMetricsCard } from "@/components/home/DailyMetricsCard";
import { JourneysLine } from "@/components/home/JourneysLine";
import { homeAlertsToBanner } from "@/lib/homeAlerts";
import { hopTo } from "@/lib/chatHistory";
import { C, sectionVariants, getGreetingKey, bentoMediaStyles } from "@/components/homepage/colors";

export default function Page() {
  return (
    <AppShell>
      <style dangerouslySetInnerHTML={{ __html: bentoMediaStyles }} />
      <HomePage />
    </AppShell>
  );
}

function HomePage() {
  const qc = useQueryClient();
  const router = useRouter();
  const t = useTranslations("home");
  const locale = useLocale();
  const dateLocale = locale === "de" ? de : undefined;
  const { activeBoardId, currentUser } = useAppStore();
  const [showActivityPanel, setShowActivityPanel] = useState(false);
  const greeting = t(useMemo(getGreetingKey, []));

  // ── Queries ────────────────────────────────────────────────────────────────
  const { data: systemStatus, isLoading: statusLoading } = useQuery({
    queryKey: ["system-status"],
    queryFn: api.system.status,
    refetchInterval: 30_000,
  });

  const { data: agents } = useQuery({
    queryKey: ["agents", activeBoardId],
    queryFn: () => api.agents.list(activeBoardId ?? undefined),
    enabled: !!activeBoardId,
  });

  // Alerts from verticals (e.g. a feed that went quiet) — computed live by
  // the backend, so they vanish once the cause is fixed.
  const { data: homeAlerts } = useQuery({
    queryKey: ["system-alerts"],
    queryFn: api.system.alerts,
    refetchInterval: 60_000,
  });

  // ── SSE Streams ────────────────────────────────────────────────────────────
  useAgentStream((event, data) => {
    qc.invalidateQueries({ queryKey: ["agents"] });
    if (event?.startsWith("task.")) {
      qc.invalidateQueries({ queryKey: ["pipeline"] });
      qc.invalidateQueries({ queryKey: ["tasks"] });
    }
    if (event === "agent.context_warning") {
      notify.warning(data?.title as string);
    }
  });

  useActivityStream((event) => {
    qc.invalidateQueries({ queryKey: ["activity"] });
    if (event?.startsWith("task.")) {
      qc.invalidateQueries({ queryKey: ["pipeline"] });
      qc.invalidateQueries({ queryKey: ["tasks"] });
    }
  });

  // ── Derived ───────────────────────────────────────────────────────────────
  const displayName = currentUser?.name?.split(" ")[0] || "Operator";

  const alerts: { key: string; label: string; color: string; href?: string; title?: string }[] = [
    ...homeAlertsToBanner(homeAlerts?.alerts, locale, { warning: C.warning, error: C.error }),
    ...(agents ?? [])
      .filter((a) => a.context_max && a.context_tokens !== null && a.context_tokens / a.context_max >= 0.9)
      .map((a) => ({
        key: `context-${a.id}`,
        label: t("contextAlert", { name: a.name, pct: Math.round(((a.context_tokens ?? 0) / a.context_max) * 100) }),
        color: C.error,
        href: `/agents/${a.id}`,
      })),
  ];

  if (!activeBoardId) {
    return (
      <div className="flex items-center justify-center h-full">
        <div className="text-center space-y-2">
          <div className="text-lg font-semibold" style={{ color: C.textPrimary }}>{greeting}, {displayName}</div>
          <div className="text-sm" style={{ color: C.textMuted }}>{t("noBoardSelected")}</div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-6 max-w-6xl mx-auto">
      {/* Header — v3: Clash Display Headline, Mono-Metadaten, Akzent-Messmarke.
          Mobile: kompakte einzeilige Variante (Datum in der Meta-Zeile). */}
      <motion.div custom={0} variants={sectionVariants} initial="hidden" animate="visible">
        <div className="label-sys mb-2 flex items-center justify-between gap-3">
          <span>{t("consoleOverview")}</span>
          <span className="sm:hidden">{format(new Date(), "EEE, d. MMM", { locale: dateLocale })}</span>
        </div>
        <div className="flex items-center justify-between gap-3">
          <h1
            className="display text-title sm:text-[34px] font-semibold leading-[1.05] truncate"
            style={{ color: C.textPrimary }}
          >
            {greeting}, {displayName}
          </h1>
          <div className="flex items-center gap-3 shrink-0">
            <span className="label-sys hidden sm:block">{format(new Date(), "EEE, d. MMM yyyy", { locale: dateLocale })}</span>
            <CreateTaskModal
              activeBoardId={activeBoardId}
              agents={agents}
              onOpenTask={(id) => hopTo(router, `/tasks?task=${encodeURIComponent(id)}`)}
            />
          </div>
        </div>
        {/* Measurement mark: 1px line with accent segment — desktop; mobile only a fine line */}
        <div className="relative mt-3 sm:mt-4 h-px" style={{ backgroundColor: C.border }}>
          <div
            className="absolute left-0 -top-px h-[2px] w-16 hidden sm:block"
            style={{ backgroundColor: C.accent }}
          />
        </div>
      </motion.div>

      {/* Night shift: last night's report + blocked night heads (MC is the
          operator's channel; renders nothing when nothing ran). */}
      <motion.div custom={1} variants={sectionVariants} initial="hidden" animate="visible" className="empty:hidden">
        <LastNightCard />
      </motion.div>

      {/* Warnings: vertical alerts (feed went quiet …) + agent context */}
      {alerts.length > 0 && (
        <motion.div custom={1} variants={sectionVariants} initial="hidden" animate="visible">
          <div className="px-4 py-2.5 rounded-md corner-ticks" style={{ background: C.bgSurface, border: `1px solid ${C.border}` }}>
            <div className="flex items-center gap-4 text-sm flex-wrap">
              <AlertTriangle size={14} style={{ color: C.warning }} className="shrink-0" />
              {alerts.map((alert) => (
                <a key={alert.key} href={alert.href} title={alert.title} className="text-xs font-medium transition-opacity hover:opacity-80" style={{ color: alert.color }}>{alert.label}</a>
              ))}
            </div>
          </div>
        </motion.div>
      )}

      {/* The daily metrics digest (M1–M5) — MC first, Slack / Telegram optional */}
      <motion.div custom={2} variants={sectionVariants} initial="hidden" animate="visible" className="empty:hidden">
        <DailyMetricsCard />
      </motion.div>

      {/* Last night's journey tests — one quiet line, nothing before the first run */}
      <motion.div custom={2} variants={sectionVariants} initial="hidden" animate="visible" className="empty:hidden">
        <JourneysLine />
      </motion.div>

      {/* System Health */}
      <motion.div custom={2} variants={sectionVariants} initial="hidden" animate="visible">
        <SystemHealthSection status={systemStatus} loading={statusLoading} onOpenActivity={() => setShowActivityPanel(true)} />
      </motion.div>

      {/* Pipeline */}
      <motion.div custom={3} variants={sectionVariants} initial="hidden" animate="visible">
        <PipelineView boardId={activeBoardId} agents={agents} />
      </motion.div>

      {/* Activity Panel */}
      <AnimatePresence>
        {showActivityPanel && <ActivityHistoryPanel onClose={() => setShowActivityPanel(false)} />}
      </AnimatePresence>
    </div>
  );
}
