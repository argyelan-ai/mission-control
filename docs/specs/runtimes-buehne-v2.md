# Runtimes page v2 "The Stage" — specification (as of 2026-09-06, signed off by the operator)

Mockup artifact (living reference for the look): https://claude.ai/code/artifact/4796f97e-2294-41e3-a74f-e2e35e86086b
Applies to the **Fleet** tab of the `/runtimes` page. The Cloud · Models · Infrastructure tabs stay unchanged.
UI texts are i18n keys (EN + DE), never hard-coded.

## 1. Core idea
One running model = **one card ("stage")**. The boxes it runs on (head + worker in a duo) are **members** of that card. There is no tile per box anymore. A box without a model is a **free card**, a powered-off box a **blueprint**.

## 2. Anatomy of the stage — zones in fixed order, never replaced
| Zone | Content | Behavior |
|---|---|---|
| 0 Running light | Bright head with a fading tail (4 layers, opacity 1/.5/.25/.1) travels around the **card edge**. SVG rect layers, motion via rAF JS (no CSS `pathLength`, Safari). | 7 s/lap when working, 16 s when idle (no token in 5 min), ochre during a switch, red dashed + still on failure, no light when free/off. `prefers-reduced-motion`: still, dimmed. Only animate when visible (IntersectionObserver). |
| 1 Vital signs | State dot (8 px, square) + model name (Clash Display, 22–30 px) · top right uptime in mono ("up 2 h 41"). Below it the **heat strip**: 60 cells of 15 s = 15 min, brightness = tokens/s (accent, opacity .08–1). Below that ONE mono line "38 tok/s · duo · 7 ms". | Dead: cells red; switch: cells dimmed, line "switching to <model>", corner = elapsed time. **No sentences, no message texts** on the card (they belong in MC notifications). |
| 2 Instruments | Four equal cells: **Context** (max_context_len) · **Speed solo** (tok/s from the bench standard per recipe, "–" if unknown) · **Agents** (number of bound agents) · **Endpoint** (`:8000` + copy icon, subtitle "slot"). | 2 columns below 600 px card width, 4 above. Desktop: hairlines between cells. |
| 3 Members | Per box: dot + name + role (mono uppercase) · GPU bar · RAM bar · mode quad (eco+ · eco · normal · boost, compact) · temperature on the right. | Side by side from 600 px, otherwise stacked. Bar animation only `transform: scaleX`. |
| 4 Actions | **Switch model** (primary, accent fill) · gear (opens cockpit) · **Stop** (ghost, red text). Nothing else. | Phone: primary full width, Stop full width below it. During a switch: phase bar evict · launch · load replaces the buttons, "Cancel" stays. Failure: primary = "Restart now", second row "Other model" + Stop. |

No "+ Model" (the switcher can do the same). No autostart toggle on the front. No page subtitle; page header = "Runtimes" + plus-icon button (Add runtime).

## 3. Other card states
- **Empty (nothing running, both boxes free):** one card, header line "No model · 2 boxes ready", invitation "Nothing is running" + "Start model", zone 3 with both boxes (gray dots), zone 4 = "Recipes ▾" + gear.
- **Solo:** stage with one member + below it a **free card** per free box.
- **Free card (box running, no model) = capacity statement:** same zones. Title = box name, gray dot, corner "free"; heat strip = 60 empty cells (bg-hover); mono line "no model · ready · 3 ms"; instruments = **Memory free** · **Recipes fit** (recipes whose memory requirement fits) · **Agents** · **Endpoint · idle**; zone 3 = the box (name/role, bars, mode, temp); zone 4 = "Start model" (primary) + gear. No running light.
- **Blueprint (box off/asleep):** dashed frame, corner "asleep", line "powered off · last seen 22:40", instruments "–", bars empty, mode locked (opacity .5), zone 4 = "Wake" + gear.

## 4. Cockpit (gear) — per box
Desktop: drawer from the right, 420 px. Phone: bottom sheet, full width. Header: box name (Clash 20 px) + mono facts (role · GB10 · IP · fabric · up) + close. Groups with the anatomy [label (mono, 92 px) | content], separated by hairlines, **no boxes in boxes**:
1. **Telemetry:** SVG chart 1 h: GPU (accent line + fill .08), RAM (dashed, t3), temp (warning). Legend below.
2. **Mode:** radio list, 4 rows of 48 px, header row Mode · Power · Fan; columns right-aligned, tabular; active row accent-subtle. **No speed column, no auto.** Footer "this box · now 62 °C · fan 38 %". Card (quad) and cockpit show the same state.
3. **Autostart:** only toggle + model name (mono). Below it a timeline of the latest starts (time · dot ok/err · text) + log path.
4. **Connection:** URL with copy icon + chip "slot"; bound agents as text links with state dot (working/idle).
5. **Recipe:** fact list model · source (repo @ commit) · path · env · worker (IP, RoCE).
Footer (bg-deep): **Re-probe · Restart · Stop** (Stop on the right, red, label "Stop · autostart off").

