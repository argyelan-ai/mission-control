"use client";

/**
 * SshProcessDeployDialog — install and start a host engine with one click (PR 6).
 *
 * The recipe start in the LocalModelBrowser needs a box on which the
 * start command already runs. An ssh_process engine has no runtime row yet
 * and, the first time, is not on the box yet either — hence two
 * steps instead of one:
 *
 *   1 Install        — background job on the box (clone, build, ~110 GiB
 *                      weights). Runs for hours, hence a live log with a cursor
 *                      instead of a spinner. Idempotent: a second run only fetches
 *                      what is missing.
 *   2 Create+Start   — creates the runtime row (POST /runtimes) and starts
 *                      it via the EXISTING start endpoint. No second
 *                      lifecycle path, exactly as in the BoxWizard.
 *
 * The backend renders the command (services/launch_template) — no
 * shell string is assembled here. Two renderers that drift apart would
 * leave the command on the operator's box as the loser.
 *
 * The exclusivity warning is not decoration: on start, the backend stops
 * every other exclusive runtime on the same box. Whoever clicks here should read
 * beforehand what goes out.
 */

import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Download,
  Loader2,
  Rocket,
  X,
} from "lucide-react";
import { api } from "@/lib/api";
import type {
  Host,
  HostBootstrapLogLine,
  LocalRecipe,
  RecipeInstallLog,
  Runtime,
} from "@/lib/types";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import { RecipeStartProgress } from "@/components/shared/RecipeStartProgress";
import { pausedRuntimeDetail, type PausedRuntimeDetail } from "@/lib/recipeStart";
import { Unfold } from "@/components/ui/Unfold";

export { pausedRuntimeDetail };

/**
 * Which boxes MC can start via SSH — the same rule as in the backend
 * (`_ssh_run`, recipe switcher P2): kind=ssh OR a paired box
 * (kind=agent) that additionally has an SSH address. Without an address an
 * agent box only reports — it must not appear here as a target.
 */
export function sshCapable(h: Host): boolean {
  return (h.kind === "ssh" || h.kind === "agent") && !!h.ssh_host;
}

/** ds4 and relatives listen on 8888; the operator enters deviating ports. */
const DEFAULT_PORT = 8888;

/**
 * Container engines that MC finds again via `container_name`. Without this
 * name `get_runtime_state` permanently reads "unknown" for a Docker runtime —
 * for ssh_process there is no container to name at all.
 */
const DOCKER_ENGINES = new Set(["vllm_docker", "llamacpp_docker"]);

/**
 * The port the dialog opens with. vLLM-compatible stacks serve on
 * convention 8000 (the sparkinfer stack can even only do 8000 because of `network_mode: host`),
 * host engines like ds4 listen on 8888.
 */
export function defaultPortFor(recipe: LocalRecipe): number {
  // A two-box recipe starts through the recipe switcher, which serves on the
  // recipe's own port — the install has to write the same one into its .env.
  if (isTwoBox(recipe) && recipe.port) return recipe.port;
  return DOCKER_ENGINES.has(recipe.engine) ? 8000 : DEFAULT_PORT;
}

/** `topology.nodes >= 2`: installs and starts through the head, which pulls
 *  in the second box itself (ADR-077). */
export function isTwoBox(recipe: LocalRecipe): boolean {
  return (recipe.topology?.nodes ?? 1) >= 2;
}

export function extractApiError(err: unknown): string {
  const msg = err instanceof Error ? err.message : String(err);
  const jsonStart = msg.indexOf("{");
  if (jsonStart >= 0) {
    try {
      const parsed = JSON.parse(msg.slice(jsonStart));
      if (typeof parsed.detail === "string") return parsed.detail;
    } catch {
      /* raw message */
    }
  }
  return msg;
}

/** "DeepSeek V4 Flash (ds4)" → "deepseek-v4-flash-ds4" */
export function slugify(value: string): string {
  return value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64);
}

/**
 * Whether a runtime row is actually running right now (not merely enabled).
 * The same three states that the status dot in the RuntimeDetailPanel
 * shows as "on" (dotColor): ready/starting/warming. stopped/failed/unknown
 * are old or dead rows — the start path stops nothing there.
 */
function isRuntimeActive(rt: Runtime): boolean {
  return rt.state === "ready" || rt.state === "starting" || rt.state === "warming";
}

/**
 * What would be stopped when this runtime starts: every other enabled
 * runtime with exclusive_memory on the same box that is also actually running.
 * Exactly the rule that runtime_manager.ensure_exclusive_host enforces
 * (it only stops what its own live check still sees answering) — here
 * merely read out. A slot row (is_slot) is never a displacement victim
 * (ADR-078, the same latch as in the backend) and an old row that is no longer
 * running does not belong in this warning, even if it is still
 * `enabled`.
 */
