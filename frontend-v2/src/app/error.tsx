"use client";

/** A page that broke while it was drawn. The menu stays, the words are the
 *  UI's, and there are two ways on; without this file the framework shows a
 *  white English page. */
import { useEffect } from "react";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { NotFoundState } from "@/components/shared/NotFoundState";
import { Button } from "@/components/foundation/Button";

export default function PageError({ error, reset }: { error: Error; reset: () => void }) {
  const t = useTranslations("errorPage");
  useEffect(() => console.error(error), [error]);
  return (
    <AppShell>
      <NotFoundState title={t("title")} hint={t("hint")} backHref="/" backLabel={t("home")} />
      <div className="ui-scope flex justify-center pb-16">
        <Button variant="outline" onClick={reset}>{t("again")}</Button>
      </div>
    </AppShell>
  );
}
