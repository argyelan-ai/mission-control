/**
 * Agent roles in the viewer's language.
 *
 * `Agent.role` (and a spawn request's `role`) holds a code from the backend's
 * `AgentRole` enum (`backend/app/scopes.py`: lead, developer, researcher, …).
 * The words live in the catalogs under `agentRole.<code>`, so a German screen
 * never shows "(researcher)". The column is not strictly validated on every
 * write path (`normalize_agent_role` in the backend), so the code is matched
 * case- and space-insensitively; a value that is no known code is free text
 * someone typed (wizard role field, an agent's spawn request) and is shown as
 * written, like a name.
 *
 * `backend/tests/test_agent_role_labels.py` keeps the catalog keys in step
 * with the enum.
 */
import { useTranslations } from "next-intl";

/** `(role) => label`: the catalog word for a known role code, else the text as written. */
export function useAgentRoleLabel(): (role: string | null | undefined) => string {
  const t = useTranslations("agentRole");
  return (role) => {
    const raw = (role ?? "").trim();
    const code = raw.toLowerCase();
    return code && t.has(code) ? t(code) : raw;
  };
}
