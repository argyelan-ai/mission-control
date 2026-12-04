/**
 * typeLabel — human label for a `runtime_type` value.
 *
 * Extracted from the now-removed SlotStage.tsx (PR 6 "Schliff", v1 retired):
 * `Stage.tsx`, `page.tsx`'s RuntimeRegister and `RuntimeDetailPanel` all need
 * the same list, and the label text must not drift between them. Product
 * names stay as they are; the types described in words ("SSH process",
 * "OpenAI-compatible", …) come from the catalog (`runtimes.typeWords`) so a
 * German screen does not show them in English.
 */
import { useTranslations } from "next-intl";

const TYPE_LABELS: Record<string, string> = {
  vllm_docker: "vLLM Docker", lmstudio: "LM Studio", unsloth: "Unsloth",
  flask_wol: "Wake-on-LAN box", openai_compatible: "OpenAI-compatible",
  cloud: "Cloud API", hermes: "Hermes", grok: "Grok", kimi: "Kimi",
  omp: "OMP", llamacpp_docker: "llama.cpp", ssh_process: "SSH process",
};

/** English label, for places without a translator. */
export function typeLabel(t: string): string {
  return TYPE_LABELS[t] ?? t;
}

/** Label in the UI language: catalog words where the type is described in words, else the name. */
export function useTypeLabel(): (type: string) => string {
  const t = useTranslations("runtimes.typeWords");
  return (type) => (t.has(type) ? t(type) : typeLabel(type));
}
