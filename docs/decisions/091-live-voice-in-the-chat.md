# ADR-091 — Live voice in the chat: the chat agent's ears and mouth over OpenAI Realtime (WebRTC from the browser)

**Status:** Accepted (operator decisions E1–E5 given 2026-12-12; E1's condition — pre-trial with measured numbers — met 2026-12-15 by S1r2; E3 of [ADR-110](110-right-hand-jarvis.md) accepts this ADR with the voice addendum at the end) · decision 4 and the first addendum amended for the Jarvis call type by [ADR-115](115-jarvis-is-the-live-voice.md) (second addendum) · amends ADR-083 decision 2 and ADR-089 §6 (order "voice note first, live later")
**Datum:** 2026-10-12
**Scope:** Frontend/Chat · Backend/Services · Voice

## Context

- ADR-089 §6: the voice is the lead agent's voice — ears and a mouth, no
  hands of its own; everything goes into the agent's chat. It ordered a local
  voice note first and live voice later. ADR-090 made the MC chat the
  operator's remote control away from the desk, phone first.
- The operator approved the full live-voice feature with a cloud realtime
  model on 2026-10-12, ahead of the local voice note.
- Today's live voice (Jarvis, ADR-061/082/083) is a separate server worker
  on LiveKit with its own brain and its own tools; it has no path back to the
  chat agent. Its GPT-Live delegation runs to a backend model (ADR-083
  decision 2), not to the lead agent.
- Checked against OpenAI's documentation on 2026-10-12: `gpt-realtime-2.1`
  is a Realtime model with function tools; WebRTC goes to
  `POST /v1/realtime/calls`; short-lived client secrets come from
  `POST /v1/realtime/client_secrets` (10–7200 s, session config fixed at
  minting); `session.audio.input.turn_detection` takes `semantic_vad` with
  `create_response` / `interrupt_response`; a call can be ended server-side
  with `POST /v1/realtime/calls/{call_id}/hangup`. Price per 1M tokens:
  audio in $32, audio out $64, cached $0.40, text in $4 / out $24.
- A live probe from MC's backend minted a client secret for
  `gpt-realtime-2.1` with this session config (HTTP 200, no audio started).

## Decision (proposed)

1. **Live voice lives in the chat, per chat agent.** A mic in the composer of
   an agent's chat starts a call with *that* agent's voice. (Top-bar mic →
   lead agent comes in PR 5.)
2. **Transport: WebRTC from the browser straight to OpenAI Realtime.** The
   backend mints a 60-second client secret from its own OpenAI key
   (`POST /api/v1/voice/live/session`, admin only); the long-lived key never
   reaches the browser, a response or a log. The session config — model,
   voice, semantic VAD with barge-in, input transcription, persona — is fixed
   server-side inside the secret, so the browser cannot change it. No LiveKit,
   no extra server worker.
3. **Model `gpt-realtime-2.1`** (setting `VOICE_LIVE_MODEL`), not `gpt-live-1`:
   PR 2–4 need function tools, VAD settings and barge-in, which GPT-Live's
   client delegation does not offer.
4. **The voice has no hands.** It talks; the work stays with the chat agent.
   In PR 1 it cannot pass anything on and says so. From PR 2 it forwards the
   operator's words (always with the literal transcript) as a chat message
   marked "by voice"; stop only on a whole-sentence "stop"; a spoken "yes" is
   never an approval.
5. **The voice's tools run in MC, not in the browser (PR 2).** When the
   realtime model calls `send_to_agent` or `get_agent_status`, the browser
   posts the call to `POST /api/v1/voice/live/tool` (admin only) with the
   call's `call_ref` from `/session`. MC checks that the call is known,
   unexpired and was opened for this very agent, rate-limits per call, caps
   lengths, and then uses the chat's own input path (`send_text`: ACP agents
   get the message with `mode="queue"`, TUI agents have it typed as a steer —
   never a cancel). The message carries the marker `[per Stimme]`, the
   operator's verbatim words (`Wortlaut: „…“`) and a note for the agent; no
   verbatim words → nothing is sent. `get_agent_status` returns a redacted
   snapshot (state, todo step, last tool title; paths cut to their last
   segment, no tool output).
   **Stop, mute, approvals (PR 4):** `stop_agent` runs only when the
   operator's last utterance, verbatim, is a stop command as a whole
   ("Stopp", "Stop", "Halt", "Abbrechen", "Stopp <this agent>"); MC re-checks
   the words itself — "Stopp den Container" is passed on, never a cancel. It
   uses the chat Stop button's path (headless: take the queue back, ACP
   `cancel`; TUI: `Escape`) and the voice says "Gestoppt" only once MC saw
   the turn end. Barge-in stays OpenAI's VAD `interrupt_response`: it cancels
   only the voice's own answer, never the agent. Mute turns the mic track off
   (the call hangs up after 5 min muted). A voice message is never typed into
   an open permission prompt or choice menu (Enter there would pick an
   option); the voice says what the agent wants and asks for a tap.
6. **Off by default** (`VOICE_LIVE_ENABLED=false`). Off or no OpenAI key =
   the endpoints answer 404 and no mic is shown. Turning it off is the undo.
7. **Amends ADR-083 decision 2 and ADR-089 §6** once accepted: the live
   voice delegates to the chat agent (not to a backend model), and live comes
   before the local voice note. Jarvis stays as it is until the operator
   decides on pausing it after two weeks of daily use (ADR-089 §6).

