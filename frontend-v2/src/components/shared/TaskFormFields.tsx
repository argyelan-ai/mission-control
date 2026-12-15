"use client";

/**
 * TaskFormFields — controlled form body for creating/templating tasks.
 *
 * Extracted from CreateTaskModal so the same UX can be embedded inside
 * the Schedule v2 JobModal ("Task Template" section). The component
 * renders ONLY the form body (no modal shell, no submit button).
 *
 * State flows top-down: parent owns the `TaskFormPayload`, this
 * component fires `onChange(next)` for every edit. The Schnell/
 * Strukturiert mode + Operator-Intake collapsed/expanded state are
 * still kept inside this component (they're persistent UI prefs, not
 * part of the task payload) — unless the parent passes a `mode` prop.
 */

import { useState, useMemo, useEffect, useCallback, useId } from "react";
import { motion, AnimatePresence } from "framer-motion";
import {
  Globe, KeyRound, MessageSquare, Calendar,
  Bug, Sparkles, Search as SearchIcon, Zap, Settings2,
  FolderKanban, Users, ChevronDown, ChevronRight, ClipboardList,
  CircleAlert, Wand2, Paperclip, X, MousePointerClick, UserCheck, BellRing, FastForward } from "lucide-react";
import { useQueryClient, useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useAgentRoleLabel } from "@/lib/agentRole";
import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { formatBytes, REFERENCE_FILE_ACCEPT } from "@/lib/utils";
import type { Agent, Project, Repo } from "@/lib/types";
import { ProjectCombobox } from "./ProjectCombobox";
import { PlannerSlider } from "./PlannerSlider";
import { GitInfoBox } from "./GitInfoBox";
import { UrlListInput } from "./UrlListInput";
import { C as MC, alpha } from "@/components/homepage/colors";

// ── Design tokens — sourced from the shared MC palette (single source, no purple)
const C = {
  deep: MC.bgDeep,
  base: MC.bgBase,
  elevated: MC.bgElevated,
  border: MC.border,
  borderSubtle: MC.borderSubtle,
  accent: MC.accent,
  online: MC.online,
  warning: MC.warning,
  error: MC.error,
  info: MC.info,
  textPrimary: MC.textPrimary,
  textSecondary: MC.textSecondary,
  textMuted: MC.textMuted,
};

// ── Static option lists ──────────────────────────────────────────────
// Words are resolved at render time from the `taskForm` catalog (docs/i18n.md
// "Shared constants"): a constant only holds the value, never a translated label.
// Glyph per language (taskForm.priorityGlyph): L/M/H in English, N/M/H in German.
const PRIORITY_OPTIONS = [
  { value: "low", color: C.textMuted },
  { value: "medium", color: C.accent },
  { value: "high", color: C.warning },
  { value: "critical", color: C.error },
];

const TASK_TYPE_OPTIONS = [
  { value: "story", labelKey: "taskType.story" },
  { value: "bug", labelKey: "taskType.bug" },
  { value: "revision", labelKey: "taskType.revision" },
  { value: "chore", labelKey: "taskType.chore" },
];

const APPROVAL_OPTIONS = [
  { value: "", labelKey: "approvalOption.auto" },
  { value: "never", labelKey: "approvalOption.never" },
  { value: "on_plan", labelKey: "approvalOption.on_plan" },
  { value: "on_execution", labelKey: "approvalOption.on_execution" },
  { value: "on_publish", labelKey: "approvalOption.on_publish" },
  { value: "on_sensitive_action", labelKey: "approvalOption.on_sensitive_action" },
  { value: "always", labelKey: "approvalOption.always" },
];

const REQUEST_KIND_OPTIONS = [
  { value: "", labelKey: "requestKindOption.auto" },
  { value: "code_change", labelKey: "requestKindOption.code_change" },
  { value: "content_create", labelKey: "requestKindOption.content_create" },
  { value: "research", labelKey: "requestKindOption.research" },
  { value: "browser_task", labelKey: "requestKindOption.browser_task" },
  { value: "credential_task", labelKey: "requestKindOption.credential_task" },
  { value: "mixed", labelKey: "requestKindOption.mixed" },
];

const AUTONOMY_OPTIONS = [
  { value: "", labelKey: "autonomyOption.unset" },
  { value: "advise_only", labelKey: "autonomyOption.advise_only" },
  { value: "draft_only", labelKey: "autonomyOption.draft_only" },
  { value: "execute_low_risk", labelKey: "autonomyOption.execute_low_risk" },
  { value: "execute_with_approval_on_risk", labelKey: "autonomyOption.execute_with_approval_on_risk" },
  { value: "manual_dispatch_required", labelKey: "autonomyOption.manual_dispatch_required" },
];

const REPORT_FORMATS = ["summary", "screenshot", "before_after"] as const;

// ── Templates (Quick-Start Chips) ────────────────────────────────────
type TemplatePrefill = {
  taskType: string;
  plannerMode?: "auto" | "with_planner" | "direct";
  requestKind?: string;
  autonomyLevel?: string;
};

// label / placeholders: taskForm.templates.<key>.label|description|acceptance
const TEMPLATES: Record<string, {
  icon: typeof Bug;
  color: string;
  prefill: TemplatePrefill;
}> = {
  bug: {
    icon: Bug,
    color: C.error,
    prefill: {
      taskType: "bug",
      plannerMode: "direct",
      requestKind: "code_change",
    },
  },
  feature: {
    icon: Sparkles,
    color: C.accent,
    prefill: {
      taskType: "story",
      plannerMode: "auto",
      requestKind: "code_change",
    },
  },
  research: {
    icon: SearchIcon,
    color: C.info,
    prefill: {
      taskType: "chore",
      plannerMode: "direct",
      requestKind: "research",
      autonomyLevel: "draft_only",
    },
  },
};

const INTAKE_LOCALSTORAGE_KEY = "mc.intake.expanded";
const MODE_LOCALSTORAGE_KEY = "mc.task.mode";

export type TaskMode = "schnell" | "strukturiert";

// ── Reference files (ADR-053) ────────────────────────────────────────
// Staged locally (NOT part of TaskFormPayload — they can't be JSON'd into
// the task-create body) and reported upward so the parent can upload them
// once the task itself exists.
export interface StagedReferenceFile {
  id: string;
  file: File;
}

// ── Payload type — exported so parents can type their state ──────────

export interface TaskFormPayload {
  // Base
  title: string;
  description: string;
  priority: string;
  selectedAgentId: string | null;

  // Project context
  projectId: string | null;
  phaseId: string | null;
  deliverableId: string | null;
  branchName: string;
  // Deprecated (ADR-052) — kept for backend/API compat, no longer set via UI.
  // Repo selection now flows entirely through `repoId` (Repo Registry).
  useSeparateRepo: boolean;
  // Registry repo for ad-hoc tasks (ADR-052). For project tasks this stays
  // null - the repo then comes from the project.
  repoId: string | null;

  // Structured details
  taskType: string;
  plannerMode: "auto" | "with_planner" | "direct";
  acceptanceCriteria: string;
  scopeOut: string;
  dueAt: string;
  riskNotes: string;
  referenceUrls: string[];
  approvalPolicy: string;
  needsBrowser: boolean;
  e2eTestRequired: boolean;
  humanReviewRequired: boolean;
  // Skips the review gate entirely — task goes inbox→in_progress→done.
  // Mutually exclusive with humanReviewRequired (both off is valid).
  skipReview: boolean;
  blockerToOperator: boolean;
  requiresAuth: boolean;
  credentialMode: "vault" | "inline";
  credentialId: string | null;
  inlineCredentials: string;
  reportBack: boolean;
  reportChannel: string;
  reportFormats: string[];

  // Operator-Intake
  requestKind: string;
  autonomyLevel: string;
  desiredOutput: string;
  referenceNotes: string;
  publishAllowed: boolean | null;

  // Template tracking (UI only — not sent to backend, but preserved
  // so the chip stays highlighted and placeholder text persists)
  activeTemplate: keyof typeof TEMPLATES | null;
}

export const EMPTY_TASK_FORM_PAYLOAD: TaskFormPayload = {
  title: "",
  description: "",
  priority: "medium",
  selectedAgentId: null,
  projectId: null,
  phaseId: null,
  deliverableId: null,
  branchName: "",
  // Ad-hoc default is "no repo of its own" (operator, 07-04) - a separate repo
  // is opt-in, not the default for quick tasks without a project link.
  useSeparateRepo: false,
  repoId: null,
  taskType: "story",
  plannerMode: "auto",
  acceptanceCriteria: "",
  scopeOut: "",
  dueAt: "",
  riskNotes: "",
  referenceUrls: [],
  approvalPolicy: "",
  needsBrowser: false,
  e2eTestRequired: false,
  // Default lives here as `false` — CreateTaskModal opts new, manually
  // created tasks into `true` (Mark, 05.07.); this shared base stays
  // non-breaking for other consumers (e.g. JobModal-scheduled tasks).
  humanReviewRequired: false,
  // Skip the review gate (straight to done). Off by default; typical for
  // scheduled/report tasks. Mutually exclusive with humanReviewRequired.
  skipReview: false,
  // Opt-in per task: when true, this task's blockers skip Boss triage and
  // come straight to the operator (Mark). Default off — normal lead triage.
  blockerToOperator: false,
  requiresAuth: false,
  credentialMode: "vault",
  credentialId: null,
  inlineCredentials: "",
  reportBack: false,
  reportChannel: "discord",
  reportFormats: [],
  requestKind: "",
  autonomyLevel: "",
  desiredOutput: "",
  referenceNotes: "",
  publishAllowed: null,
  activeTemplate: null,
};

// ── Helpers ──────────────────────────────────────────────────────────

