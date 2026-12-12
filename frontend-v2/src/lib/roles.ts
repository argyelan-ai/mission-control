/**
 * User roles as the backend knows them (`backend/app/auth.py`
 * `ROLE_HIERARCHY`). One place for every "may this user see this control"
 * check in the UI, so role levels are not re-listed per component.
 *
 * Display only: the backend `require_role` dependency is the real gate. A
 * missing or unknown role therefore fails open here (the control stays
 * visible and the backend answers 403 if it disagrees), so a new backend role
 * never hides controls from someone who is allowed to use them.
 */
export const ROLE_LEVEL = { viewer: 1, operator: 2, admin: 3 } as const;

export type UserRole = keyof typeof ROLE_LEVEL;

export function isKnownRole(role: string | null | undefined): role is UserRole {
  return typeof role === "string" && Object.prototype.hasOwnProperty.call(ROLE_LEVEL, role);
}

/** True when a control that needs `minimum` should be shown to `role`. */
export function mayShowAction(role: string | null | undefined, minimum: UserRole): boolean {
  if (!isKnownRole(role)) return true;
  return ROLE_LEVEL[role] >= ROLE_LEVEL[minimum];
}