export function exclusiveNeighbours(runtimes: Runtime[], hostId: string | null): Runtime[] {
  if (!hostId) return [];
  return runtimes.filter(
    (rt) =>
      rt.exclusive_memory === true &&
      rt.enabled !== false &&
      rt.is_slot !== true &&
      rt.host?.id === hostId &&
      isRuntimeActive(rt),
  );
}

/**
 * Split an informal recipe description (catalogue English, never translated) into
 * paragraphs instead of showing a wall of text. These notes texts
 * consistently follow the same convention: UPPERCASE LABEL + ":" marks
 * a new section (e.g. "PREREQUISITES:", "INSTALL (hours, once):").
 * Without such a label the text stays a single paragraph — strictly better than
 * before (it now sits behind "Details"), never worse.
 */
export function splitRecipeNotes(notes: string): string[] {
  const trimmed = notes.trim();
  if (!trimmed) return [];
  const header = "[A-Z][A-Z0-9/-]*(?:[ -][A-Z0-9/-]+)*(?:\\s*\\([^)]{0,60}\\))?:";
  const re = new RegExp(`(?<=\\.)\\s+(?=${header})`, "g");
  return trimmed
    .split(re)
    .map((p) => p.trim())
    .filter(Boolean);
}

/**
 * Which text is at the top of the dialog (never mix UI languages):
 * `summary[locale]` — the catalogue's short text in the language of the
 * UI. If it is missing, the English `description` is only at the top in an
 * English UI; otherwise it moves behind "Details", where the
 * English catalogue text is anyway.
 */
export function recipeIntro(
  recipe: Pick<LocalRecipe, "summary" | "description">,
  locale: string,
): { lead: string | null; descriptionInDetails: boolean } {
  const short = recipe.summary?.[locale]?.trim();
  if (short) return { lead: short, descriptionInDetails: Boolean(recipe.description) };
  if (locale === "en" && recipe.description) {
    return { lead: recipe.description, descriptionInDetails: false };
  }
  return { lead: null, descriptionInDetails: Boolean(recipe.description) };
}

/**
 * The catalogue description in the deploy dialog: at the top the short text in the
 * language of the UI (`recipeIntro`); the long English
 * `description` and the `notes` — for TensorFold a ~2500-character wall
 * of licence/prerequisites/install/start — sit closed behind
 * "Details" and are only mounted on expanding (unfold, as in the
 * insights-details pattern).
 */
function RecipeDescription({ recipe }: { recipe: LocalRecipe }) {
  const t = useTranslations("runtimes.localRegistry");
  const locale = useLocale();
  const [open, setOpen] = useState(false);
  const { lead, descriptionInDetails } = recipeIntro(recipe, locale);
  const paragraphs = [
    ...(descriptionInDetails && recipe.description ? [recipe.description] : []),
    ...(recipe.notes ? splitRecipeNotes(recipe.notes) : []),
  ];
  if (!lead && paragraphs.length === 0) return null;

  return (
    <div className="flex flex-col gap-2">
      {lead && (
        <p data-testid="ssh-deploy-lead" className="text-xs text-muted">
          {lead}
        </p>
      )}
      {paragraphs.length > 0 && (
        <div>
          <button
            type="button"
            data-testid="ssh-deploy-notes-toggle"
            onClick={() => setOpen((o) => !o)}
            aria-expanded={open}
            aria-controls="ssh-deploy-notes-panel"
            className="inline-flex items-center gap-1 text-xs text-muted cursor-pointer"
          >
            {t("installNotesDetails")}
            <ChevronDown
              size={12}
              aria-hidden
              className="transition-transform"
              style={open ? { transform: "rotate(180deg)" } : undefined}
            />
          </button>
          <Unfold open={open}>
            <div
              id="ssh-deploy-notes-panel"
              data-testid="ssh-deploy-notes"
              className="flex flex-col gap-2 pt-2"
            >
              {paragraphs.map((p, i) => (
                <p key={i} className="text-xs text-muted whitespace-pre-wrap">
                  {p}
                </p>
              ))}
            </div>
          </Unfold>
        </div>
      )}
    </div>
  );
}