function containerWorkspacePath(hostPath: string | null, runtime: string | null): string {
  if (!hostPath) return "/workspace";
  if (runtime !== "cli-bridge") return hostPath;
  const mcMatch = hostPath.match(/^(?:\/[^/]+)+?\/\.mc\/workspaces\/[^/]+(\/.*)?$/);
  if (mcMatch) {
    const suffix = mcMatch[1] ?? "";
    return safeJoinWorkspace(suffix);
  }
  const legacy = hostPath.match(/^(?:\/[^/]+)+?\/\.openclaw\/workspace-[^/]+(\/.*)?$/);
  if (legacy) {
    const suffix = legacy[1] ?? "";
    return safeJoinWorkspace(suffix);
  }
  return hostPath;
}

function safeJoinWorkspace(suffix: string): string {
  if (!suffix) return "/workspace";
  const parts: string[] = [];
  for (const part of suffix.split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") {
      if (parts.length === 0) return "/workspace";
      parts.pop();
    } else {
      parts.push(part);
    }
  }
  return parts.length > 0 ? `/workspace/${parts.join("/")}` : "/workspace";
}

function slugify(input: string): string {
  return input
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 40);
}

// ── Sub-component: AgentCard ─────────────────────────────────────────

function AgentCard({
  agent, selected, onSelect,
}: { agent: Agent; selected: boolean; onSelect: () => void }) {
  const statusColor =
    agent.run_state === "running" || agent.run_state === "recovering" ? C.warning :
    agent.run_state === "aborted" || agent.run_state === "blocked" ? C.error :
    agent.status === "online" || agent.status === "idle" ? C.online :
    C.textMuted;

  const t = useTranslations("taskForm");
  const roleLabel = useAgentRoleLabel();
  const role = agent.role ? roleLabel(agent.role) : t("agent");
  const stateLabel = agent.run_state === "idle" || agent.run_state === "running" || agent.run_state === "blocked"
    ? t(`agentState.${agent.run_state}`)
    : agent.run_state;

  return (
    <button
      type="button"
      onClick={onSelect}
      className="flex flex-col gap-1 p-2.5 rounded-lg text-left cursor-pointer transition-all relative"
      style={{
        // System A: "selected" is carried by surface + border. No glow any more - a
        // white halo would be the loudest element of the page on black.
        background: selected ? alpha(C.accent, 0.06) : C.deep,
        border: `1px solid ${selected ? alpha(C.accent, 0.4) : C.border}`,
        boxShadow: selected ? `0 0 0 1px ${alpha(C.accent, 0.2)}` : "none",
      }}
    >
      <div className="flex items-center gap-1.5">
        <span
          className="w-1.5 h-1.5 rounded-full shrink-0"
          style={{ background: statusColor, boxShadow: `0 0 6px ${alpha(statusColor, 0.67)}` }}
        />
        <span
          className="text-[12px] font-semibold truncate"
          // Text colour stays constant - the state shows in surface/border.
          style={{ color: C.textPrimary }}
        >
          {agent.name}
        </span>
      </div>
      <div className="flex items-baseline justify-between gap-1 min-w-0">
        <span
          className="text-[10px] truncate"
          style={{ color: C.textSecondary }}
        >
          {role}
        </span>
        <span
          className="text-[9px] shrink-0"
          style={{ color: C.textMuted }}
        >
          {stateLabel}
        </span>
      </div>
    </button>
  );
}

// ── Main component ───────────────────────────────────────────────────

export interface TaskFormFieldsProps {
  value: TaskFormPayload;
  onChange: (value: TaskFormPayload) => void;
  activeBoardId: string | null;
  agents: Agent[] | undefined;
  /** Optional override — when provided, parent controls the mode toggle */
  mode?: TaskMode;
  onModeChange?: (mode: TaskMode) => void;
  /** Whether this form is rendered inside an open container (for query enable) */
  open?: boolean;
  /** Disable all inputs (parent submitting) */
  disabled?: boolean;
  /** Wrapping ref/className passthrough */
  className?: string;
  /** Layout variant: "stacked" (default, JobModal) or "two-pane" (CreateTaskModal redesign) */
  layout?: "stacked" | "two-pane";
  /** Refs so parents can implement focus + auto-resize like CreateTaskModal does */
  titleRef?: React.RefObject<HTMLInputElement | null>;
  descriptionRef?: React.RefObject<HTMLTextAreaElement | null>;
  /** Cmd+Enter handler from parent (submit) */
  onSubmitShortcut?: () => void;
  /** Esc handler from parent (close) */
  onEscape?: () => void;
  /** Show the "Reference files" section (ADR-053). Default off — the
   *  Schedule JobModal's Task-Vorlage doesn't support attachments yet. */
  enableReferenceFiles?: boolean;
  /** Fired whenever the staged reference files or their shared note change.
   *  The parent mirrors this into its own state and uploads the files once
   *  the task has been created (they need a task_id, which doesn't exist yet). */
  onStagedReferenceFilesChange?: (files: StagedReferenceFile[], note: string) => void;
}