## 5. Stop ↔ autostart (verified against the code 2026-09-06)
Stop exists (`POST /runtimes/{id}/stop`, `stop_ssh_process` with the recipe's `stop_command`, duo via `stop_multi_box_instance`), but is not coupled to `hosts.autostart_enabled` → the watcher (`runtime_watcher._maybe_auto_recover`, `AUTO_RECOVERY_COOLDOWN=900`) brings the model back. **New:** a successful stop of a host-bound runtime sets `hosts.autostart_enabled=false` if it was on, event `host.autostart_disabled_by_stop`, the response contains `autostart_disabled: true`. **Dispatch gate:** if an agent bound to this runtime/slot is busy with a `current_task_id` → 409 `{agent, task}`; `?force=true` overrides.

## 6. Data sources
- **Pulse (tok/s):** new poller `runtime_pulse.py` (lifespan task): every 5 s `GET <endpoint-base>/metrics` of the head box (vLLM Prometheus: `vllm:generation_tokens_total`, fallback SGLang `sglang:gen_throughput`/`generation_tokens_total`), difference/time = tok/s, ring of 180 points in Redis `mc:host:{host_id}:pulse` (list, LTRIM). Endpoint `GET /hosts/{host_id}/pulse` → `{points:[{t,tps}], now_tps, idle_seconds}`. Without a metric: empty points, `available:false`, never 5xx. Only poll when the `hosts` runtime is `reachable`.
- **Telemetry history:** the existing 5-s poll of `GET /hosts/{id}/metrics` (frontend) stays; new backend ring of 1 h (720 points, 5 s) `mc:host:{host_id}:metrics:history` from the same collector as `host_metrics`, endpoint `GET /hosts/{host_id}/metrics/history` → `{points:[{t,gpu,ram_used,ram_total,temp,fan}]}`.
- **"Recipes fit":** recipes from `GET /hosts/{id}/recipes` whose `capacity` preflight (P4, #428) fits.
- **Bound agents + "working":** `GET /runtimes/{slug}/agents` + `current_task_id`.
- **Speed solo:** from the catalog/bench field if present; otherwise "–".

## 7. Implementation — 3 waves, behind the switch `NEXT_PUBLIC_RUNTIMES_STAGE=v2` (default v1 until sign-off)
| PR | Content | Live gate |
|---|---|---|
| 1 Pulse | `runtime_pulse.py`, Redis ring, `GET /hosts/{id}/pulse`, setting `RUNTIME_PULSE_INTERVAL` (0 = off), tests with a fake metric | Bench against the head box → bursts visible; engine gone → empty, no 500 |
| 2 Stop+autostart | Coupling + event + dispatch gate, tests | Stop via API → `autostart_enabled=false`, no watcher start for 20 min; stop with a working agent → 409 |
| 3 Telemetry history | 1-h ring + endpoint, tests | after 10 min 120 points, values ≈ nvidia-smi |
| 4 Stage | `Stage`, `FreeBox`, `AsleepBox`, `FlowEdge`, `HeatStrip`, `KpiRow`, `ActionBar`; states duo/solo/empty/switch/failure; replaces SlotStage/WorkerTile in the Fleet tab behind the switch; Vitest | Operator's click sign-off desktop + phone; switching via the new card; stop → "Empty" |
| 5 Cockpit | `BoxCockpit` (drawer/sheet) with 5 groups + footer; uses PR 2/3 | Mode via list → quad follows ≤ 10 s; autostart via cockpit → DB |
| 6 Polish | Duo→solo transition (transform/opacity, 200 ms), i18n DE, remove old components, v2 as default | both languages without raw keys |

Components that stay: `Meter` (switch to scaleX), `HostRecipeSwitcher`, `PhaseIndicator`, `DeviceModeStrip` (compact), `api.runtimes.stop`, `grouping.ts` (workerOf), `RuntimeDetailPanel` (only Cloud/Unassigned from now on).
Design tokens exclusively from `lib/colors.ts`; fonts as in the repo (Clash Display, General Sans, JetBrains Mono).
