/**
 * Copy text to the clipboard. The Clipboard API where it exists (HTTPS, the
 * phone URL); a hidden textarea where it does not (plain-HTTP LAN access).
 * Resolves to whether the copy worked — never throws, so a caller can say
 * "Copied" or "Copy not available" instead of failing silently.
 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through to the legacy path */
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand?.("copy") ?? false;
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}
