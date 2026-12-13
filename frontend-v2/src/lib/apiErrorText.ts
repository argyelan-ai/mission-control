/**
 * Refused requests in the operator's language.
 *
 * `lib/api.ts` throws `Error("API <status>: <body>")`, and many error paths
 * show that message as it is — alone, or behind a translated prefix such as
 * "Update failed: {message}". For a 403 the body is the backend's English
 * detail ("Requires admin role or higher"), so a German screen read half
 * English. The raw "API 403: …" part is replaced by `common.forbidden`; a
 * translated prefix in front of it stays. Other statuses are left as they are.
 */
import { useTranslations } from "next-intl";

const API_403 = /API 403:[\s\S]*$/;

/** The message with a raw "API 403: …" tail replaced by `forbidden`. */
export function wordApiError(message: string, forbidden: string): string {
  return API_403.test(message) ? message.replace(API_403, forbidden) : message;
}

/** True when an error (or its message) is a refused request (HTTP 403). */
export function isForbiddenError(err: unknown): boolean {
  const msg = err instanceof Error ? err.message : typeof err === "string" ? err : "";
  return API_403.test(msg);
}

/** `(message) => text` in the viewer's language (see `wordApiError`). */
export function useApiErrorText(): (message: string) => string {
  const t = useTranslations("common");
  return (message) => (API_403.test(message) ? wordApiError(message, t("forbidden")) : message);
}
