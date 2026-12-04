"use client";

import { useState, useMemo } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { useTranslations } from "next-intl";
import { Sparkles, Send, AlertCircle } from "lucide-react";
import { C, STATUS_TEXT, alpha } from "@/lib/colors";

/**
 * 4-field form for reflection comments (Phase G, 2026-04-12).
 *
 * Fields:
 * 1. What was done
 * 2. What worked
 * 3. What was unclear / could have gone better
 * 4. Lesson (auto-saved to agent memory via the Phase B pipeline — the
 *    backend extractor anchors on the "Lesson" heading, keep the word)
 *
 * Builds the markdown string and calls onSubmit(content).
 * Min length: 80 chars (backend rule of 4 requirements).
 */

interface ReflectionFormProps {
  onSubmit: (content: string) => void;
  isSubmitting?: boolean;
}

// `heading` is the stored markdown (backend contract, stays English); label and
// placeholder are UI text from `tasks.reflection.<key>`.
const FIELDS = [
  { key: "done", heading: "What was done" },
  { key: "worked", heading: "What worked" },
  { key: "unclear", heading: "What was unclear" },
  { key: "lesson", heading: "Lesson" },
] as const;

const MIN_CHARS = 80;

export function ReflectionForm({ onSubmit, isSubmitting }: ReflectionFormProps) {
  const t = useTranslations("tasks.reflection");
  const [values, setValues] = useState<Record<string, string>>({
    done: "",
    worked: "",
    unclear: "",
    lesson: "",
  });

  const markdown = useMemo(() => {
    return FIELDS.map(
      (f) => `## ${f.heading}\n${values[f.key].trim() || "_—_"}`
    ).join("\n\n");
  }, [values]);

  const totalChars = Object.values(values).reduce((sum, v) => sum + v.trim().length, 0);
  const isValid = totalChars >= MIN_CHARS && FIELDS.every((f) => values[f.key].trim().length > 0);

  function handleSubmit() {
    if (!isValid || isSubmitting) return;
    onSubmit(markdown);
    setValues({ done: "", worked: "", unclear: "", lesson: "" });
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2 mb-1">
        <Sparkles size={14} style={{ color: STATUS_TEXT.info }} />
        <span className="text-[11px] font-medium" style={{ color: STATUS_TEXT.info }}>
          {t("title")}
        </span>
        <span className="text-[10px]" style={{ color: C.textMuted }}>
          {t("rule", { min: MIN_CHARS })}
        </span>
      </div>

      {FIELDS.map((field) => (
        <div key={field.key}>
          <label
            className="block text-[10px] font-medium mb-1"
            style={{ color: field.key === "lesson" ? STATUS_TEXT.info : C.textMuted }}
          >
            {t(`${field.key}.label`)}
          </label>
          <textarea
            value={values[field.key]}
            onChange={(e) =>
              setValues((prev) => ({ ...prev, [field.key]: e.target.value }))
            }
            placeholder={t(`${field.key}.placeholder`)}
            rows={field.key === "lesson" ? 3 : 2}
            className="w-full px-3 py-2 rounded-lg text-xs outline-none resize-none transition-colors"
            style={{
              backgroundColor: "var(--color-bg-surface)",
              color: C.textPrimary,
              border: `1px solid ${
                field.key === "lesson"
                  ? alpha(C.info, 0.2)
                  : C.border
              }`,
            }}
          />
        </div>
      ))}

      <div className="flex items-center justify-between">
        <AnimatePresence>
          {totalChars > 0 && totalChars < MIN_CHARS && (
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              className="flex items-center gap-1 text-[10px]"
              style={{ color: C.warning }}
            >
              <AlertCircle size={10} />
              <span>{t("missing", { count: MIN_CHARS - totalChars })}</span>
            </motion.div>
          )}
        </AnimatePresence>

        <button
          onClick={handleSubmit}
          disabled={!isValid || isSubmitting}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-[11px] font-medium transition-all cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed"
          style={{
            background: isValid ? alpha(C.info, 0.15) : alpha(C.overlay, 0.03),
            color: isValid ? STATUS_TEXT.info : C.textMuted,
            border: `1px solid ${isValid ? alpha(C.info, 0.3) : C.border}`,
          }}
        >
          <Send size={11} />
          {t("submit")}
        </button>
      </div>
    </div>
  );
}
