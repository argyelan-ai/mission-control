"use client";

/**
 * Component page of Style A: `npm run dev`, then /ui-kit. The `.dev.tsx`
 * ending keeps it out of every production build (next.config.ts,
 * `pageExtensions`). All data here is made up; nothing talks to the backend.
 */

import { useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconBrain, IconCheck, IconFolder, IconPlayerStop, IconSearch, IconTrash } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { ChoiceGroup, Switch } from "@/components/foundation/Choice";
import { EffortSlider } from "@/components/foundation/EffortSlider";
import { Caption, Divider, IconTile, LiveDot, Meter, Ring, Skeleton, Spinner } from "@/components/foundation/Indicators";
import { Input } from "@/components/foundation/Input";
import { Dialog, Popover } from "@/components/foundation/Overlay";
import { TabPanel, Tabs } from "@/components/foundation/Tabs";
import { HarnessIcon, harnessLabel } from "@/components/shared/HarnessIcon";
import { useTheme } from "@/lib/theme";

const HARNESSES = ["claude", "omp", "hermes", "grok"];
const LEVELS = ["low", "medium", "high", "xhigh", "max"];

const SURFACES = [
  ["background", "bg-ui-background"],
  ["sidebar", "bg-ui-sidebar"],
  ["card", "bg-ui-card"],
  ["popover", "bg-ui-popover"],
  ["secondary", "bg-ui-secondary"],
  ["muted", "bg-ui-muted"],
] as const;
const INKS = [
  ["foreground", "text-ui-foreground"],
  ["muted-foreground", "text-ui-muted-foreground"],
  ["dim", "text-ui-dim"],
  ["ok", "text-ui-ok"],
  ["warn", "text-ui-warn"],
  ["destructive", "text-ui-destructive"],
] as const;

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-3">
      <h2 className="text-sm font-medium">{title}</h2>
      {children}
    </section>
  );
}