export function TaskFormFields({
  value,
  onChange,
  activeBoardId,
  agents,
  mode: modeProp,
  onModeChange,
  open = true,
  disabled = false,
  className,
  layout = "stacked",
  titleRef,
  descriptionRef,
  onSubmitShortcut,
  onEscape,
  enableReferenceFiles = false,
  onStagedReferenceFilesChange,
}: TaskFormFieldsProps) {
  const qc = useQueryClient();
  const fieldId = useId();
  const t = useTranslations("taskForm");
  const roleLabel = useAgentRoleLabel();

  // ── Reference files (ADR-053) — local-only, reported upward via callback ──
  const [stagedReferenceFiles, setStagedReferenceFiles] = useState<StagedReferenceFile[]>([]);
  const [referenceNote, setReferenceNote] = useState("");

  // Note: these read `stagedReferenceFiles`/`referenceNote` from the closure
  // (not a setState functional updater) and call the parent callback as a
  // plain synchronous side effect of the event handler — calling a *different*
  // component's setState from inside a setState updater is timing-fragile
  // (the updater can run outside the normal commit, deferring the parent
  // update unpredictably).
  const handleReferenceFilesPicked = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(e.target.files ?? []);
    e.target.value = "";
    if (picked.length === 0) return;
    const next = [
      ...stagedReferenceFiles,
      ...picked.map((file) => ({
        id: `${file.name}-${file.size}-${Date.now()}-${Math.random().toString(36).slice(2)}`,
        file,
      })),
    ];
    setStagedReferenceFiles(next);
    onStagedReferenceFilesChange?.(next, referenceNote);
  }, [stagedReferenceFiles, onStagedReferenceFilesChange, referenceNote]);

  const removeStagedReferenceFile = useCallback((id: string) => {
    const next = stagedReferenceFiles.filter((f) => f.id !== id);
    setStagedReferenceFiles(next);
    onStagedReferenceFilesChange?.(next, referenceNote);
  }, [stagedReferenceFiles, onStagedReferenceFilesChange, referenceNote]);

  const updateReferenceNote = useCallback((note: string) => {
    setReferenceNote(note);
    onStagedReferenceFilesChange?.(stagedReferenceFiles, note);
  }, [stagedReferenceFiles, onStagedReferenceFilesChange]);

  // Local mode toggle when parent doesn't control it
  const [localMode, setLocalMode] = useState<TaskMode>("schnell");
  useEffect(() => {
    if (modeProp !== undefined) return; // parent-controlled
    try {
      const saved = localStorage.getItem(MODE_LOCALSTORAGE_KEY);
      if (saved === "strukturiert") setLocalMode("strukturiert");
    } catch { /* ignore */ }
  }, [modeProp]);

  const mode = modeProp ?? localMode;
  const toggleMode = useCallback((next: TaskMode) => {
    if (onModeChange) {
      onModeChange(next);
    } else {
      setLocalMode(next);
      try { localStorage.setItem(MODE_LOCALSTORAGE_KEY, next); } catch { /* ignore */ }
    }
  }, [onModeChange]);

  // Operator-Intake collapsed state (UI-only, persistent)
  const [intakeExpanded, setIntakeExpanded] = useState(false);
  useEffect(() => {
    try {
      const saved = localStorage.getItem(INTAKE_LOCALSTORAGE_KEY);
      if (saved === "true") setIntakeExpanded(true);
    } catch { /* ignore */ }
  }, []);
  const toggleIntake = useCallback(() => {
    setIntakeExpanded((v) => {
      const next = !v;
      try { localStorage.setItem(INTAKE_LOCALSTORAGE_KEY, String(next)); } catch { /* ignore */ }
      return next;
    });
  }, []);

  const [initLoading, setInitLoading] = useState(false);
  const [advancedExpanded, setAdvancedExpanded] = useState(false);

  // Helper to patch the payload
  const patch = useCallback((p: Partial<TaskFormPayload>) => {
    onChange({ ...value, ...p });
  }, [value, onChange]);

  // ── Data queries ──
  const { data: projects } = useQuery({
    queryKey: ["projects", activeBoardId],
    queryFn: () => api.projects.list(activeBoardId!),
    enabled: !!activeBoardId && open,
  });
  const { data: phases } = useQuery({
    queryKey: ["phases", value.projectId],
    queryFn: () => api.projects.phases(value.projectId!),
    enabled: !!value.projectId,
  });
  const { data: gitInfo, isLoading: gitInfoLoading, refetch: refetchGitInfo } = useQuery({
    queryKey: ["projectGitInfo", activeBoardId, value.projectId],
    queryFn: () => api.projects.gitInfo(activeBoardId!, value.projectId!),
    enabled: !!activeBoardId && !!value.projectId,
  });
  const { data: deliverables } = useQuery({
    queryKey: ["projectDeliverables", activeBoardId, value.projectId],
    queryFn: () => api.projects.deliverables(activeBoardId!, value.projectId!),
    enabled: !!activeBoardId && !!value.projectId,
  });
  // The credentials Vault is admin-only on the backend (ADR-098): other
  // roles would only collect a 403, so the picker simply stays empty.
  const isAdmin = useIsAdmin();
  const { data: vaultCredentials } = useQuery({
    queryKey: ["credentials"],
    queryFn: () => api.credentials.list(),
    enabled: open && isAdmin,
  });
  const { data: repos } = useQuery({
    queryKey: ["repos"],
    queryFn: () => api.repos.list(),
    enabled: open,
  });

  // ── Derived ──
  const availableAgents = useMemo(
    () => (agents ?? []).filter((a) => {
      if (a.status === "archived") return false;
      if (a.sealed) return false; // ADR-110 §4: a sealed place takes no tasks
      if (a.board_id == null) return true;
      if (a.board_id === activeBoardId) return true;
      return false;
    }),
    [agents, activeBoardId]
  );
  const selectedAgent = useMemo(
    () => availableAgents.find((a) => a.id === value.selectedAgentId) ?? null,
    [availableAgents, value.selectedAgentId]
  );
  const selectedProject = useMemo(
    () => (projects ?? []).find((p) => p.id === value.projectId) ?? null,
    [projects, value.projectId]
  );

  const autoSlug = useMemo(() => slugify(value.title), [value.title]);

  const workspacePreview = useMemo(() => {
    if (!selectedAgent) return null;
    const base = containerWorkspacePath(selectedAgent.workspace_path, selectedAgent.agent_runtime);
    if (selectedProject && selectedProject.name) {
      const projectSlug = slugify(selectedProject.name);
      const taskSlug = autoSlug || t("newTaskSlug");
      return `${base}/projects/${projectSlug}/.worktrees/${taskSlug}/`;
    }
    if (autoSlug) {
      return `${base}/${autoSlug}/ ${t("adHoc")}`;
    }
    return `${base}/`;
  }, [selectedAgent, selectedProject, autoSlug, t]);

  // ── Template apply ──
  const applyTemplate = useCallback((key: keyof typeof TEMPLATES) => {
    const { prefill } = TEMPLATES[key];
    const next: TaskFormPayload = {
      ...value,
      // Reset template-controlled fields first
      taskType: prefill.taskType,
      plannerMode: prefill.plannerMode ?? "auto",
      requestKind: prefill.requestKind ?? "",
      autonomyLevel: prefill.autonomyLevel ?? "",
      activeTemplate: key,
    };
    onChange(next);
    if (prefill.requestKind || prefill.autonomyLevel) setIntakeExpanded(true);
  }, [value, onChange]);

  const handleCreateProject = async (name: string, projectType: string): Promise<Project> => {
    if (!activeBoardId) throw new Error("No board");
    const project = await api.projects.create(activeBoardId, { name, project_type: projectType } as Partial<Project>);
    qc.invalidateQueries({ queryKey: ["projects", activeBoardId] });
    return project;
  };

  const handleInitRepo = async () => {
    if (!activeBoardId || !value.projectId || initLoading) return;
    setInitLoading(true);
    try {
      await api.projects.initRepo(activeBoardId, value.projectId);
      refetchGitInfo();
    } finally {
      setInitLoading(false);
    }
  };

  // ADR-052: single canonical repo-creation path from the task mask —
  // creates + registers a brand-new private GitHub repo.
  const handleCreateRepo = useCallback(async (name: string): Promise<Repo> => {
    try {
      const repo = await api.repos.createNew(name);
      qc.invalidateQueries({ queryKey: ["repos"] });
      return repo;
    } catch (err) {
      const msg = err instanceof Error && err.message ? err.message : t("repoCreateFailed");
      notify.error(msg);
      throw err;
    }
  }, [qc, t]);

  // Link an existing registry repo to the currently selected project.
  const handleLinkRepo = useCallback(async (repoId: string) => {
    if (!value.projectId) return;
    try {
      await api.repos.linkProject(repoId, value.projectId);
      qc.invalidateQueries({ queryKey: ["repos"] });
      refetchGitInfo();
      notify.success(t("repoLinked"));
    } catch (err) {
      const msg = err instanceof Error && err.message ? err.message : t("repoLinkFailed");
      notify.error(msg);
      throw err;
    }
  }, [qc, value.projectId, refetchGitInfo, t]);

  const toggleReportFormat = (fmt: string) => {
    patch({
      reportFormats: value.reportFormats.includes(fmt)
        ? value.reportFormats.filter((f) => f !== fmt)
        : [...value.reportFormats, fmt],
    });
  };

  const descriptionPlaceholder = value.activeTemplate
    ? t(`templates.${value.activeTemplate}.description`)
    : t("descriptionPlaceholder");
  const acceptancePlaceholder = value.activeTemplate
    ? t(`templates.${value.activeTemplate}.acceptance`)
    : null;

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") onEscape?.();
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) onSubmitShortcut?.();
  };

  // ── TWO-PANE LAYOUT (CreateTaskModal redesign) ──────────────────────
  // Hero (title + description) on the left, compact metadata rail on the
  // right; rarely-used controls live behind an "Erweitert" disclosure.
  // Shares all state/queries/handlers with the stacked layout below.
  if (layout === "two-pane") {
    const selCls = "w-full text-[11px] px-2.5 py-2 rounded-lg outline-none cursor-pointer transition-colors";
    const selStyle = (active: boolean): React.CSSProperties => ({
      background: C.deep,
      border: `1px solid ${active ? alpha(C.accent, 0.33) : C.border}`,
      color: active ? C.textPrimary : C.textMuted,
    });
    const pill = (active: boolean, color: string): React.CSSProperties => ({
      backgroundColor: active ? alpha(color, 0.13) : "transparent",
      color: active ? color : C.textMuted,
      border: `1px solid ${active ? alpha(color, 0.33) : C.border}`,
    });
    const sectionHead = (label: string) => (
      <div className="flex items-center gap-2.5">
        <span className="text-[10px] font-semibold uppercase tracking-[0.12em]" style={{ color: C.textMuted }}>{label}</span>
        <div className="flex-1 h-px" style={{ background: C.borderSubtle }} />
      </div>
    );

    return (
      <div className={className} style={{ display: "flex", flexDirection: "column", gap: "20px" }}>
        {/* Templates (full width) */}
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-[10px] shrink-0" style={{ color: C.textMuted }}>
            <Wand2 size={10} className="inline mr-1 mb-0.5" />{t("template")}
          </span>
          {(Object.keys(TEMPLATES) as Array<keyof typeof TEMPLATES>).map((key) => {
            const tpl = TEMPLATES[key]; const active = value.activeTemplate === key; const Icon = tpl.icon;
            return (
              <button key={key} type="button"
                onClick={() => (active ? patch({ activeTemplate: null }) : applyTemplate(key))}
                className="flex items-center gap-1 px-2.5 py-1 text-[10px] font-mono font-medium rounded-md transition-all cursor-pointer"
                style={{ color: active ? tpl.color : C.textMuted, background: active ? alpha(tpl.color, 0.08) : "transparent", border: `1px solid ${active ? alpha(tpl.color, 0.33) : C.border}` }}>
                <Icon size={10} />{t(`templates.${key}.label`)}
              </button>
            );
          })}
          {value.activeTemplate && (
            <button type="button" onClick={() => patch({ activeTemplate: null })} className="text-[10px] ml-1 cursor-pointer hover:underline" style={{ color: C.textMuted }}>{t("reset")}</button>
          )}
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_300px] gap-x-7 gap-y-6">
          {/* ── MAIN: hero ── */}
          <div className="flex flex-col gap-5 min-w-0">
            <div className="flex flex-col gap-1.5">
              <label htmlFor={`${fieldId}-title`} className="text-[11px] font-medium" style={{ color: C.textMuted }}>{t("title")} <span style={{ color: C.error }}>*</span></label>
              <input id={`${fieldId}-title`} ref={titleRef} type="text" required value={value.title}
                onChange={(e) => patch({ title: e.target.value })} onKeyDown={handleKeyDown}
                placeholder={t("titlePlaceholder")}
                className="w-full text-[15px] outline-none px-3.5 py-3 rounded-xl transition-all"
                style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                onFocus={(e) => { e.target.style.borderColor = alpha(C.accent, 0.4); e.target.style.boxShadow = `0 0 0 3px ${alpha(C.accent, 0.1)}`; }}
                onBlur={(e) => { e.target.style.borderColor = C.border; e.target.style.boxShadow = "none"; }}
                disabled={disabled} />
            </div>
            <div className="flex flex-col gap-1.5 flex-1">
              <label htmlFor={`${fieldId}-description`} className="text-[11px] font-medium" style={{ color: C.textMuted }}>{t("description")} <span style={{ color: C.textMuted }}>{t("optional")}</span></label>
              <textarea id={`${fieldId}-description`} ref={descriptionRef} value={value.description}
                onChange={(e) => patch({ description: e.target.value })}
                onKeyDown={handleKeyDown} placeholder={descriptionPlaceholder}
                className="w-full flex-1 text-sm outline-none px-3.5 py-3 rounded-xl resize-none transition-all"
                style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep, minHeight: "200px" }}
                onFocus={(e) => { e.target.style.borderColor = alpha(C.accent, 0.4); e.target.style.boxShadow = `0 0 0 3px ${alpha(C.accent, 0.1)}`; }}
                onBlur={(e) => { e.target.style.borderColor = C.border; e.target.style.boxShadow = "none"; }}
                disabled={disabled} />
            </div>
            <AnimatePresence>
              {value.plannerMode === "with_planner" && (
                <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.2 }} className="flex flex-col gap-3 overflow-hidden">
                  <div className="flex flex-col gap-1.5">
                    <label htmlFor={`${fieldId}-acceptance`} className="text-[11px] font-medium" style={{ color: C.textMuted }}>{t("acceptance")}</label>
                    <textarea id={`${fieldId}-acceptance`} aria-label={t("acceptance")} value={value.acceptanceCriteria} onChange={(e) => patch({ acceptanceCriteria: e.target.value })}
                      placeholder={acceptancePlaceholder ?? t("acceptancePlaceholder")} rows={2}
                      className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none" style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }} />
                  </div>
                  <div className="flex flex-col gap-1.5">
                    <label htmlFor={`${fieldId}-scope`} className="text-[11px] font-medium" style={{ color: C.textMuted }}>{t("scopeOut")}</label>
                    <textarea id={`${fieldId}-scope`} aria-label={t("scopeOut")} value={value.scopeOut} onChange={(e) => patch({ scopeOut: e.target.value })}
                      placeholder={t("scopeOutPlaceholder")} rows={2}
                      className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none" style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }} />
                  </div>
                </motion.div>
              )}
            </AnimatePresence>
          </div>

          {/* ── RAIL: metadata ── */}
          <div className="flex flex-col gap-5 min-w-0 lg:pl-7 lg:border-l" style={{ borderColor: C.borderSubtle }}>
            {/* Project & repo - directly after title/description, before the secondary
                assignment/execution options (operator, 07-04: repo choice is important
                enough not to disappear under agent/priority). */}
            <div className="flex flex-col gap-3">
              {sectionHead(t("sectionProject"))}
              <ProjectCombobox projects={projects ?? []} value={value.projectId}
                onChange={(id) => patch({ projectId: id, phaseId: null, deliverableId: null, branchName: "", repoId: null })}
                onCreateProject={handleCreateProject} accent={C.accent} textPrimary={C.textPrimary} textMuted={C.textMuted} textSecondary={C.textSecondary} border={C.border} deep={C.deep} />
              {value.projectId && phases && phases.length > 0 && (
                <div className="flex flex-col gap-1.5">
                  <label htmlFor={`${fieldId}-phase`} className="text-[10px]" style={{ color: C.textMuted }}>{t("phase")}</label>
                  <select id={`${fieldId}-phase`} aria-label={t("phase")} value={value.phaseId ?? ""} onChange={(e) => patch({ phaseId: e.target.value || null })} className={selCls} style={selStyle(!!value.phaseId)}>
                    <option value="">{t("noPhase")}</option>
                    {phases.filter((p) => p.status === "active" || p.status === "pending").map((p) => (<option key={p.id} value={p.id}>{p.status === "active" ? "● " : "○ "}{p.title}</option>))}
                  </select>
                </div>
              )}
              {value.projectId && deliverables && deliverables.length > 0 && (
                <div className="flex flex-col gap-1.5">
                  <label htmlFor={`${fieldId}-deliverable`} className="text-[10px]" style={{ color: C.textMuted }}>{t("basedOn")}</label>
                  <select id={`${fieldId}-deliverable`} aria-label={t("basedOnAria")} value={value.deliverableId ?? ""} onChange={(e) => patch({ deliverableId: e.target.value || null })} className={selCls} style={selStyle(!!value.deliverableId)}>
                    <option value="">{t("noDeliverable")}</option>
                    {deliverables.map((d) => (<option key={d.id} value={d.id}>{d.title} ({d.deliverable_type})</option>))}
                  </select>
                </div>
              )}
              {value.projectId ? (
                <GitInfoBox gitInfo={gitInfo} isLoading={gitInfoLoading} autoSlug={autoSlug} branchName={value.branchName} onBranchNameChange={(name) => patch({ branchName: name })} onInitRepo={handleInitRepo} initLoading={initLoading} repos={repos ?? []} onLinkRepo={handleLinkRepo} accent={C.accent} textPrimary={C.textPrimary} textMuted={C.textMuted} textSecondary={C.textSecondary} border={C.border} deep={C.deep} warning={C.warning} online={C.online} />
              ) : (
                <GitInfoBox gitInfo={null} isLoading={false} autoSlug={autoSlug} branchName={value.branchName} onBranchNameChange={(name) => patch({ branchName: name })} onInitRepo={() => {}} initLoading={false} adHocMode repos={repos ?? []} repoId={value.repoId} onRepoIdChange={(id) => patch({ repoId: id })} onCreateRepo={handleCreateRepo} accent={C.accent} textPrimary={C.textPrimary} textMuted={C.textMuted} textSecondary={C.textSecondary} border={C.border} deep={C.deep} warning={C.warning} />
              )}
            </div>

            {/* Reference files (ADR-053) */}
            {enableReferenceFiles && (
              <div className="flex flex-col gap-3">
                {sectionHead(t("sectionFiles"))}
                <label
                  className="flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg text-[11px] cursor-pointer transition-colors self-start"
                  style={{ border: `1px dashed ${C.border}`, color: C.textMuted }}
                >
                  <Paperclip size={11} />
                  {t("addFiles")}
                  <input
                    type="file"
                    multiple
                    accept={REFERENCE_FILE_ACCEPT}
                    onChange={handleReferenceFilesPicked}
                    className="hidden"
                    disabled={disabled}
                  />
                </label>
                {stagedReferenceFiles.length > 0 && (
                  <div className="flex flex-col gap-1.5">
                    {stagedReferenceFiles.map((f) => (
                      <div
                        key={f.id}
                        className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg text-[11px]"
                        style={{ background: C.deep, border: `1px solid ${C.border}` }}
                      >
                        <span className="truncate flex-1" style={{ color: C.textPrimary }}>{f.file.name}</span>
                        <span className="shrink-0" style={{ color: C.textMuted }}>{formatBytes(f.file.size)}</span>
                        <button
                          type="button"
                          onClick={() => removeStagedReferenceFile(f.id)}
                          disabled={disabled}
                          aria-label={t("removeFile", { name: f.file.name })}
                          className="shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                          style={{ color: C.textMuted }}
                        >
                          <X size={11} />
                        </button>
                      </div>
                    ))}
                    <textarea
                      aria-label={t("fileNoteAria")}
                      value={referenceNote}
                      onChange={(e) => updateReferenceNote(e.target.value)}
                      placeholder={t("fileNotePlaceholder")}
                      rows={2}
                      disabled={disabled}
                      className="w-full text-[11px] px-2.5 py-2 rounded-lg outline-none resize-none"
                      style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                    />
                  </div>
                )}
              </div>
            )}

            {/* Zuweisung */}
            <div className="flex flex-col gap-3">
              {sectionHead(t("sectionAssign"))}
              <div className="flex flex-col gap-1.5">
                <label htmlFor={`${fieldId}-agent`} className="text-[10px]" style={{ color: C.textMuted }}><Users size={10} className="inline mr-1" />{t("agent")}</label>
                <div className="flex items-center gap-2">
                  {selectedAgent && <span className="w-2 h-2 rounded-full shrink-0" style={{ background: C.online }} />}
                  <select id={`${fieldId}-agent`} aria-label={t("agent")} value={value.selectedAgentId ?? ""} onChange={(e) => patch({ selectedAgentId: e.target.value || null })} className={selCls} style={selStyle(!!selectedAgent)}>
                    <option value="">{t("agentAuto")}</option>
                    {availableAgents.map((a) => (<option key={a.id} value={a.id}>{a.name} — {a.role ? roleLabel(a.role) : t("agent")}</option>))}
                  </select>
                </div>
              </div>
              <div className="flex flex-col gap-1.5">
                <span className="text-[10px]" style={{ color: C.textMuted }}>{t("priority")}</span>
                <div className="flex items-center gap-1">
                  {PRIORITY_OPTIONS.map((opt) => (
                    <button key={opt.value} type="button" onClick={() => patch({ priority: opt.value })} aria-label={t("priorityAria", { level: t(`priorityLevel.${opt.value}`) })} aria-pressed={value.priority === opt.value}
                      className="w-7 h-7 flex items-center justify-center rounded-lg text-[10px] font-bold transition-all cursor-pointer" style={pill(value.priority === opt.value, opt.color)}>
                      {t(`priorityGlyph.${opt.value}`)}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {/* Execution */}
            <div className="flex flex-col gap-3">
              {sectionHead(t("sectionRun"))}
              <div className="flex flex-col gap-1.5">
                <span className="text-[10px]" style={{ color: C.textMuted }}>{t("type")}</span>
                <div className="flex items-center gap-1.5 flex-wrap">
                  {TASK_TYPE_OPTIONS.map((opt) => (
                    <button key={opt.value} type="button" onClick={() => patch({ taskType: opt.value })} aria-pressed={value.taskType === opt.value}
                      className="px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.taskType === opt.value, C.accent)}>
                      {t(opt.labelKey)}
                    </button>
                  ))}
                </div>
              </div>
              <div className="flex flex-col gap-1.5">
                <label htmlFor={`${fieldId}-deadline`} className="text-[10px]" style={{ color: C.textMuted }}><Calendar size={10} className="inline mr-1" />{t("deadline")}</label>
                <input id={`${fieldId}-deadline`} type="date" aria-label={t("deadline")} value={value.dueAt} onChange={(e) => patch({ dueAt: e.target.value })}
                  className="w-full text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer" style={{ background: C.deep, border: `1px solid ${value.dueAt ? alpha(C.accent, 0.33) : C.border}`, color: value.dueAt ? C.textPrimary : C.textMuted }} />
              </div>
              <PlannerSlider value={value.plannerMode} onChange={(m) => patch({ plannerMode: m })} accent={C.accent} textMuted={C.textMuted} textSecondary={C.textSecondary} border={C.border} />
            </div>

            {workspacePreview && (
              <div className="flex items-start gap-2 px-3 py-2 rounded-lg font-mono text-[10px]" style={{ background: alpha(C.accent, 0.03), border: `1px solid ${alpha(C.accent, 0.13)}` }}>
                <FolderKanban size={11} style={{ color: C.accent, flexShrink: 0, marginTop: 1 }} />
                <div className="min-w-0">
                  <span style={{ color: C.textMuted }}>{t("workspace")} </span>
                  <span style={{ color: C.textPrimary, wordBreak: "break-all" }}>{workspacePreview}</span>
                </div>
              </div>
            )}

            {/* Erweitert (progressive disclosure replaces the Schnell/Strukturiert toggle) */}
            <div className="flex flex-col gap-3" style={{ borderTop: `1px solid ${C.borderSubtle}`, paddingTop: "14px" }}>
              <button type="button" onClick={() => setAdvancedExpanded((v) => !v)} aria-expanded={advancedExpanded} aria-controls={`${fieldId}-advanced`}
                className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-[0.12em] transition-colors cursor-pointer self-start" style={{ color: advancedExpanded ? C.accent : C.textMuted }}>
                {advancedExpanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                <Settings2 size={11} />{t("advanced")}
                {!advancedExpanded && (<span className="normal-case tracking-normal font-normal" style={{ color: C.textMuted }}>{t("advancedSummary")}</span>)}
              </button>
              <AnimatePresence>
                {advancedExpanded && (
                  <motion.div id={`${fieldId}-advanced`} initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.2 }} className="flex flex-col gap-4 overflow-hidden">
                    <div className="flex flex-col gap-1.5">
                      <label htmlFor={`${fieldId}-approval`} className="text-[10px]" style={{ color: C.textMuted }}>{t("approval")}</label>
                      <select id={`${fieldId}-approval`} aria-label={t("approvalAria")} value={value.approvalPolicy} onChange={(e) => patch({ approvalPolicy: e.target.value })} className={selCls} style={selStyle(!!value.approvalPolicy)}>
                        {APPROVAL_OPTIONS.map((opt) => (<option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>))}
                      </select>
                    </div>
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <button type="button" onClick={() => patch({ needsBrowser: !value.needsBrowser })} aria-pressed={value.needsBrowser} title={t("browserTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.needsBrowser, C.info)}><Globe size={11} />{t("browser")}</button>
                      <button type="button" onClick={() => patch({ requiresAuth: !value.requiresAuth })} aria-pressed={value.requiresAuth} title={t("authTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.requiresAuth, C.warning)}><KeyRound size={11} />{t("auth")}</button>
                      <button type="button" onClick={() => patch({ reportBack: !value.reportBack })} aria-pressed={value.reportBack} title={t("reportBackTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.reportBack, C.online)}><MessageSquare size={11} />{t("reportBack")}</button>
                      <button type="button" onClick={() => patch({ e2eTestRequired: !value.e2eTestRequired })} aria-pressed={value.e2eTestRequired} title={t("e2eTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.e2eTestRequired, C.accent)}><MousePointerClick size={11} />{t("e2e")}</button>
                      <button type="button" onClick={() => patch({ humanReviewRequired: !value.humanReviewRequired, ...(value.humanReviewRequired ? {} : { skipReview: false }) })} aria-pressed={value.humanReviewRequired} title={t("humanReviewTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.humanReviewRequired, C.accent)}><UserCheck size={11} />{t("humanReview")}</button>
                      <button type="button" onClick={() => patch({ skipReview: !value.skipReview, ...(value.skipReview ? {} : { humanReviewRequired: false }) })} aria-pressed={value.skipReview} title={t("skipReviewTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.skipReview, C.accent)}><FastForward size={11} />{t("skipReview")}</button>
                      <button type="button" onClick={() => patch({ blockerToOperator: !value.blockerToOperator })} aria-pressed={value.blockerToOperator} title={t("blockerToMeTitle")} className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.blockerToOperator, C.warning)}><BellRing size={11} />{t("blockerToMe")}</button>
                    </div>
                    <AnimatePresence>
                      {value.requiresAuth && (
                        <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.15 }} className="flex flex-col gap-2 overflow-hidden pl-2" style={{ borderLeft: `2px solid ${alpha(C.warning, 0.2)}` }}>
                          <div className="flex items-center gap-2">
                            <button type="button" onClick={() => patch({ credentialMode: "vault" })} className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer" style={pill(value.credentialMode === "vault", C.warning)}>{t("credFromVault")}</button>
                            <button type="button" onClick={() => patch({ credentialMode: "inline" })} className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer" style={pill(value.credentialMode === "inline", C.warning)}>{t("credInline")}</button>
                          </div>
                          {value.credentialMode === "vault" && (
                            <select aria-label={t("credSelectAria")} value={value.credentialId ?? ""} onChange={(e) => patch({ credentialId: e.target.value || null })} className={selCls} style={selStyle(!!value.credentialId)}>
                              <option value="">{t("credSelect")}</option>
                              {(vaultCredentials ?? []).map((c) => (<option key={c.id} value={c.id}>{c.name} ({c.credential_type})</option>))}
                            </select>
                          )}
                          {value.credentialMode === "inline" && (
                            <textarea aria-label={t("credInlineAria")} value={value.inlineCredentials} onChange={(e) => patch({ inlineCredentials: e.target.value })} placeholder={t("credInlinePlaceholder")} rows={2} className="w-full text-[11px] px-3 py-2 rounded-xl outline-none resize-none font-mono" style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }} />
                          )}
                        </motion.div>
                      )}
                    </AnimatePresence>
                    <AnimatePresence>
                      {value.reportBack && (
                        <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.15 }} className="flex flex-col gap-2 overflow-hidden pl-2" style={{ borderLeft: `2px solid ${alpha(C.online, 0.2)}` }}>
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="text-[10px]" style={{ color: C.textMuted }}>{t("channel")}</span>
                            {["discord", "telegram"].map((ch) => (<button key={ch} type="button" onClick={() => patch({ reportChannel: ch })} className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer" style={pill(value.reportChannel === ch, C.online)}>{ch.charAt(0).toUpperCase() + ch.slice(1)}</button>))}
                          </div>
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className="text-[10px]" style={{ color: C.textMuted }}>{t("format")}</span>
                            {REPORT_FORMATS.map((fmt) => (<button key={fmt} type="button" onClick={() => toggleReportFormat(fmt)} className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer" style={pill(value.reportFormats.includes(fmt), C.online)}>{t(`reportFormat.${fmt}`)}</button>))}
                          </div>
                        </motion.div>
                      )}
                    </AnimatePresence>
                    <div className="flex flex-col gap-1.5">
                      <span className="text-[10px]" style={{ color: C.textMuted }}>{t("referenceUrls")}</span>
                      <UrlListInput value={value.referenceUrls} onChange={(urls) => patch({ referenceUrls: urls })} textPrimary={C.textPrimary} textMuted={C.textMuted} border={C.border} deep={C.deep} accent={C.accent} />
                    </div>
                    <div className="flex flex-col gap-3" style={{ borderTop: `1px solid ${C.borderSubtle}`, paddingTop: "10px" }}>
                      <span className="text-[10px] font-medium flex items-center gap-1.5" style={{ color: C.textMuted }}><ClipboardList size={11} />{t("intake")}</span>
                      <div className="flex flex-col gap-1.5">
                        <label htmlFor={`${fieldId}-requestkind`} className="text-[10px]" style={{ color: C.textMuted }}>{t("requestKind")}</label>
                        <select id={`${fieldId}-requestkind`} aria-label={t("requestKind")} value={value.requestKind} onChange={(e) => patch({ requestKind: e.target.value })} className={selCls} style={selStyle(!!value.requestKind)}>
                          {REQUEST_KIND_OPTIONS.map((opt) => (<option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>))}
                        </select>
                      </div>
                      <div className="flex flex-col gap-1.5">
                        <label htmlFor={`${fieldId}-autonomy`} className="text-[10px]" style={{ color: C.textMuted }}>{t("autonomy")}</label>
                        <select id={`${fieldId}-autonomy`} aria-label={t("autonomy")} value={value.autonomyLevel} onChange={(e) => patch({ autonomyLevel: e.target.value })} className={selCls} style={selStyle(!!value.autonomyLevel)}>
                          {AUTONOMY_OPTIONS.map((opt) => (<option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>))}
                        </select>
                      </div>
                      <textarea aria-label={t("desiredOutput")} value={value.desiredOutput} onChange={(e) => patch({ desiredOutput: e.target.value })} placeholder={t("desiredOutputPlaceholder")} rows={2} className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none" style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }} />
                      <textarea aria-label={t("referenceNotes")} value={value.referenceNotes} onChange={(e) => patch({ referenceNotes: e.target.value })} placeholder={t("referenceNotesPlaceholder")} rows={2} className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none" style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }} />
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="text-[10px]" style={{ color: C.textMuted }}>{t("publish")}</span>
                        <button type="button" onClick={() => patch({ publishAllowed: value.publishAllowed === true ? null : true })} className="px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.publishAllowed === true, C.online)}>{t("publishAllowed")}</button>
                        <button type="button" onClick={() => patch({ publishAllowed: value.publishAllowed === false ? null : false })} className="px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer" style={pill(value.publishAllowed === false, C.warning)}>{t("publishDraft")}</button>
                        {value.publishAllowed === null && (<span className="text-[10px]" style={{ color: C.textMuted }}>{t("publishAgentDecides")}</span>)}
                      </div>
                    </div>
                  </motion.div>
                )}
              </AnimatePresence>
            </div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className={className} style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
      {/* ── Templates (Quick-Start Chips) ── */}
      <div className="flex items-center gap-2 flex-wrap">
        <span className="text-[10px] shrink-0" style={{ color: C.textMuted }}>
          <Wand2 size={10} className="inline mr-1 mb-0.5" />
          {t("template")}
        </span>
        {(Object.keys(TEMPLATES) as Array<keyof typeof TEMPLATES>).map((key) => {
          const tpl = TEMPLATES[key];
          const active = value.activeTemplate === key;
          const Icon = tpl.icon;
          return (
            <button
              key={key}
              type="button"
              onClick={() => (active ? patch({ activeTemplate: null }) : applyTemplate(key))}
              className="flex items-center gap-1 px-2.5 py-1 text-[10px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                color: active ? tpl.color : C.textMuted,
                background: active ? alpha(tpl.color, 0.08) : "transparent",
                border: `1px solid ${active ? alpha(tpl.color, 0.33) : C.border}`,
              }}
            >
              <Icon size={10} />
              {t(`templates.${key}.label`)}
            </button>
          );
        })}
        {value.activeTemplate && (
          <button
            type="button"
            onClick={() => patch({ activeTemplate: null })}
            className="text-[10px] ml-1 cursor-pointer hover:underline"
            style={{ color: C.textMuted }}
          >
            {t("reset")}
          </button>
        )}
      </div>

      {/* ── Title ── */}
      <div className="flex flex-col gap-1">
        <label htmlFor={`${fieldId}-title`} className="text-[10px] font-medium" style={{ color: C.textMuted }}>
          {t("title")} <span style={{ color: C.error }}>*</span>
        </label>
        <input
          id={`${fieldId}-title`}
          ref={titleRef}
          type="text"
          required
          value={value.title}
          onChange={(e) => patch({ title: e.target.value })}
          onKeyDown={handleKeyDown}
          placeholder={t("titlePlaceholder")}
          className="w-full text-sm outline-none px-3 py-2.5 rounded-xl transition-all"
          style={{
            border: `1px solid ${C.border}`,
            color: C.textPrimary,
            backgroundColor: C.deep,
          }}
          onFocus={(e) => { e.target.style.borderColor = alpha(C.accent, 0.4); e.target.style.boxShadow = `0 0 16px ${alpha(C.accent, 0.08)}`; }}
          onBlur={(e) => { e.target.style.borderColor = C.border; e.target.style.boxShadow = "none"; }}
          disabled={disabled}
        />
      </div>

      {/* ── Description ── */}
      <div className="flex flex-col gap-1">
        <label htmlFor={`${fieldId}-description`} className="text-[10px] font-medium" style={{ color: C.textMuted }}>
          {t("description")} <span style={{ color: C.textMuted }}>{t("optional")}</span>
        </label>
        <textarea
          id={`${fieldId}-description`}
          ref={descriptionRef}
          value={value.description}
          onChange={(e) => {
            patch({ description: e.target.value });
            const el = descriptionRef?.current;
            if (el) {
              el.style.height = "auto";
              el.style.height = `${el.scrollHeight}px`;
            }
          }}
          onKeyDown={handleKeyDown}
          placeholder={descriptionPlaceholder}
          className="w-full text-sm outline-none px-3 py-2.5 rounded-xl resize-none transition-all"
          style={{
            border: `1px solid ${C.border}`,
            color: C.textPrimary,
            backgroundColor: C.deep,
            minHeight: "96px",
            overflowY: "hidden",
          }}
          onFocus={(e) => { e.target.style.borderColor = alpha(C.accent, 0.4); e.target.style.boxShadow = `0 0 16px ${alpha(C.accent, 0.08)}`; }}
          onBlur={(e) => { e.target.style.borderColor = C.border; e.target.style.boxShadow = "none"; }}
          disabled={disabled}
        />
      </div>

      {/* ── Priority + Mode-Toggle (Row) ── */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-2">
          <span className="text-[10px]" style={{ color: C.textMuted }}>{t("priority")}:</span>
          <div className="flex items-center gap-1">
            {PRIORITY_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                onClick={() => patch({ priority: opt.value })}
                aria-label={t("priorityAria", { level: t(`priorityLevel.${opt.value}`) })}
                className="w-6 h-6 flex items-center justify-center rounded-lg text-[10px] font-bold transition-all cursor-pointer"
                style={{
                  backgroundColor: value.priority === opt.value ? alpha(opt.color, 0.13) : "transparent",
                  color: value.priority === opt.value ? opt.color : C.textMuted,
                  border: value.priority === opt.value ? `1px solid ${alpha(opt.color, 0.4)}` : "1px solid transparent",
                }}
              >
                {t(`priorityGlyph.${opt.value}`)}
              </button>
            ))}
          </div>
        </div>

        {/* Mode toggle */}
        <div
          className="flex items-center rounded-lg p-0.5"
          style={{ background: C.deep, border: `1px solid ${C.border}` }}
        >
          {(["schnell", "strukturiert"] as TaskMode[]).map((m) => {
            const active = mode === m;
            const Icon = m === "schnell" ? Zap : Settings2;
            return (
              <button
                key={m}
                type="button"
                onClick={() => toggleMode(m)}
                className="flex items-center gap-1 px-2.5 py-1 text-[10px] font-mono font-medium rounded-md transition-all cursor-pointer"
                style={{
                  color: active ? C.accent : C.textMuted,
                  background: active ? alpha(C.accent, 0.08) : "transparent",
                }}
              >
                <Icon size={10} />
                {m === "schnell" ? t("modeQuick") : t("modeStructured")}
              </button>
            );
          })}
        </div>
      </div>

      {/* ── Agent Grid ── */}
      {availableAgents.length > 0 && (
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between">
            <span className="text-[10px]" style={{ color: C.textMuted }}>
              <Users size={10} className="inline mr-1" />
              {selectedAgent ? t("agentSelected", { name: selectedAgent.name }) : t("agentAutoIfEmpty")}
            </span>
            {value.selectedAgentId && (
              <button
                type="button"
                onClick={() => patch({ selectedAgentId: null })}
                className="text-[9px] cursor-pointer hover:underline"
                style={{ color: C.textMuted }}
              >
                {t("reset")}
              </button>
            )}
          </div>
          <div className="grid grid-cols-3 gap-1.5">
            {availableAgents.map((a) => (
              <AgentCard
                key={a.id}
                agent={a}
                selected={value.selectedAgentId === a.id}
                onSelect={() =>
                  patch({ selectedAgentId: value.selectedAgentId === a.id ? null : a.id })
                }
              />
            ))}
          </div>
        </div>
      )}

      {/* ── Project ── */}
      <ProjectCombobox
        projects={projects ?? []}
        value={value.projectId}
        onChange={(id) => {
          patch({
            projectId: id,
            phaseId: null,
            deliverableId: null,
            branchName: "",
            repoId: null,
          });
        }}
        onCreateProject={handleCreateProject}
        accent={C.accent}
        textPrimary={C.textPrimary}
        textMuted={C.textMuted}
        textSecondary={C.textSecondary}
        border={C.border}
        deep={C.deep}
      />

      {/* ── Workspace-Path Preview ── */}
      {workspacePreview && (
        <motion.div
          initial={{ opacity: 0, y: -4 }}
          animate={{ opacity: 1, y: 0 }}
          className="flex items-center gap-2 px-3 py-2 rounded-lg font-mono text-[10px]"
          style={{
            background: alpha(C.accent, 0.03),
            border: `1px solid ${alpha(C.accent, 0.13)}`,
            color: C.textSecondary,
          }}
        >
          <FolderKanban size={11} style={{ color: C.accent, flexShrink: 0 }} />
          <span style={{ color: C.textMuted }}>{t("workspace")}</span>
          <code style={{ color: C.textPrimary }}>{workspacePreview}</code>
        </motion.div>
      )}

      {/* ── QUICK MODE: compact skip-review toggle (most frequent job case) ── */}
      {mode === "schnell" && (
        <button
          type="button"
          onClick={() => patch({ skipReview: !value.skipReview, ...(value.skipReview ? {} : { humanReviewRequired: false }) })}
          aria-pressed={value.skipReview}
          title={t("skipReviewTitle")}
          className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer self-start"
          style={{
            backgroundColor: value.skipReview ? alpha(C.accent, 0.13) : "transparent",
            color: value.skipReview ? C.accent : C.textMuted,
            border: value.skipReview ? `1px solid ${alpha(C.accent, 0.4)}` : `1px solid ${C.border}`,
          }}
        >
          <FastForward size={11} />
          {t("skipReview")}
        </button>
      )}

      {/* ── SCHNELL-MODE: Kompakter Auth-Toggle ── */}
      {mode === "schnell" && (vaultCredentials ?? []).length > 0 && (
        <div className="flex flex-col gap-2">
          <button
            type="button"
            onClick={() => patch({ requiresAuth: !value.requiresAuth })}
            className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer self-start"
            style={{
              backgroundColor: value.requiresAuth ? alpha(C.warning, 0.13) : "transparent",
              color: value.requiresAuth ? C.warning : C.textMuted,
              border: value.requiresAuth ? `1px solid ${alpha(C.warning, 0.4)}` : `1px solid ${C.border}`,
            }}
          >
            <KeyRound size={11} />
            {t("auth")}
            {value.requiresAuth && value.credentialId && (() => {
              const cred = (vaultCredentials ?? []).find((c) => c.id === value.credentialId);
              return cred ? <span style={{ opacity: 0.75 }}>· {cred.name}</span> : null;
            })()}
          </button>
          <AnimatePresence>
            {value.requiresAuth && (
              <motion.div
                initial={{ opacity: 0, height: 0 }}
                animate={{ opacity: 1, height: "auto" }}
                exit={{ opacity: 0, height: 0 }}
                transition={{ duration: 0.15 }}
                className="flex flex-col gap-2 overflow-hidden pl-2"
                style={{ borderLeft: `2px solid ${alpha(C.warning, 0.2)}` }}
              >
                <select
                  aria-label={t("credSelectAria")}
                  value={value.credentialId ?? ""}
                  onChange={(e) => patch({ credentialId: e.target.value || null, credentialMode: "vault" })}
                  className="text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
                  style={{
                    background: C.deep,
                    border: `1px solid ${value.credentialId ? alpha(C.warning, 0.4) : C.border}`,
                    color: value.credentialId ? C.warning : C.textMuted,
                  }}
                >
                  <option value="">{t("credSelect")}</option>
                  {(vaultCredentials ?? []).map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name} ({c.credential_type})
                    </option>
                  ))}
                </select>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
      )}

      {/* ── STRUKTURIERT-ONLY CONTENT ── */}
      {mode === "strukturiert" && (
        <div className="flex flex-col gap-4">
          {/* Phase + Deliverable-Ref */}
          {value.projectId && phases && phases.length > 0 && (
            <div className="flex items-center gap-2">
              <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>{t("phase")}:</span>
              <select
                aria-label={t("phase")}
                value={value.phaseId ?? ""}
                onChange={(e) => patch({ phaseId: e.target.value || null })}
                className="flex-1 text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
                style={{
                  background: C.deep,
                  border: `1px solid ${value.phaseId ? alpha(C.accent, 0.4) : C.border}`,
                  color: value.phaseId ? C.accent : C.textMuted,
                }}
              >
                <option value="">{t("noPhase")}</option>
                {phases
                  .filter((p) => p.status === "active" || p.status === "pending")
                  .map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.status === "active" ? "●" : "○"} {p.title}
                    </option>
                  ))}
              </select>
            </div>
          )}

          {value.projectId && deliverables && deliverables.length > 0 && (
            <div className="flex items-center gap-2">
              <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>{t("basedOn")}:</span>
              <select
                aria-label={t("basedOnAria")}
                value={value.deliverableId ?? ""}
                onChange={(e) => patch({ deliverableId: e.target.value || null })}
                className="flex-1 text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
                style={{
                  background: C.deep,
                  border: `1px solid ${value.deliverableId ? alpha(C.accent, 0.4) : C.border}`,
                  color: value.deliverableId ? C.accent : C.textMuted,
                }}
              >
                <option value="">{t("noDeliverable")}</option>
                {deliverables.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.title} ({d.deliverable_type})
                  </option>
                ))}
              </select>
            </div>
          )}

          {/* Git Info */}
          {value.projectId ? (
            <GitInfoBox
              gitInfo={gitInfo}
              isLoading={gitInfoLoading}
              autoSlug={autoSlug}
              branchName={value.branchName}
              onBranchNameChange={(name) => patch({ branchName: name })}
              onInitRepo={handleInitRepo}
              initLoading={initLoading}
              repos={repos ?? []}
              onLinkRepo={handleLinkRepo}
              accent={C.accent}
              textPrimary={C.textPrimary}
              textMuted={C.textMuted}
              textSecondary={C.textSecondary}
              border={C.border}
              deep={C.deep}
              warning={C.warning}
              online={C.online}
            />
          ) : (
            <GitInfoBox
              gitInfo={null}
              isLoading={false}
              autoSlug={autoSlug}
              branchName={value.branchName}
              onBranchNameChange={(name) => patch({ branchName: name })}
              onInitRepo={() => {}}
              initLoading={false}
              adHocMode
              repos={repos ?? []}
              repoId={value.repoId}
              onRepoIdChange={(id) => patch({ repoId: id })}
              onCreateRepo={handleCreateRepo}
              accent={C.accent}
              textPrimary={C.textPrimary}
              textMuted={C.textMuted}
              textSecondary={C.textSecondary}
              border={C.border}
              deep={C.deep}
              warning={C.warning}
            />
          )}

          {/* Task-Type */}
          <div className="flex items-center gap-2">
            <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>{t("type")}:</span>
            <div className="flex items-center gap-1.5">
              {TASK_TYPE_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  type="button"
                  onClick={() => patch({ taskType: opt.value })}
                  className="px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
                  style={{
                    backgroundColor: value.taskType === opt.value ? alpha(C.accent, 0.13) : "transparent",
                    color: value.taskType === opt.value ? C.accent : C.textMuted,
                    border: `1px solid ${value.taskType === opt.value ? alpha(C.accent, 0.4) : C.border}`,
                  }}
                >
                  {t(opt.labelKey)}
                </button>
              ))}
            </div>
          </div>

          {/* PlannerSlider */}
          <PlannerSlider
            value={value.plannerMode}
            onChange={(m) => patch({ plannerMode: m })}
            accent={C.accent}
            textMuted={C.textMuted}
            textSecondary={C.textSecondary}
            border={C.border}
          />

          {/* Planner details */}
          <AnimatePresence>
            {value.plannerMode === "with_planner" && (
              <motion.div
                initial={{ opacity: 0, height: 0 }}
                animate={{ opacity: 1, height: "auto" }}
                exit={{ opacity: 0, height: 0 }}
                transition={{ duration: 0.2 }}
                className="flex flex-col gap-3 overflow-hidden"
              >
                <textarea
                  aria-label={t("acceptance")}
                  value={value.acceptanceCriteria}
                  onChange={(e) => patch({ acceptanceCriteria: e.target.value })}
                  placeholder={acceptancePlaceholder ?? t("acceptancePlaceholderLong")}
                  rows={2}
                  className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none"
                  style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                />
                <textarea
                  aria-label={t("scopeOut")}
                  value={value.scopeOut}
                  onChange={(e) => patch({ scopeOut: e.target.value })}
                  placeholder={t("scopeOutPlaceholderLong")}
                  rows={2}
                  className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none"
                  style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                />
              </motion.div>
            )}
          </AnimatePresence>

          {/* Deadline */}
          <div className="flex items-center gap-2">
            <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>
              <Calendar size={10} className="inline mr-1" />
              {t("deadline")}:
            </span>
            <input
              type="date"
              aria-label={t("deadline")}
              value={value.dueAt}
              onChange={(e) => patch({ dueAt: e.target.value })}
              className="text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
              style={{
                background: C.deep,
                border: `1px solid ${value.dueAt ? alpha(C.accent, 0.4) : C.border}`,
                color: value.dueAt ? C.textPrimary : C.textMuted,
              }}
            />
          </div>

          <textarea
            aria-label={t("risks")}
            value={value.riskNotes}
            onChange={(e) => patch({ riskNotes: e.target.value })}
            placeholder={t("risksPlaceholder")}
            rows={2}
            className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none"
            style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
          />

          <div className="flex flex-col gap-1">
            <span className="text-[10px]" style={{ color: C.textMuted }}>{t("referenceUrls")}:</span>
            <UrlListInput
              value={value.referenceUrls}
              onChange={(urls) => patch({ referenceUrls: urls })}
              textPrimary={C.textPrimary}
              textMuted={C.textMuted}
              border={C.border}
              deep={C.deep}
              accent={C.accent}
            />
          </div>

          {/* Approval */}
          <div className="flex items-center gap-2">
            <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>{t("approval")}:</span>
            <select
              aria-label={t("approvalAria")}
              value={value.approvalPolicy}
              onChange={(e) => patch({ approvalPolicy: e.target.value })}
              className="text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
              style={{
                background: C.deep,
                border: `1px solid ${value.approvalPolicy ? alpha(C.accent, 0.4) : C.border}`,
                color: value.approvalPolicy ? C.accent : C.textMuted,
              }}
            >
              {APPROVAL_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>
              ))}
            </select>
          </div>

          {/* Toggles row */}
          <div className="flex items-center gap-2 flex-wrap">
            <button
              type="button"
              onClick={() => patch({ needsBrowser: !value.needsBrowser })}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.needsBrowser ? alpha(C.info, 0.13) : "transparent",
                color: value.needsBrowser ? C.info : C.textMuted,
                border: value.needsBrowser ? `1px solid ${alpha(C.info, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <Globe size={11} />
              {t("browser")}
            </button>
            <button
              type="button"
              onClick={() => patch({ e2eTestRequired: !value.e2eTestRequired })}
              title={t("e2eTitle")}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.e2eTestRequired ? alpha(C.accent, 0.13) : "transparent",
                color: value.e2eTestRequired ? C.accent : C.textMuted,
                border: value.e2eTestRequired ? `1px solid ${alpha(C.accent, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <MousePointerClick size={11} />
              {t("e2e")}
            </button>
            <button
              type="button"
              onClick={() => patch({ humanReviewRequired: !value.humanReviewRequired, ...(value.humanReviewRequired ? {} : { skipReview: false }) })}
              title={t("humanReviewTitle")}
              aria-pressed={value.humanReviewRequired}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.humanReviewRequired ? alpha(C.accent, 0.13) : "transparent",
                color: value.humanReviewRequired ? C.accent : C.textMuted,
                border: value.humanReviewRequired ? `1px solid ${alpha(C.accent, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <UserCheck size={11} />
              {t("humanReview")}
            </button>
            <button
              type="button"
              onClick={() => patch({ skipReview: !value.skipReview, ...(value.skipReview ? {} : { humanReviewRequired: false }) })}
              aria-pressed={value.skipReview}
              title={t("skipReviewTitle")}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.skipReview ? alpha(C.accent, 0.13) : "transparent",
                color: value.skipReview ? C.accent : C.textMuted,
                border: value.skipReview ? `1px solid ${alpha(C.accent, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <FastForward size={11} />
              {t("skipReview")}
            </button>
            <button
              type="button"
              onClick={() => patch({ blockerToOperator: !value.blockerToOperator })}
              title={t("blockerToMeTitle")}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.blockerToOperator ? alpha(C.warning, 0.13) : "transparent",
                color: value.blockerToOperator ? C.warning : C.textMuted,
                border: value.blockerToOperator ? `1px solid ${alpha(C.warning, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <BellRing size={11} />
              {t("blockerToMe")}
            </button>
            <button
              type="button"
              onClick={() => patch({ requiresAuth: !value.requiresAuth })}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.requiresAuth ? alpha(C.warning, 0.13) : "transparent",
                color: value.requiresAuth ? C.warning : C.textMuted,
                border: value.requiresAuth ? `1px solid ${alpha(C.warning, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <KeyRound size={11} />
              {t("auth")}
            </button>
            <button
              type="button"
              onClick={() => patch({ reportBack: !value.reportBack })}
              className="flex items-center gap-1 px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
              style={{
                backgroundColor: value.reportBack ? alpha(C.online, 0.13) : "transparent",
                color: value.reportBack ? C.online : C.textMuted,
                border: value.reportBack ? `1px solid ${alpha(C.online, 0.4)}` : `1px solid ${C.border}`,
              }}
            >
              <MessageSquare size={11} />
              {t("reportBack")}
            </button>
          </div>

          {/* Auth details */}
          <AnimatePresence>
            {value.requiresAuth && (
              <motion.div
                initial={{ opacity: 0, height: 0 }}
                animate={{ opacity: 1, height: "auto" }}
                exit={{ opacity: 0, height: 0 }}
                transition={{ duration: 0.15 }}
                className="flex flex-col gap-2 overflow-hidden pl-2"
                style={{ borderLeft: `2px solid ${alpha(C.warning, 0.2)}` }}
              >
                <div className="flex items-center gap-3">
                  <button
                    type="button"
                    onClick={() => patch({ credentialMode: "vault" })}
                    className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer"
                    style={{
                      backgroundColor: value.credentialMode === "vault" ? alpha(C.warning, 0.13) : "transparent",
                      color: value.credentialMode === "vault" ? C.warning : C.textMuted,
                      border: `1px solid ${value.credentialMode === "vault" ? alpha(C.warning, 0.4) : C.border}`,
                    }}
                  >
                    {t("credFromVault")}
                  </button>
                  <button
                    type="button"
                    onClick={() => patch({ credentialMode: "inline" })}
                    className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer"
                    style={{
                      backgroundColor: value.credentialMode === "inline" ? alpha(C.warning, 0.13) : "transparent",
                      color: value.credentialMode === "inline" ? C.warning : C.textMuted,
                      border: `1px solid ${value.credentialMode === "inline" ? alpha(C.warning, 0.4) : C.border}`,
                    }}
                  >
                    {t("credInline")}
                  </button>
                </div>

                {value.credentialMode === "vault" && (
                  <select
                    aria-label={t("credSelectAria")}
                    value={value.credentialId ?? ""}
                    onChange={(e) => patch({ credentialId: e.target.value || null })}
                    className="text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
                    style={{
                      background: C.deep,
                      border: `1px solid ${value.credentialId ? alpha(C.warning, 0.4) : C.border}`,
                      color: value.credentialId ? C.warning : C.textMuted,
                    }}
                  >
                    <option value="">{t("credSelect")}</option>
                    {(vaultCredentials ?? []).map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name} ({c.credential_type})
                      </option>
                    ))}
                  </select>
                )}

                {value.credentialMode === "inline" && (
                  <textarea
                    aria-label={t("credInlineAria")}
                    value={value.inlineCredentials}
                    onChange={(e) => patch({ inlineCredentials: e.target.value })}
                    placeholder={t("credInlinePlaceholder")}
                    rows={2}
                    className="w-full text-[11px] px-3 py-2 rounded-xl outline-none resize-none font-mono"
                    style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                  />
                )}
              </motion.div>
            )}
          </AnimatePresence>

          {/* Report-Back details */}
          <AnimatePresence>
            {value.reportBack && (
              <motion.div
                initial={{ opacity: 0, height: 0 }}
                animate={{ opacity: 1, height: "auto" }}
                exit={{ opacity: 0, height: 0 }}
                transition={{ duration: 0.15 }}
                className="flex flex-col gap-2 overflow-hidden pl-2"
                style={{ borderLeft: `2px solid ${alpha(C.online, 0.2)}` }}
              >
                <div className="flex items-center gap-3">
                  <span className="text-[10px]" style={{ color: C.textMuted }}>{t("channel")}</span>
                  {["discord", "telegram"].map((ch) => (
                    <button
                      key={ch}
                      type="button"
                      onClick={() => patch({ reportChannel: ch })}
                      className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer"
                      style={{
                        backgroundColor: value.reportChannel === ch ? alpha(C.online, 0.13) : "transparent",
                        color: value.reportChannel === ch ? C.online : C.textMuted,
                        border: `1px solid ${value.reportChannel === ch ? alpha(C.online, 0.4) : C.border}`,
                      }}
                    >
                      {ch.charAt(0).toUpperCase() + ch.slice(1)}
                    </button>
                  ))}
                </div>
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-[10px]" style={{ color: C.textMuted }}>{t("format")}</span>
                  {REPORT_FORMATS.map((fmt) => (
                    <button
                      key={fmt}
                      type="button"
                      onClick={() => toggleReportFormat(fmt)}
                      className="px-2 py-0.5 text-[10px] font-mono rounded-md cursor-pointer"
                      style={{
                        backgroundColor: value.reportFormats.includes(fmt) ? alpha(C.online, 0.13) : "transparent",
                        color: value.reportFormats.includes(fmt) ? C.online : C.textMuted,
                        border: `1px solid ${value.reportFormats.includes(fmt) ? alpha(C.online, 0.4) : C.border}`,
                      }}
                    >
                      {t(`reportFormat.${fmt}`)}
                    </button>
                  ))}
                </div>
              </motion.div>
            )}
          </AnimatePresence>

          {/* Operator-Intake (collapsed sub-section) */}
          <div style={{ borderTop: `1px solid ${C.borderSubtle}`, paddingTop: "12px", marginTop: "4px" }}>
            <button
              type="button"
              onClick={toggleIntake}
              aria-expanded={intakeExpanded}
              aria-controls="operator-intake-panel"
              className="flex items-center gap-1.5 text-[10px] font-medium transition-colors cursor-pointer"
              style={{ color: intakeExpanded ? C.accent : C.textMuted }}
            >
              {intakeExpanded ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
              <ClipboardList size={11} />
              {t("intake")}
              {!intakeExpanded && (
                <span style={{ color: C.textMuted, fontWeight: 400 }}>
                  {t("intakeSummary")}
                </span>
              )}
            </button>

            <AnimatePresence>
              {intakeExpanded && (
                <motion.div
                  id="operator-intake-panel"
                  role="region"
                  aria-label={t("intakeAria")}
                  initial={{ opacity: 0, height: 0 }}
                  animate={{ opacity: 1, height: "auto" }}
                  exit={{ opacity: 0, height: 0 }}
                  transition={{ duration: 0.15 }}
                  className="flex flex-col gap-3 overflow-hidden pt-3"
                >
                  <div className="flex items-center gap-2">
                    <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>{t("requestKind")}:</span>
                    <select
                      aria-label={t("requestKind")}
                      value={value.requestKind}
                      onChange={(e) => patch({ requestKind: e.target.value })}
                      className="flex-1 text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
                      style={{
                        background: C.deep,
                        border: `1px solid ${value.requestKind ? alpha(C.accent, 0.4) : C.border}`,
                        color: value.requestKind ? C.accent : C.textMuted,
                      }}
                    >
                      {REQUEST_KIND_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>
                      ))}
                    </select>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="text-[10px] shrink-0 w-20" style={{ color: C.textMuted }}>{t("autonomy")}:</span>
                    <select
                      aria-label={t("autonomy")}
                      value={value.autonomyLevel}
                      onChange={(e) => patch({ autonomyLevel: e.target.value })}
                      className="flex-1 text-[11px] px-2.5 py-1.5 rounded-lg outline-none cursor-pointer"
                      style={{
                        background: C.deep,
                        border: `1px solid ${value.autonomyLevel ? alpha(C.accent, 0.4) : C.border}`,
                        color: value.autonomyLevel ? C.accent : C.textMuted,
                      }}
                    >
                      {AUTONOMY_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>{t(opt.labelKey)}</option>
                      ))}
                    </select>
                  </div>
                  <textarea
                    aria-label={t("desiredOutput")}
                  value={value.desiredOutput}
                    onChange={(e) => patch({ desiredOutput: e.target.value })}
                    placeholder={t("desiredOutputPlaceholder")}
                    rows={2}
                    className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none"
                    style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                  />
                  <textarea
                    aria-label={t("referenceNotes")}
                  value={value.referenceNotes}
                    onChange={(e) => patch({ referenceNotes: e.target.value })}
                    placeholder={t("referenceNotesPlaceholder")}
                    rows={2}
                    className="w-full text-[12px] outline-none px-3 py-2 rounded-xl resize-none"
                    style={{ border: `1px solid ${C.border}`, color: C.textPrimary, backgroundColor: C.deep }}
                  />
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[10px] shrink-0" style={{ color: C.textMuted }}>{t("publish")}</span>
                    <button
                      type="button"
                      onClick={() => patch({ publishAllowed: value.publishAllowed === true ? null : true })}
                      className="px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
                      style={{
                        backgroundColor: value.publishAllowed === true ? alpha(C.online, 0.13) : "transparent",
                        color: value.publishAllowed === true ? C.online : C.textMuted,
                        border: `1px solid ${value.publishAllowed === true ? alpha(C.online, 0.4) : C.border}`,
                      }}
                    >
                      {t("publishAllowed")}
                    </button>
                    <button
                      type="button"
                      onClick={() => patch({ publishAllowed: value.publishAllowed === false ? null : false })}
                      className="px-2.5 py-1 text-[11px] font-mono font-medium rounded-md transition-all cursor-pointer"
                      style={{
                        backgroundColor: value.publishAllowed === false ? alpha(C.warning, 0.13) : "transparent",
                        color: value.publishAllowed === false ? C.warning : C.textMuted,
                        border: `1px solid ${value.publishAllowed === false ? alpha(C.warning, 0.4) : C.border}`,
                      }}
                    >
                      {t("publishDraft")}
                    </button>
                    {value.publishAllowed === null && (
                      <span className="text-[10px]" style={{ color: C.textMuted }}>{t("publishAgentDecides")}</span>
                    )}
                  </div>
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        </div>
      )}

      {/* Schnell-Mode hint when structured fields are being asked for */}
      {mode === "schnell" && (value.acceptanceCriteria.trim() || value.scopeOut.trim() || value.riskNotes.trim()) && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className="flex items-center gap-1.5 text-[10px]"
          style={{ color: C.warning }}
        >
          <CircleAlert size={11} />
          {t("structuredHint")}
        </motion.div>
      )}
    </div>
  );
}
