"use client";
import { useState, useMemo } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { Save, Undo2, Loader2, Check, Zap } from "lucide-react";
import { api } from "@/lib/api";
import type { Agent } from "@/lib/types";
import { notify } from "@/lib/notify";
import { C, alpha } from "@/lib/colors";

/**
 * SkillMatrix — switch custom skills on/off per agent.
 *
 * Analogous to PluginMatrix, but for the retired gateway's custom skills directory.
 * Controls agents.cli_skills (null=all, []=none, ["x"]=allowlist).
 */

interface SkillAssignment {
  [agentId: string]: Set<string>;
}

export function SkillMatrix() {
  const t = useTranslations("skills.skillMatrix");
  const qc = useQueryClient();
  const [dirty, setDirty] = useState<SkillAssignment>({});
  const [saving, setSaving] = useState(false);

  const { data: skillsData, isLoading: skillsLoading } = useQuery({
    queryKey: ["custom-skills"],
    queryFn: () => api.plugins.listCustomSkills(),
    staleTime: 60_000,
  });

  const { data: agentsData, isLoading: agentsLoading } = useQuery({
    queryKey: ["agents-all"],
    queryFn: () => api.agents.list(undefined, true),
    staleTime: 60_000,
  });

  const skills = skillsData?.skills ?? [];
  const agents: Agent[] = (agentsData ?? []).filter(
    (a: Agent) => a.agent_runtime === "cli-bridge"
  );

  // Initial assignment from the DB: cli_skills null = all, [] = none, [...] = only these
  const initial = useMemo(() => {
    const map: SkillAssignment = {};
    for (const agent of agents) {
      if (agent.cli_skills === null || agent.cli_skills === undefined) {
        // null = alle Skills
        map[agent.id] = new Set(skills.map((s) => s.name));
      } else {
        map[agent.id] = new Set(agent.cli_skills as string[]);
      }
    }
    return map;
  }, [agents, skills]);

  // Merged state: initial + dirty overrides
  function getState(agentId: string): Set<string> {
    return dirty[agentId] ?? initial[agentId] ?? new Set();
  }

  function toggle(agentId: string, skillName: string) {
    const current = new Set(getState(agentId));
    if (current.has(skillName)) current.delete(skillName);
    else current.add(skillName);
    setDirty((prev) => ({ ...prev, [agentId]: current }));
  }

  function toggleAll(agentId: string) {
    const current = getState(agentId);
    const allEnabled = skills.every((s) => current.has(s.name));
    const next = allEnabled ? new Set<string>() : new Set(skills.map((s) => s.name));
    setDirty((prev) => ({ ...prev, [agentId]: next }));
  }

  const hasDirty = Object.keys(dirty).length > 0;

  const saveMutation = useMutation({
    mutationFn: async () => {
      const promises = Object.entries(dirty).map(([agentId, enabledSkills]) => {
        const allEnabled = skills.length > 0 && enabledSkills.size === skills.length;
        return api.skills.setAgentSkills(agentId, {
          cli_skills: allEnabled ? null : Array.from(enabledSkills),
          update_cli_skills: true,
        });
      });
      return Promise.all(promises);
    },
    onSuccess: () => {
      setDirty({});
      qc.invalidateQueries({ queryKey: ["agents-all"] });
      notify.success(t("saved"));
    },
    onError: () => notify.error(t("saveFailed")),
  });

  function handleSave() {
    setSaving(true);
    saveMutation.mutate(undefined, { onSettled: () => setSaving(false) });
  }

  if (skillsLoading || agentsLoading) {
    return (
      <div className="flex items-center gap-2 text-xs py-8" style={{ color: "var(--color-text-muted)" }}>
        <Loader2 size={12} className="animate-spin" /> {t("loading")}
      </div>
    );
  }

  if (skills.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center py-12 gap-2">
        <Zap size={24} style={{ color: "var(--color-text-muted)" }} />
        <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>{t("noSkills")}</p>
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {t("skillsLiveIn")} <code style={{ color: C.info }}>~/.openclaw/skills/</code>
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <Zap size={14} style={{ color: C.accent }} />
          <span className="text-sm font-medium" style={{ color: "var(--color-text-primary)" }}>
            {t("customSkillsCount", { count: skills.length })}
          </span>
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            ~/.openclaw/skills/
          </span>
        </div>

        {hasDirty && (
          <div className="flex items-center gap-2">
            <button
              onClick={() => setDirty({})}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs cursor-pointer"
              style={{ color: "var(--color-text-muted)" }}
            >
              <Undo2 size={11} /> {t("reset")}
            </button>
            <button
              onClick={handleSave}
              disabled={saving}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium cursor-pointer"
              style={{
                background: alpha(C.accent, 0.15),
                border: `1px solid ${alpha(C.accent, 0.3)}`,
                color: C.accentHover,
              }}
            >
              {saving ? <Loader2 size={11} className="animate-spin" /> : <Save size={11} />}
              {t("save")}
            </button>
          </div>
        )}
      </div>

      {/* Matrix — Mobile: horizontal scroll with sticky first column (M11/M17) */}
      <div
        className="rounded-xl overflow-x-auto"
        style={{ border: "1px solid var(--color-border)", overscrollBehaviorX: "contain" } as React.CSSProperties}
        tabIndex={0}
        role="region"
        aria-label={t("tableAria")}
      >
        <table className="w-full text-xs">
          <thead>
            <tr style={{ background: "var(--color-bg-surface)" }}>
              {/* Sticky "Skill" header — opaque bg prevents row content bleed-through */}
              <th
                className="sticky left-0 z-10 text-left px-3 py-2.5 font-semibold"
                style={{ color: "var(--color-text-muted)", minWidth: 180, backgroundColor: C.bgElevated }}
              >
                {t("skillCol")}
              </th>
              {agents.map((agent) => {
                const state = getState(agent.id);
                const allEnabled = skills.every((s) => state.has(s.name));
                return (
                  <th key={agent.id} className="px-2 py-2.5 text-center font-medium" style={{ color: "var(--color-text-secondary)", minWidth: 80 }}>
                    <button
                      onClick={() => toggleAll(agent.id)}
                      className="cursor-pointer hover:underline"
                      title={allEnabled ? t("disableAll") : t("enableAll")}
                    >
                      {agent.name}
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {skills.map((skill, i) => (
              <tr
                key={skill.name}
                style={{
                  borderTop: i > 0 ? "1px solid var(--color-border-subtle)" : "none",
                  background: i % 2 === 0 ? "transparent" : "var(--color-bg-surface)",
                }}
              >
                {/* Sticky Skill name cell — opaque bg required (M11: no alpha, content must not bleed through) */}
                <td className="sticky left-0 z-10 px-3 py-2" style={{ color: "var(--color-text-primary)", backgroundColor: C.bgElevated }}>
                  <div className="font-medium">{skill.name}</div>
                  {skill.description && (
                    <div className="text-[10px] mt-0.5 truncate max-w-[200px]" style={{ color: "var(--color-text-muted)" }}>
                      {skill.description}
                    </div>
                  )}
                </td>
                {agents.map((agent) => {
                  const enabled = getState(agent.id).has(skill.name);
                  const wasChanged = dirty[agent.id] !== undefined;
                  const wasEnabled = (initial[agent.id] ?? new Set()).has(skill.name);
                  const changed = wasChanged && enabled !== wasEnabled;

                  return (
                    <td key={agent.id} className="px-2 py-2 text-center">
                      <button
                        onClick={() => toggle(agent.id, skill.name)}
                        className="w-5 h-5 rounded-sm flex items-center justify-center cursor-pointer transition-colors mx-auto"
                        style={{
                          background: enabled ? alpha(C.accent, 0.2) : "var(--color-bg-hover)",
                          border: changed
                            ? `2px solid ${C.warning}`
                            : enabled
                              ? `1px solid ${alpha(C.accent, 0.4)}`
                              : "1px solid var(--color-border)",
                        }}
                      >
                        {enabled && <Check size={11} style={{ color: C.accentHover }} />}
                      </button>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
