"use client";

/** A page that broke while it was drawn. The menu stays, the words are the
 *  UI's, and there are two ways on: loading it again comes first, because it
 *  keeps the place. Without this file the framework shows a white English page. */
import { useEffect } from "react";
import Link from "next/link";
import { CHATS_HREF } from "@/lib/appStart";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { Button } from "@/components/foundation/Button";

export default function PageError({ error, reset }: { error: Error; reset: () => void }) {
  const t = useTranslations("errorPage");
  useEffect(() => console.error(error), [error]);
  return (
    <AppShell>
      <div data-region="page-error" className="ui-scope flex h-full flex-col items-center justify-center gap-3 px-4 py-16 text-center">
        <h1 className="text-sm font-medium">{t("title")}</h1>
        <p className="text-sm text-ui-muted-foreground">{t("hint")}</p>
        <div className="flex flex-wrap items-center justify-center gap-2 pt-1">
          <Button variant="primary" onClick={reset}>{t("again")}</Button>
          <Link href={CHATS_HREF} className="inline-flex h-9 items-center rounded-md hairline bg-ui-background px-3 text-sm font-medium hover:bg-ui-muted touch:min-h-11">{t("home")}</Link>
        </div>
      </div>
    </AppShell>
  );
}
