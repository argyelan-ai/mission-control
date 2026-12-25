import type { Metadata, Viewport } from "next";
import { NextIntlClientProvider } from "next-intl";
import { getLocale, getMessages } from "next-intl/server";
import "@/styles/globals.css";
import { Providers } from "./providers";
import { THEME_COLOR, THEME_INIT_SCRIPT } from "@/lib/themeScript";
import { LOCALE_INIT_SCRIPT } from "@/lib/localeScript";
import { SCROLLBAR_INIT_SCRIPT } from "@/lib/scrollbarScript";
import { privateFont } from "@/lib/privateFont";
import { LocaleSync } from "@/i18n/LocaleSync";

export const metadata: Metadata = {
  title: process.env.NEXT_PUBLIC_BRAND || "Argyelan",
  description: "A phone remote for coding agents on your own models.",
  manifest: "/manifest.webmanifest",
  appleWebApp: {
    capable: true,
    // Not "black-translucent": with it iOS 26+ always blurs the status bar and
    // the head of the page (styles: .status-edge). iOS reads this when the
    // icon is added; an app installed before keeps the old way.
    statusBarStyle: "default",
    title: process.env.NEXT_PUBLIC_BRAND || "Argyelan",
  },
};

export const viewport: Viewport = {
  // Dark = default (ADR-087). lib/theme.ts rewrites it when light is active.
  themeColor: THEME_COLOR.dark,
  viewportFit: "cover",
  width: "device-width",
  initialScale: 1,
  // No maximumScale — pinch-zoom must stay enabled (WCAG 1.4.4 Resize Text).
};

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // UI locale from the NEXT_LOCALE cookie (src/i18n/request.ts). The old
  // hardcoded lang="de" predates i18n and was wrong for the English UI.
  const locale = await getLocale();
  const messages = await getMessages();
  const textFont = privateFont();
  return (
    <html
      lang={locale}
      suppressHydrationWarning
    >
      <head>
        {/* Theme before first paint (ADR-087): MUST stay the first child of
            <head> — it sets data-theme from the stored choice so a light user
            never sees a dark flash. Dark is the default without it. */}
        <script dangerouslySetInnerHTML={{ __html: THEME_INIT_SCRIPT }} />
        {/* No NEXT_LOCALE cookie: restore the user's language before first
            paint (lib/localeScript.ts) — no English flash for a German user. */}
        <script dangerouslySetInnerHTML={{ __html: LOCALE_INIT_SCRIPT }} />
        {/* Classic (space-taking) scrollbars? Then globals.css draws the thin
            quiet ones; overlay bars stay native (lib/scrollbarScript.ts). */}
        <script dangerouslySetInnerHTML={{ __html: SCROLLBAR_INIT_SCRIPT }} />
        <meta name="apple-mobile-web-app-capable" content="yes" />
        <link rel="icon" href="/favicon.ico" sizes="any" />
        {/* Preload the text font of the first paint: General Sans where this
            installation brings its files, else Geist (lib/privateFont.ts). */}
        {textFont.preload.map((href) => (
          <link key={href} rel="preload" href={href} as="font" type="font/woff2" crossOrigin="anonymous" />
        ))}
        {textFont.css ? <style dangerouslySetInnerHTML={{ __html: textFont.css }} /> : null}
      </head>
      <body className="font-sans antialiased bg-[var(--color-bg-deep)] text-[var(--color-text-primary)] min-h-[100dvh] overflow-x-hidden">
        <NextIntlClientProvider locale={locale} messages={messages}>
          <LocaleSync />
          <Providers>{children}</Providers>
        </NextIntlClientProvider>
      </body>
    </html>
  );
}