export default function UiKitPage() {
  const t = useTranslations("uiKit");
  const { resolved, setTheme } = useTheme();
  const [ask, setAsk] = useState("outside");
  const [reach, setReach] = useState("once");
  const [thinking, setThinking] = useState(true);
  const [flowing, setFlowing] = useState(false);
  const [level, setLevel] = useState("high");
  const [unreported, setUnreported] = useState<string>();
  const [harness, setHarness] = useState(HARNESSES[0]);
  const [tab, setTab] = useState("files");
  const [dialog, setDialog] = useState(false);

  const effort = <EffortSlider levels={LEVELS} value={level} onValueChange={setLevel} defaultLevel="medium" flowing={flowing} />;
  const reaches = ["once", "chat", "site"].map((value) => ({ value, title: t(`reach.${value}`) }));

  return (
    <main className="ui-scope min-h-dvh bg-ui-background px-4 py-6 md:px-8">
      <header className="flex items-center gap-3 pb-6">
        <h1 className="min-w-0 flex-1 text-xl font-semibold tracking-tight">{t("title")}</h1>
        <Button variant="outline" size="sm" onClick={() => setTheme(resolved === "dark" ? "light" : "dark")}>
          {t(resolved === "dark" ? "toLight" : "toDark")}
        </Button>
      </header>

      <div className="grid gap-8 md:grid-cols-2 xl:grid-cols-3">
        <div className="flex min-w-0 flex-col gap-8">
          <Block title={t("buttons")}>
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="primary">{t("allow")}</Button>
              <Button>{t("deny")}</Button>
              <Button variant="outline" size="sm">{t("summarise")}</Button>
              <Button variant="ghost" size="sm">{t("view")}</Button>
              <Button variant="ghost" size="icon" aria-label={t("search")}><IconSearch stroke={1.75} /></Button>
              <Button variant="ghost" size="icon-sm" aria-label={t("delete")}><IconTrash stroke={1.75} /></Button>
              <Button variant="destructive" size="sm">{t("delete")}</Button>
              <Button disabled><Spinner />{t("waiting")}</Button>
            </div>
          </Block>
          <Block title={t("field")}>
            <Input type="search" aria-label={t("findModel")} placeholder={t("findModel")} icon={<IconSearch stroke={1.75} />} />
          </Block>
          <Block title={t("ask")}>
            <ChoiceGroup
              label={t("ask")}
              value={ask}
              onValueChange={setAsk}
              items={["changes", "commands", "outside"].map((value) => ({ value, title: t(`level.${value}`), description: t(`levelHint.${value}`) }))}
            />
          </Block>
          <Block title={t("reachTitle")}>
            <ChoiceGroup layout="tiles" label={t("reachTitle")} value={reach} onValueChange={setReach} items={reaches} />
          </Block>
        </div>

        <div className="flex min-w-0 flex-col gap-8">
          <Block title={t("tabs")}>
            <Tabs label={t("program")} value={harness} onValueChange={setHarness} items={HARNESSES.map((h) => ({ value: h, label: harnessLabel(h), icon: <HarnessIcon harness={h} size={15} /> }))} />
            <Tabs variant="line" label={t("panel")} value={tab} onValueChange={setTab} items={["files", "consoles", "chat"].map((value) => ({ value, label: t(`tab.${value}`) }))}>
              <TabPanel value={tab} className="pt-3 text-sm text-ui-muted-foreground">{t(`tab.${tab}`)}</TabPanel>
            </Tabs>
          </Block>
          <Block title={t("switches")}>
            <div className="rounded-lg hairline">
              <div className="flex min-h-11 items-center gap-3 hairline-b px-3 text-sm">
                <span className="flex-1">{t("showThinking")}</span>
                <Switch label={t("showThinking")} checked={thinking} onCheckedChange={setThinking} />
              </div>
              <div className="flex min-h-11 items-center gap-3 px-3 text-sm">
                <span className="flex-1">{t("flowing")}</span>
                <Switch label={t("flowing")} checked={flowing} onCheckedChange={setFlowing} />
              </div>
            </div>
          </Block>
          <Block title={t("effort")}>{effort}</Block>
          <Block title={t("effortUnknown")}>
            <EffortSlider levels={LEVELS} value={unreported} onValueChange={setUnreported} defaultLevel="medium" />
          </Block>
          <Block title={t("overlays")}>
            <div className="flex flex-wrap gap-2">
              <Popover title={t("effort")} side="bottom" trigger={<Button variant="outline">{t("openPopover")}</Button>}>{effort}</Popover>
              <Dialog title={t("reachTitle")} open={dialog} onOpenChange={setDialog} trigger={<Button variant="outline">{t("openDialog")}</Button>}>
                <ChoiceGroup label={t("reachTitle")} value={reach} onValueChange={setReach} items={reaches} />
                <div className="mt-4 grid grid-cols-2 gap-2">
                  <Button onClick={() => setDialog(false)}>{t("deny")}</Button>
                  <Button variant="primary" onClick={() => setDialog(false)}>{t("allow")}</Button>
                </div>
              </Dialog>
            </div>
          </Block>
        </div>

        <div className="flex min-w-0 flex-col gap-8">
          <Block title={t("signs")}>
            <div className="flex flex-col gap-3 text-sm">
              <div className="flex items-center gap-3">
                {HARNESSES.map((h) => <IconTile key={h}><HarnessIcon harness={h} size={15} /></IconTile>)}
              </div>
              <div className="flex items-center gap-2 text-ui-muted-foreground"><LiveDot />{t("working")}<Spinner className="ml-3" />{t("waiting")}</div>
              <div className="flex items-center gap-2 text-xs text-ui-muted-foreground tabular-nums"><Ring pct={23} />23 %</div>
              <Caption>{t("used")}</Caption>
              <Meter pct={38} label={t("used")} />
              <Divider>{t("used")}</Divider>
              <Skeleton className="h-4 w-2/3" />
              <div className="flex items-center gap-3 text-ui-muted-foreground">
                {[IconBrain, IconFolder, IconCheck, IconPlayerStop].map((Icon, i) => <Icon key={i} aria-hidden className="size-4" stroke={1.75} />)}
              </div>
            </div>
          </Block>
          <Block title={t("type")}>
            <div className="flex flex-col gap-1">
              {(["text-xl font-semibold tracking-tight", "text-base", "text-sm", "text-xs", "font-mono text-xs"] as const).map((c) => <p key={c} className={c}>{t("sample")}</p>)}
            </div>
          </Block>
          <Block title={t("colours")}>
            <div className="grid grid-cols-2 gap-2">
              {SURFACES.map(([name, bg]) => (
                <div key={name} className={`rounded-lg hairline p-3 ${bg}`}>
                  <div className="font-mono text-xs">{name}</div>
                  <div className="mt-2 flex flex-wrap gap-2 text-xs font-medium">
                    {INKS.map(([ink, c]) => <span key={ink} title={ink} className={c}>Aa</span>)}
                  </div>
                </div>
              ))}
            </div>
          </Block>
        </div>
      </div>
    </main>
  );
}
