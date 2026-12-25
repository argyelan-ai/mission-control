import { redirect } from "next/navigation";
import { CHATS_HREF } from "@/lib/appStart";

/**
 * The start (ADR-102 principle 1, amended 24.12.2026): the app opens on the
 * chat list, or on the page this device left less than 30 minutes ago. The
 * middleware (src/middleware.ts) answers `/` before this page is reached;
 * this redirect only stands behind it. The dashboard that used to live here
 * moved to /home (Settings › More).
 */
export default function Page() {
  redirect(CHATS_HREF);
}