## Alternatives

- **Backend exchanges the SDP** (browser → MC → `/v1/realtime/calls` with
  the server key): the backend learns the `call_id` and can hang up by
  itself. Not chosen for PR 1 — an extra hop for every call setup and the
  same key isolation is reached with the client secret. Reconsidered in PR 6
  for the server-side caps (the browser can report the `call_id`, or the
  backend takes over the exchange).
- **Extend Jarvis/LiveKit** → rejected: separate brain and tools, no path
  back to the chat agent, open plugin bugs (incident 2026-09-12).
- **`gpt-live-1`** → cheaper per minute, but no tools and no VAD settings in
  client delegation; can be added later as a second transport.

## Consequences

### Positive
- Talk to any chat agent from the phone, without a desk, without new infra.
- One truth: the work and its record stay in the chat.

### Negative
- Cloud cost per minute (audio tokens; rough estimate $0.05–0.15 per talking
  minute). Since PR 6 MC measures it: the browser posts each call's token
  totals from OpenAI's `response.done`, MC books the cost in
  `voice_live_calls` with the prices in settings (`VOICE_LIVE_PRICE_*`), and
  Insights shows today, 7 days and the measured $/min. The measured value is
  added here after two weeks of use.
- Brakes (PR 6, all env settings): hang up after 120 s of silence on both
  sides (soft tone + notice 15 s before); max 20 min per call — the browser
  hangs up, MC refuses the call's tools afterwards and, when the browser can
  read OpenAI's call id from the SDP answer, MC hangs up at OpenAI itself
  (`/v1/realtime/calls/{id}/hangup`); daily budget $5.00 (local midnight
  Europe/Zurich): reached = new calls refused before OpenAI is asked, a
  running call hangs up, the mic says "Tagesbudget erreicht". OpenAI quota
  or rate limits end the call with an honest "OpenAI-Guthaben/Limit
  erreicht".
- The operator's speech goes to OpenAI. From PR 3 short, redacted progress
  digests do too; never tool output, files or keys.
- Mic only over HTTPS (the browser's rule): via the tailnet HTTPS address.

## Addendum (2026-12-15) — accepted with ADR-110; what the cloud voice hears

Accepted by operator decision E3 of
[ADR-110](110-right-hand-jarvis.md), given 2026-12-12. The decision above is unchanged; the
heading "Decision (proposed)" is kept as written. Three points are added:

1. **The agent's finished answer is read aloud through the cloud voice.**
   The Negative section says only "short, redacted progress digests" go to
   OpenAI. As built, the voice also receives the chat agent's final reply
   (shortened by MC) to speak it. For the right-hand place of ADR-110 that
   means: what Jarvis answers by voice leaves the machine as text to be
   spoken. Never sent: tool output, files, keys, card data.
2. **A notice at the mic** says so before a call starts. **Text stays
   local:** a typed question and its typed answer never reach the cloud
   voice.
3. **A spoken "yes" is never an approval** (decision 4) also holds for the
   request cards of ADR-110 §8: the voice says what is asked and asks for a
   tap.

Not decided here: a voice tool `show(kind, query)`
([ADR-113](113-chat-cards.md) §8). If it comes, it comes after the cards
measurement, through a further addendum to this ADR.

## Second addendum (2026-12-19) — the Jarvis call type ([ADR-115](115-jarvis-is-the-live-voice.md))

ADR-115 adds a second call type to this voice: **Jarvis**, a call with no
agent binding, started from the navigation mic, fixed to the active board
when it is minted. For that call type only:

1. **Decision 4 ("the voice has no hands") does not apply.** A Jarvis call
   reads and acts in-process through MC's server-side action registry. Every
   action carries a fresh operator utterance; the server classifies it as
   direct, needs confirmation, or never by voice.
2. **A spoken "yes" may confirm an action of the confirm class** — a fresh
   operator utterance that is only a yes phrase, within 30 s, single-use,
   bound to one pending action id; or a tap. Text read from chats or results
   can never confirm. **A registered request kind (ADR-110 §8) is still
   never approved by voice** — point 3 of the first addendum holds for it.
3. **Read results reach OpenAI.** Point 1 of the first addendum ("never
   sent: tool output") does not hold for a Jarvis call: what Jarvis reads in
   the areas the operator switched on is model input to the cloud voice,
   framed, masked and capped (ADR-115 §5). Areas that are off are not read.

**Unchanged:** the per-agent chat mic and its persona ("ears and mouth, not
hands"), `send_to_agent` and `stop_agent` with their transcript gating,
transport, model, budget and caps, and point 2 of the first addendum (a
notice at the mic; typed text stays local).

## References

- Files: `backend/app/services/voice_live.py`, `backend/app/services/voice_live_tools.py`,
  `backend/app/routers/voice_live.py`,
  `frontend-v2/src/components/voice/live/*`, `frontend-v2/src/components/chat/Composer.tsx`
- Related ADRs: ADR-061, ADR-082, ADR-083, ADR-089 §6, ADR-090
- OpenAI docs: guides `realtime-webrtc`, `realtime-vad`; API reference
  `realtime/client_secrets`, `realtime/calls/{call_id}/hangup`; model page `gpt-realtime-2.1`
