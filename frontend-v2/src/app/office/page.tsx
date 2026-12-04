"use client";

import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";

function OfficeLoading() {
  const t = useTranslations("common");
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        height: "100dvh", // 100vh is too tall on iOS (MOBILE-SPEC M3)
        background: C.bgBase,
        color: C.textMuted,
        fontSize: 14,
      }}
    >
      {t("loading")}
    </div>
  );
}

const OfficeView = dynamic(() => import("@/components/pages/OfficeView"), {
  ssr: false,
  loading: () => <OfficeLoading />,
});

export default function OfficePage() {
  return <OfficeView />;
}
