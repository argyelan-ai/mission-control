"use client";

import { useEffect, useState, useRef } from "react";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { Eye, EyeOff, Loader2 } from "lucide-react";
import { AUTH_TOKEN_KEY, api, setStoredUser } from "@/lib/api";
import { apiErrorStatus } from "@/lib/apiStatus";
import { postLoginPath } from "@/lib/firstRun";
import { nextPath } from "@/lib/loginReturn";
import { LOCALES } from "@/i18n/locales";
import { adoptSavedLocaleAfterLogin, chooseUiLocaleBeforeLogin } from "@/lib/locale";
import { BRAND } from "@/lib/brand";
import css from "./login.module.css";

const dot = BRAND.lastIndexOf(".");
const BRAND_MAIN = dot > 0 ? BRAND.slice(0, dot) : BRAND;
const BRAND_SUFFIX = dot > 0 ? BRAND.slice(dot) : "";

/** Why the server said no, in the language of the page (its own text is not translated). */
function refusalKey(status: number | null, registering: boolean) {
  if (status === 401) return "wrongCredentials";
  if (status === 403) return registering ? "registrationClosed" : "accountDisabled";
  if (status === 409) return "accountExists";
  if (status === 429) return "tooManyAttempts";
  return "connectionFailed";
}

type Mode = "loading" | "login" | "register";

export default function LoginPage() {
  const t = useTranslations("login");
  const tLanguage = useTranslations("settingsLanguage");
  const locale = useLocale();
  const router = useRouter();
  const [mode, setMode] = useState<Mode>("loading");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [refusals, setRefusals] = useState(0);
  const emailRef = useRef<HTMLInputElement>(null);
  const nameRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    api.auth
      .setupRequired()
      .then((res) => {
        setMode(res.setup_required ? "register" : "login");
      })
      .catch(() => {
        setMode("login");
      });
  }, []);

  // Auto-focus after mode resolves
  useEffect(() => {
    if (mode === "register") {
      nameRef.current?.focus();
    } else if (mode === "login") {
      emailRef.current?.focus();
    }
  }, [mode]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!email.trim() || !password.trim()) return;

    if (mode === "register") {
      if (!name.trim()) {
        setError(t("nameRequired"));
        return;
      }
      if (password.length < 6) {
        setError(t("passwordMin"));
        return;
      }
      if (password !== confirmPassword) {
        setError(t("passwordsMismatch"));
        return;
      }
    }

    setLoading(true);
    setError("");

    try {
      const res =
        mode === "register"
          ? await api.auth.register(email.trim(), name.trim(), password)
          : await api.auth.login(email.trim(), password);

      localStorage.setItem(AUTH_TOKEN_KEY, res.access_token);
      setStoredUser(res.user);
      // First registration -> setup wizard; a later login goes there too
      // while the wizard is still pending (lib/firstRun.ts).
      const landing = await postLoginPath(mode === "register" ? "register" : "login");
      // Sent here from a page: back to it, unless the wizard comes first.
      const next = (landing === "/" && nextPath(window.location.search, window.location.origin)) || landing;
      // The user's saved UI language (lib/locale.ts): if it differs from the
      // login page's, open the app with a full load so it renders in it.
      if (await adoptSavedLocaleAfterLogin()) {
        window.location.replace(next);
        return;
      }
      router.replace(next);
    } catch (err) {
      setError(t(refusalKey(apiErrorStatus(err), mode === "register")));
      setRefusals((n) => n + 1);
      setLoading(false);
    }
  }

  const busy = mode === "loading";
  const isRegister = mode === "register";

  type Field = {
    id: string;
    label: string;
    type: string;
    autoComplete: string;
    value: string;
    set: (v: string) => void;
    placeholder?: string;
    ref?: React.Ref<HTMLInputElement>;
    reveal?: boolean;
  };
  const secretType = showPassword ? "text" : "password";
  const nameField: Field = { id: "name", label: t("name"), type: "text", autoComplete: "name", value: name, set: setName, ref: nameRef };
  const confirmField: Field = { id: "confirm", label: t("repeatPassword"), type: secretType, autoComplete: "new-password", value: confirmPassword, set: setConfirmPassword };
  const fields: Field[] = busy
    ? []
    : [
        ...(isRegister ? [nameField] : []),
        { id: "email", label: t("email"), type: "email", autoComplete: "email", value: email, set: setEmail, ref: emailRef },
        {
          id: "password",
          label: t("password"),
          type: secretType,
          autoComplete: isRegister ? "new-password" : "current-password",
          value: password,
          set: setPassword,
          placeholder: isRegister ? t("min6Chars") : undefined,
          reveal: true,
        },
        ...(isRegister ? [confirmField] : []),
      ];

  return (
    <main aria-busy={busy || undefined} className={css.stage}>
      <form onSubmit={handleSubmit} className={css.form}>
        <h1 className={css.wordmark}>
          {BRAND_MAIN}
          <span className={css.suffix}>{BRAND_SUFFIX}</span>
        </h1>
        {isRegister && <p className={css.note}>{t("createFirstAdmin")}</p>}

        {/* the key restarts the shake for every refused attempt */}
        <div key={refusals} className={`${css.fields} ${refusals ? css.refused : ""}`}>
          {fields.map((f) => (
            <div key={f.id} className={css.field}>
              <label htmlFor={f.id}>{f.label}</label>
              <div className={css.line}>
                <input
                  ref={f.ref}
                  id={f.id}
                  type={f.type}
                  autoComplete={f.autoComplete}
                  value={f.value}
                  placeholder={f.placeholder}
                  onChange={(e) => f.set(e.target.value)}
                  className={css.input}
                />
                {f.reveal && (
                  <button
                    type="button"
                    className={css.eye}
                    onClick={() => setShowPassword(!showPassword)}
                    aria-label={showPassword ? t("hidePassword") : t("showPassword")}
                  >
                    {showPassword ? <EyeOff size={18} /> : <Eye size={18} />}
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>

        {!busy && (
          <button type="submit" disabled={loading || !email.trim() || !password.trim()} className={css.submit}>
            {loading && <Loader2 className="animate-spin" size={16} aria-hidden />}
            {loading ? t("signingIn") : isRegister ? t("createAdmin") : t("signIn")}
          </button>
        )}

        {error && (
          <p role="alert" className="pt-4 text-sm text-[var(--color-status-error-text)]">
            {error}
          </p>
        )}
        {isRegister && <p className={css.note}>{t("firstUserAdmin")}</p>}
      </form>

      <div role="group" aria-label={t("language")} className={css.languages}>
        {LOCALES.map((code) => (
          <button
            key={code}
            type="button"
            lang={code}
            aria-pressed={code === locale}
            onClick={() => {
              if (code === locale) return;
              chooseUiLocaleBeforeLogin(code);
              setError(""); // it was worded in the other language
              router.refresh();
            }}
          >
            {tLanguage(`endonym.${code}`)}
          </button>
        ))}
      </div>
    </main>
  );
}
