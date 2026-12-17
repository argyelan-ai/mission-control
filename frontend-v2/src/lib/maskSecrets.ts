/**
 * Masks secrets in text the chat shows from a tool call (its command, its
 * input, its output). The shapes follow the backend's shared masker
 * (`backend/app/services/heads/redact.py` `mask_text` / `mask_tree`, plus
 * `app/log_redaction.py`) so a secret that the backend would hide in a head
 * transcript is hidden in an agent chat row too. A few shapes a shell command
 * carries are added here (`-p '…'` for ssh/mysql, `mysql -pSECRET`,
 * `sshpass -p …`).
 *
 * Display only: the value is replaced by `MASK` with no way to reveal it.
 * Erring towards masking ordinary text that looks like `token: value` is
 * accepted (a missed real secret costs more); plain prose, ports
 * (`ssh -p 22`), commit hashes and URLs without a password stay readable.
 */

export const MASK = "••••";

/** Tokens that stand bare in a transcript (no `key=` to anchor on). */
const BARE_TOKENS = new RegExp(
  String.raw`\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}` +
    String.raw`|hf_[A-Za-z0-9]{30,}|eyJ[\w-]+\.[\w-]+\.[\w-]+` +
    String.raw`|xox[abprs]-[A-Za-z0-9-]{10,}|[rsp]k_(?:live|test)_[A-Za-z0-9]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}` +
    String.raw`|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{36}` +
    String.raw`|gsk_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}|whsec_[A-Za-z0-9+/=]{16,}|tskey-[a-z]+-[A-Za-z0-9-]{10,}` +
    String.raw`|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|do[pro]_v1_[a-f0-9]{32,}|AGE-SECRET-KEY-1[0-9A-Z]{20,})\b` +
    String.raw`|hooks\.slack\.com/services/[A-Za-z0-9/]{20,}` +
    // An MC agent token: 64 hex characters (a 40-char commit stays readable).
    String.raw`|(?<![\w:])[A-Fa-f0-9]{64}(?!\w)`,
  "g",
);

const PRIVATE_KEY_BLOCK =
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----(?:[\s\S]{0,16000}?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|(?:\r?\n[A-Za-z0-9+/=]{8,100})*)/g;

/** Each rule keeps its first group (the key, the separator) and masks the rest. */
const KEEP_PREFIX: RegExp[] = [
  // `Cookie: …` / `Set-Cookie: …` — the whole header value.
  /(\b(?:Set-)?Cookie:\s*)[^\n]+/gi,
  // `Authorization: Bearer|Basic|Token <value>`.
  /(\bAuthorization:\s*(?:Bearer|Basic|Token)\s+)[^\s"']+/gi,
  // A bare `Bearer <value>` (curl -H, a logged header).
  /(\bBearer\s+)[A-Za-z0-9._~+/=-]{8,}/g,
  // `x-api-key: …`.
  /(\bx-api-key:\s*)[^\s"']+/gi,
  // Env-style / config assignment: `OPENAI_API_KEY=…`, `token: …`, `PASSWORD=…`.
  /(\b(?:[A-Za-z][A-Za-z0-9_]*)?(?:api_key|secret_access_key|token|secret|password|passwd)\s*[=:]\s*)(?!["'])[^\s"'&]+/gi,
  // Query parameter: `?api_key=…&`, `key=…`.
  /(\b(?:access_token|refresh_token|api_key|apikey|key|ticket)=)[^&\s"'<]+/gi,
  // CLI flag: `--api-key xxx`, `--token=xxx`, `--password 'x'`.
  /(--(?:api[_-]?key|token|secret|password)(?:=|\s+))(?:'[^']*'|"[^"]*"|\S+)/gi,
  // A quoted value after `-p` (ssh/sshpass/mysql): `-p 'x'`, `-p"x"`.
  /((?:^|\s)-p\s*)(?:'[^']*'|"[^"]*")/g,
  // `sshpass -p secret` (unquoted).
  /(\bsshpass\s+(?:-\w+\s+)*?-p\s*)(?!['"])\S+/g,
  // `mysql -pSECRET` (no space: the password; `-p` alone prompts).
  /(\b(?:mysql|mariadb|mysqldump|mysqladmin)\b[^\n|;&]*?\s-p)(?!['"])(?=\S)[^\s]+/g,
  // `scheme://user:pass@host` — only the password half (never past a `/`).
  /(:\/\/[^/\s:@]+:)[^/@\s]+(?=@)/g,
  // Telegram bot token in a path.
  /(\/bot)\d+:[A-Za-z0-9_-]+/g,
];

/** A quoted value of a secret-shaped key: `"api_key": "…"`, `'password': '…'`. */
const QUOTED_KEY_SECRET =
  /((["'])[A-Za-z_-]*(?:api[_-]?key|token|secret|password|passwd)[A-Za-z_-]*\2\s*:\s*)(["'])(?:(?!\3).)*\3/gi;

/** Same idea, with the value quoted after `=`: `PASSWORD='x'`, `token="x"`. */
const QUOTED_ASSIGN_SECRET =
  /(\b(?:[A-Za-z][A-Za-z0-9_]*)?(?:api_key|secret_access_key|token|secret|password|passwd)\s*=\s*)(["'])(?:(?!\2).)*\2/gi;

export function maskSecrets(text: string): string {
  if (!text) return text;
  let out = text.replace(PRIVATE_KEY_BLOCK, MASK);
  out = out.replace(QUOTED_KEY_SECRET, (_m, prefix: string, _k: string, q: string) => `${prefix}${q}${MASK}${q}`);
  out = out.replace(QUOTED_ASSIGN_SECRET, (_m, prefix: string, q: string) => `${prefix}${q}${MASK}${q}`);
  for (const re of KEEP_PREFIX) {
    out = out.replace(re, (m: string, prefix: string) => (m.endsWith(MASK) ? m : `${prefix}${MASK}`));
  }
  out = out.replace(BARE_TOKENS, MASK);
  return out;
}

/** A key whose name alone marks its string value as secret (backend `mask_tree`). */
const SECRET_KEY_NAME = /api[_-]?key|token|secret|password|passwd|authorization|cookie|credential/i;

/** `maskSecrets` over a JSON-like value: a secret-named key's string value is
 *  replaced whole; every other string goes through the text shapes. */
export function maskTree(value: unknown): unknown {
  if (typeof value === "string") return maskSecrets(value);
  if (Array.isArray(value)) return value.map(maskTree);
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = typeof v === "string" && SECRET_KEY_NAME.test(k) ? MASK : maskTree(v);
    }
    return out;
  }
  return value;
}