export function SshProcessDeployDialog({
  recipe,
  onClose,
}: {
  recipe: LocalRecipe;
  onClose: () => void;
}) {
  const t = useTranslations("runtimes.localRegistry");
  const queryClient = useQueryClient();
  useBodyScrollLock(true);

  const [hostId, setHostId] = useState<string>("");
  const [port, setPort] = useState<number>(() => defaultPortFor(recipe));
  const [runtimeSlug, setRuntimeSlug] = useState<string>(recipe.slug);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState(false);
  // The start's own trace (field finding 2026-10-18: after the click only the
  // old install log was visible). `starting` = request in flight; startSlug =
  // the instance whose live status the progress block follows.
  const [starting, setStarting] = useState(false);
  const [startSlug, setStartSlug] = useState<string | null>(null);
  const [alreadyRunning, setAlreadyRunning] = useState(false);
  const [paused, setPaused] = useState<PausedRuntimeDetail | null>(null);
  const [log, setLog] = useState<HostBootstrapLogLine[]>([]);
  const [status, setStatus] = useState<RecipeInstallLog["status"]>("idle");
  // Two-box recipes: the second box the install was set up with — the start
  // must use the same one (its .env and its copy of the weights).
  const [workerId, setWorkerId] = useState<string | null>(null);
  const cursor = useRef(0);
  const logEnd = useRef<HTMLDivElement | null>(null);

  const hostsQuery = useQuery({ queryKey: ["hosts"], queryFn: () => api.hosts.list() });
  const runtimesQuery = useQuery({ queryKey: ["runtimes"], queryFn: () => api.runtimes.list() });

  const sshHosts: Host[] = (hostsQuery.data ?? []).filter(sshCapable);
  const host = sshHosts.find((h) => h.id === hostId) ?? null;

  useEffect(() => {
    if (!hostId && sshHosts.length > 0) setHostId(sshHosts[0].id);
  }, [hostId, sshHosts]);

  // On opening, fetch the state once: an installation that ran in an
  // earlier session is otherwise invisible here.
  useEffect(() => {
    if (!hostId) return;
    let cancelled = false;
    cursor.current = 0;
    setLog([]);
    api.localRegistry
      .installLog(recipe.slug, hostId, 0)
      .then((res) => {
        if (cancelled) return;
        cursor.current = res.cursor;
        setLog(res.lines);
        setStatus(res.status);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [hostId, recipe.slug]);

  const polling = status === "running";

  useEffect(() => {
    if (!polling || !hostId) return;
    let cancelled = false;
    const poll = async () => {
      try {
        const res = await api.localRegistry.installLog(recipe.slug, hostId, cursor.current);
        if (cancelled) return;
        cursor.current = res.cursor;
        if (res.lines.length > 0) setLog((prev) => [...prev, ...res.lines]);
        setStatus(res.status);
      } catch (err) {
        if (!cancelled) setError(extractApiError(err));
      }
    };
    // Immediately once, then on a beat: otherwise after the click you stare for three
    // seconds at an empty log and don't know whether anything is happening.
    poll();
    const timer = setInterval(poll, 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [polling, hostId, recipe.slug]);

  useEffect(() => {
    // Optional call: jsdom has no scrollIntoView, and an auto-scroll is not
    // worth an unhandled error in every test that renders a log.
    logEnd.current?.scrollIntoView?.({ block: "nearest" });
  }, [log.length]);

  const neighbours = exclusiveNeighbours(runtimesQuery.data?.runtimes ?? [], hostId || null);
  // Sorted so that the preview is in the same order as the block
  // that the backend later writes into compose.override.yaml.
  const envEntries = Object.entries(recipe.env ?? {}).sort(([a], [b]) => a.localeCompare(b));

  async function startInstall() {
    if (!hostId) return;
    setBusy(true);
    setError(null);
    setLog([]);
    cursor.current = 0;
    try {
      const started = await api.localRegistry.install(recipe.slug, {
        host_id: hostId,
        port,
        ctx: recipe.context_len ?? undefined,
      });
      setWorkerId(started.worker_host_id ?? null);
      setStatus("running");
    } catch (err) {
      setError(extractApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function createAndStart(opts: { resumePaused?: boolean } = {}) {
    if (!host) return;
    setBusy(true);
    setStarting(true);
    setError(null);
    setPaused(null);
    try {
      if (isTwoBox(recipe)) {
        // Through the recipe switcher, not POST /runtimes: only it picks the
        // second box, writes the recipe's .env, records both boxes and copies
        // the recipe's topology onto the instance.
        const body =
          workerId || opts.resumePaused
            ? {
                ...(workerId ? { worker_host_id: workerId } : {}),
                ...(opts.resumePaused ? { resume_paused: true } : {}),
              }
            : undefined;
        const result = await api.hosts.startRecipe(host.id, recipe.slug, body);
        // Refusals arrive as HTTP errors (409/422 with a sentence); a body
        // with ok:false carries the backend's own sentence.
        if (result.ok === false && result.message) throw new Error(result.message);
        queryClient.invalidateQueries({ queryKey: ["runtimes"] });
        queryClient.invalidateQueries({ queryKey: ["local-registry"] });
        setStartSlug(result.runtime_slug ?? null);
        setAlreadyRunning(result.already_running === true);
        setCreated(true);
        return;
      }
      const rendered = await api.hosts.launchCommand({
        engine: recipe.engine,
        model_identifier: recipe.model_identifier,
        slug: runtimeSlug,
        port,
        launch_template: recipe.launch_template,
        stop_template: recipe.stop_template,
        ctx: recipe.context_len,
        // The tuning belongs to the recipe. Passing it along here is the difference
        // between "the values are in the DB" and "the values are in the
        // compose.override.yaml on the box".
        env: recipe.env,
      });
      const runtime = await api.runtimes.create({
        slug: runtimeSlug,
        display_name: recipe.display_name,
        runtime_type: recipe.engine,
        endpoint: `http://${host.ssh_host}:${port}/v1`,
        healthcheck_path: null,
        model_identifier: recipe.model_identifier,
        launch_command: rendered.launch_command,
        stop_command: rendered.stop_command,
        process_name: recipe.process_name,
        // Docker engines are inspected and started by name; the
        // compose recipes set exactly this name in the override.
        container_name: DOCKER_ENGINES.has(recipe.engine)
          ? `mc-${runtimeSlug}`
          : undefined,
        // A 110 GB engine shares the box with nobody.
        exclusive_memory: true,
        host_id: host.id,
      });
      await api.runtimes.start(runtime.id);
      queryClient.invalidateQueries({ queryKey: ["runtimes"] });
      queryClient.invalidateQueries({ queryKey: ["local-registry"] });
      setStartSlug(runtime.slug ?? runtimeSlug);
      setCreated(true);
    } catch (err) {
      const pausedDetail = pausedRuntimeDetail(err);
      if (pausedDetail) setPaused(pausedDetail);
      else setError(extractApiError(err));
    } finally {
      setBusy(false);
      setStarting(false);
    }
  }

  // The install log is history once a start is under way — the start's own
  // progress takes its place (unless an install is still running).
  const startShown = starting || created;
  const showInstallLog = log.length > 0 && (!startShown || polling);

  return (
    <div
      className="fixed inset-0 z-50 flex items-end sm:items-center justify-center p-0 sm:p-4"
      onClick={onClose}
    >
      <div className="absolute inset-0 bg-[var(--color-scrim)]/60" />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={t("installDialogTitle", { name: recipe.display_name })}
        onClick={(e) => e.stopPropagation()}
        className="relative w-full max-w-xl rounded-t-md sm:rounded-md border border-subtle bg-elevated overflow-hidden max-h-[92dvh] flex flex-col"
      >
        <div className="flex items-center justify-between px-5 py-4 border-b border-subtle">
          <div className="min-w-0">
            <div className="label-sys label-sys--dim">{t("installKicker")}</div>
            <h2 className="text-sm font-semibold text-primary truncate">
              {recipe.display_name}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={t("close")}
            className="text-muted cursor-pointer"
          >
            <X size={16} />
          </button>
        </div>

        <div className="flex flex-col gap-3 p-5 overflow-y-auto">
          <RecipeDescription recipe={recipe} />

          <label className="flex flex-col gap-1">
            <span className="label-sys label-sys--dim">{t("installHostLabel")}</span>
            {sshHosts.length > 0 ? (
              <select
                value={hostId}
                onChange={(e) => setHostId(e.target.value)}
                aria-label={t("installHostLabel")}
                className="rounded-md border border-subtle bg-surface px-2 py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 text-xs text-primary cursor-pointer"
              >
                {sshHosts.map((h) => (
                  <option key={h.id} value={h.id}>
                    {h.display_name}
                  </option>
                ))}
              </select>
            ) : (
              <span data-testid="ssh-deploy-no-hosts" className="text-xs text-warn">
                {t("installNoHosts")}
              </span>
            )}
          </label>

          <div className="grid grid-cols-2 gap-3">
            <label className="flex flex-col gap-1">
              <span className="label-sys label-sys--dim">{t("installSlugLabel")}</span>
              <input
                type="text"
                value={runtimeSlug}
                onChange={(e) => setRuntimeSlug(slugify(e.target.value))}
                aria-label={t("installSlugLabel")}
                className="rounded-md border border-subtle bg-surface px-2 py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 font-mono text-xs text-primary outline-none"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="label-sys label-sys--dim">{t("installPortLabel")}</span>
              <input
                type="number"
                value={port}
                onChange={(e) => setPort(Number(e.target.value))}
                aria-label={t("installPortLabel")}
                className="rounded-md border border-subtle bg-surface px-2 py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 font-mono text-xs text-primary outline-none"
              />
            </label>
          </div>

          {envEntries.length > 0 && (
            <div className="flex flex-col gap-1">
              <span className="label-sys label-sys--dim">{t("installEnvLabel")}</span>
              <div
                data-testid="ssh-deploy-env"
                className="rounded-md border border-subtle bg-surface px-2.5 py-2 font-mono text-[10px] text-muted flex flex-col gap-0.5"
              >
                {envEntries.map(([key, value]) => (
                  <div key={key} className="break-all">
                    {key}={value}
                  </div>
                ))}
              </div>
              <span className="text-[10px] text-muted">{t("installEnvHint")}</span>
            </div>
          )}

          {neighbours.length > 0 && (
            <div
              data-testid="ssh-deploy-exclusive-warning"
              className="flex items-start gap-2 rounded-md border border-warn bg-warn-subtle px-2.5 py-2 text-[11px] text-warn"
            >
              <AlertTriangle size={12} className="shrink-0 mt-px" />
              <span>
                {t("installExclusiveWarning", {
                  names: neighbours.map((rt) => rt.display_name).join(", "),
                })}
              </span>
            </div>
          )}

          {error && (
            <div
              data-testid="ssh-deploy-error"
              className="rounded-md border border-err bg-err-subtle px-2.5 py-2 text-[11px] text-err"
            >
              {error}
            </div>
          )}

          {paused && (
            <div
              data-testid="ssh-deploy-paused"
              className="flex flex-col gap-2 rounded-md border border-warn bg-warn-subtle px-3 py-2 text-xs text-warn"
            >
              <span>{t("startPausedNotice", { slug: paused.runtime_slug })}</span>
              <button
                type="button"
                data-testid="ssh-deploy-resume"
                onClick={() => createAndStart({ resumePaused: true })}
                disabled={busy}
                className="self-start inline-flex items-center gap-2 rounded-md py-2 min-h-11 sm:min-h-0 text-xs text-primary underline underline-offset-2 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              >
                {t("startResumeAndStart")}
              </button>
            </div>
          )}

          {startShown && (
            <div data-testid={created ? "ssh-deploy-created" : undefined}>
              <RecipeStartProgress
                runtimeSlug={startSlug}
                sending={starting}
                alreadyRunning={alreadyRunning}
              />
            </div>
          )}

          {showInstallLog && (
            <div
              data-testid="ssh-deploy-install-log"
              className="rounded-md border border-subtle bg-surface px-2.5 py-2 max-h-48 overflow-y-auto font-mono text-[10px] flex flex-col gap-0.5"
            >
              {log.map((line, i) => (
                <div
                  key={i}
                  className={`whitespace-pre-wrap break-words ${
                    line.level === "error"
                      ? "text-err"
                      : line.level === "warn"
                        ? "text-warn"
                        : "text-muted"
                  }`}
                >
                  {line.text}
                </div>
              ))}
              <div ref={logEnd} />
            </div>
          )}

          {status === "done" && (
            <div
              data-testid="ssh-deploy-install-done"
              className="flex items-center gap-1.5 text-[11px] text-ok"
            >
              <CheckCircle2 size={12} />
              {t("installDone")}
            </div>
          )}

        </div>

        <div className="flex flex-wrap items-center justify-end gap-2 px-5 py-4 border-t border-subtle">
          <button
            type="button"
            data-testid="ssh-deploy-install"
            onClick={startInstall}
            disabled={busy || polling || !hostId}
            className="inline-flex items-center gap-1.5 rounded-md border border-subtle bg-surface px-3 py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 text-xs text-muted cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {polling ? <Loader2 size={11} className="animate-spin" /> : <Download size={11} />}
            {polling ? t("installRunning") : t("installStart")}
          </button>
          <button
            type="button"
            data-testid="ssh-deploy-create"
            onClick={() => createAndStart()}
            disabled={busy || polling || !hostId || !runtimeSlug || created}
            className="inline-flex items-center gap-1.5 rounded-md border border-accent bg-accent-subtle px-3 py-2.5 sm:py-1.5 min-h-11 sm:min-h-0 text-xs text-accent cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {busy ? <Loader2 size={11} className="animate-spin" /> : <Rocket size={11} />}
            {t("installCreateAndStart")}
          </button>
        </div>
      </div>
    </div>
  );
}
