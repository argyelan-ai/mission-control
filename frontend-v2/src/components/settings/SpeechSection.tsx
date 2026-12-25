"use client";

/**
 * Settings › Speech — dictation in the chat. The recognisers come from the
 * server's register (where each runs: at home or in the cloud); the choice,
 * the language and smoothing are stored per device (lib/speechPrefs.ts). The
 * status of the chosen recogniser is asked only while this section is open; a
 * cloud recogniser is never called for it (it only says whether a key exists).
 */
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { fetchDictationStatus, fetchRecognisers, type Recogniser } from "@/components/conversation/dictationPlatform";
import { ChoiceGroup, Switch } from "@/components/foundation/Choice";
import { updateSpeechPrefs, useSpeechPrefs, type SpeechLanguage } from "@/lib/speechPrefs";
import type { SectionBodyProps } from "./sectionBodies";

const LANGUAGES: readonly SpeechLanguage[] = ["auto", "de", "en"];
const isLanguage = (value: string): value is SpeechLanguage => (LANGUAGES as readonly string[]).includes(value);

/** Words for a recogniser the catalog knows; any other shows its name. */
function useRecogniserWords() {
  const t = useTranslations("speech");
  return (r: Recogniser) => ({
    title: t.has(`recogniser.${r.name}.title`) ? t(`recogniser.${r.name}.title`) : r.name,
    hint: t.has(`recogniser.${r.name}.hint`) ? t(`recogniser.${r.name}.hint`) : t(r.where === "cloud" ? "recogniser.cloudHint" : "recogniser.homeHint"),
  });
}

export function SpeechSection(_props: SectionBodyProps) {
  const t = useTranslations("speech");
  const words = useRecogniserWords();
  const prefs = useSpeechPrefs();
  const list = useQuery({
    queryKey: ["dictation-recognisers"],
    queryFn: ({ signal }) => fetchRecognisers(signal),
    retry: false,
    staleTime: 5 * 60_000,
  });
  const chosen = prefs.recogniser ?? list.data?.default ?? null;
  const status = useQuery({
    queryKey: ["dictation-status", chosen],
    queryFn: ({ signal }) => fetchDictationStatus(signal, chosen),
    enabled: list.isSuccess,
    retry: false,
    staleTime: 30_000,
  });
  const state = list.isError || status.isError ? "unreachable" : status.data ? (status.data.available ? "running" : "off") : null;
  const reason = status.data && !status.data.available && status.data.reason && t.has(`reason.${status.data.reason}`) ? t(`reason.${status.data.reason}`) : null;
  // At home first, then the cloud.
  const recognisers = [...(list.data?.providers ?? [])].sort((a, b) => (a.where === b.where ? 0 : a.where === "home" ? -1 : 1));

  return (
    <div className="ui-scope" data-region="settings-speech" data-testid="settings-speech">
      <div className="mb-6">
        <h2 className="text-base font-semibold">{t("title")}</h2>
        <p className="mt-1 text-sm text-ui-muted-foreground">{t("lead")}</p>
      </div>
      <div className="rounded-xl bg-ui-card hairline p-6">
        <div className="flex min-h-12 items-center gap-3">
          <h3 className="min-w-0 flex-1 text-sm font-medium">{t("dictation")}</h3>
          {state && (
            <span data-testid="speech-state" className="text-sm text-ui-muted-foreground">
              {t(`state.${state}`)}
            </span>
          )}
        </div>
        {recognisers.length > 0 && chosen ? (
          <div className="mt-2">
            <ChoiceGroup
              label={t("dictation")}
              value={chosen}
              onValueChange={(next) => {
                if (recognisers.some((r) => r.name === next)) updateSpeechPrefs({ recogniser: next });
              }}
              items={recognisers.map((r) => ({ value: r.name, title: words(r).title, description: words(r).hint }))}
            />
          </div>
        ) : null}
        {reason ? (
          <p data-testid="speech-reason" className="mt-2 text-xs text-ui-warn">
            {reason}
          </p>
        ) : null}
        <div className="mt-4">
          <div className="mb-1 text-sm font-medium">{t("spokenLanguage")}</div>
          <ChoiceGroup
            label={t("spokenLanguage")}
            value={prefs.language}
            onValueChange={(next) => {
              if (isLanguage(next)) updateSpeechPrefs({ language: next });
            }}
            items={LANGUAGES.map((value) => ({ value, title: t(`language.${value}`) }))}
          />
        </div>
        <div className="mt-4 flex min-h-12 items-center gap-3">
          <div className="min-w-0 flex-1">
            <span id="settings-speech-smooth-label" className="block text-sm font-medium">
              {t("smooth")}
            </span>
            <span id="settings-speech-smooth-hint" className="block text-xs text-ui-muted-foreground">
              {t("smoothHint")}
              {prefs.language !== "de" ? <> {t("smoothGermanOnly")}</> : null}
            </span>
          </div>
          <Switch
            checked={prefs.smooth}
            onCheckedChange={(next) => updateSpeechPrefs({ smooth: next })}
            label={t("smooth")}
            describedBy="settings-speech-smooth-hint"
          />
        </div>
      </div>
    </div>
  );
}
