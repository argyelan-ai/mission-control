# ADR-120 — Speech in the chat: local by default, one interface, providers as register entries

**Status:** Accepted (operator decisions 2026-12-24: own microphone button, local first, cloud later and only when switched on)
**Date:** 2026-12-24
**Scope:** Backend/API · Backend/Services · Voice · Frontend/Chat · Frontend/Settings

## Context

The new chat has no way to speak a message or hear an answer. Two speech
services run on the operator's own machine (a speech-to-text service, see
`scripts/stt-server`; a text-to-speech service, see `scripts/tts-server`). The
shared transcription chain of the channel voice notes
(`services/voice_transcription.py`) chooses between that local service and the
OpenAI cloud **by what happens to be configured**: no `STT_BASE_URL` meant
"the cloud", without a word. For a microphone in the chat that is the wrong
default: the operator's voice would leave the machine because of a missing
setting.

## Decision

1. **Dictation and reading aloud are two separate things**, each behind one
   interface with its **providers as entries in a register**
   (`services/dictation/`, `register()`). A further provider (a cloud service
   the operator switches on) is one more entry, not a branch in the route.
2. **Local is the default.** The chat microphone asks the provider named by
   the setting `dictation_provider` (default `local`). A name that is not
   registered is **refused, never replaced** by another provider. The local
   provider talks to one address, `stt_base_url`, sends no key and has no
   other path. A cloud provider, when it comes, is chosen by the operator in
   Settings and never reached by a fall-back.
3. **The route** `POST /api/v1/chat/dictation` (login needed, users only)
   takes a recording (iPhone mp4/aac, other browsers webm/opus; the local
   service converts by file ending), checks size (`dictation_max_bytes`) and
   the length the device reports (`dictation_max_seconds`) before anyone is
   asked, and returns `{text, provider}`. The text is never sent to the chat by
   the server. The server keeps no recording: it exists in memory for the call.
   When transcription fails the answer carries a stable reason
   (`service_off`, `service_slow`, `transcription_failed`, `unreadable`, `too_long`,
   `too_large`, `unsupported_type`, `provider_unknown`) and the **device keeps
   its recording** for another try. `GET .../status` lets the microphone ask
   once before it records.
4. **The channel chain gets an explicit setting.** `STT_PROVIDER` (`local` |
   `cloud`) decides for Telegram and Slack voice notes. `local` never goes to
   the cloud, `cloud` ignores the local address, an unknown value turns voice
   notes off. **Empty keeps today's behaviour** (a local address wins, else the
   cloud with a key) so no install loses voice notes on update; it logs once
   per process which way it went and which value makes it a decision.
   *Amended 2026-12-24:* the local service runs Whisper large-v3-turbo instead
   of Parakeet. Parakeet guesses the language and cannot be told; with an
   accent, German came out in Cyrillic letters and the language setting had no
   effect on the recognition. Whisper takes the language of the request, else
   the best of `STT_LANGUAGES`. Silence is answered with an empty text, because
   Whisper invents a phrase for it. Parakeet stays as `STT_ENGINE=parakeet`.
5. The local speech service refuses recordings longer than `STT_MAX_SECONDS`
   (measured after conversion) and answers an unreadable recording with 400
   instead of a bare 500.

6. **Smoothing of the dictated text** (`POST /api/v1/chat/dictation/cleanup`,
   login needed). The raw text is already in the field; the local model removes
   fillers and false starts and keeps only the corrected version of a
   self-correction. The model comes from the app's runtime list and the
   address from the existing setting of the local model server; nothing is
   fixed and nothing outside the machine is asked. The text is data (between
   tags, the instruction is a system message, the text cannot close the tags).
   A code guard compares raw and answer and refuses an answer that lost or
   invented a number, a negation, a command, a path or a name, holds a word the
   raw text does not, or grew by more than 20 %. The answer is used within 4 s (6 s above 50 words); on any
   trouble, a switch that is off, another language than German, or a guard
   finding, the raw text is returned with the reason (`disabled`, `too_slow`,
   `model_unavailable`, `guard`, `no_answer`, `too_long`,
   `language_not_supported`). The route never fails and never stores or logs
   the text. The instruction is the measured "v3"; the guard and the
   measurement are described in the module docstrings, the invented test
   sentences are fixtures.

7. **The microphone in the message field** (`frontend-v2/src/components/conversation/`:
   `useDictation.ts` holds the one state and takes the browser and the server as
   a `Platform`; `DictationBar.tsx` is the view). It asks `GET .../status` once
   per tap, which also names `max_seconds`: the device warns at 5 minutes and
   stops and writes at that limit, so the number lives only in the setting. The
   words go to the caret and are never sent; the smoothed text replaces the
   dictated piece only while the draft is unchanged; a failed call keeps the
   recording in memory (Try again, Discard); every late answer is dropped by an
   epoch check.

8. **Reading an answer aloud** (`POST /api/v1/chat/speech`, `GET .../status`,
   login needed). Same shape as dictation: a provider register in
   `services/speech/` (`speech_provider`, default `local`; an unregistered
   name is refused, never replaced), one local provider that talks to one
   address (`tts_base_url`, the service in `scripts/tts-server`: Piper, voice
   `de_DE-thorsten-medium`, bound to loopback; the voice file is not in the
   repository and is never fetched while a request is served). The Piper
   engine is GPL-3.0 and so runs as its own process. The text of the answer
   goes in as Markdown and is **cleaned in code** before any voice sees it:
   code blocks and tables are announced ("Here is a code block with 12
   lines"), links are read by their words, paths by their file name, hashes
   as "a hash", markup and emoji dropped, abbreviations spelled out, and
   English words in German text respelled from a short measured list
   (`pronunciation.py`). The length limits (`speech_max_chars`, counted on
   what is spoken; `speech_max_input_chars`) and the login hold before the
   service is asked. The answer is a wav file, never stored. A service that is
   off or slow gives `service_off` / `service_slow`, and the button shows
   "off"; nothing else is tried. The button (`useReadAloud`, one hook with an
   injectable platform) asks nothing until it is tapped, unlocks the sound
   inside the tap (iOS), lets one answer play at a time, and stops when the
   chat is left, another chat opens, or dictation starts. Known limit: the
   voice is German; an English answer read by it is hardly understandable
   (measured with a speech recogniser). The smallest right fix is a second
   Piper voice chosen by the language of the answer, one more entry in the
   service's voice list; it is not built yet.

9. **Amended 2026-12-24 — ElevenLabs as the second dictation provider, live
   text while speaking** (operator decision: local recognition of German was
   too poor and too slow). `elevenlabs` is one more entry of the register
   (`services/dictation/elevenlabs.py`, `where: cloud`, `live: true`); the
   local one says `where: home`. **The person chooses in Settings › Dictation**
   ("At home" / "ElevenLabs (Cloud)", stored per device); every call names
   that provider (`?provider=`), nothing ever falls back to the other one.
   - The key is the secret `elevenlabs_api_key` (offered in Settings › API
     keys) and never leaves the backend: `POST .../live-token` asks ElevenLabs
     for a single-use token (15 minutes, one session, closed by ElevenLabs at
     `dictation_max_seconds`) and returns only the token and the socket
     address. Reasons: `key_missing`, `key_refused`, `quota_used_up`,
     `service_unreachable`, `service_busy`, `too_many` (per-person limit,
     `dictation_live_tokens_per_minute`), `not_live`. The status of a cloud
     provider never calls it (a call may cost money).
   - The browser streams 16 kHz PCM to `wss://api.elevenlabs.io/v1/speech-to-text/realtime`
     (`scribe_v3_live`, `commit_strategy=vad`, the chosen language; keyterms
     within 100 terms / 1000 characters when a personal word list exists —
     none exists yet). A partial transcript is grey, a committed one firm;
     nothing reaches the draft before Done, Discard leaves it as it was.
   - Billing is per second, silence included: the socket closes on Done,
     Discard, leaving or switching the chat, the app going to the background,
     an iOS audio interruption, and after 30 s without a new word.
   - A lost connection puts the words recognised so far into the field and
     keeps the recording: Keep, Recognise again (the whole recording through
     ElevenLabs' batch endpoint, never the local service) or Discard (the
     draft as before).
   - Sources: the AsyncAPI of the realtime endpoint, the token endpoint, the
     commit-strategy and keyterm guides and the error reference on
     elevenlabs.io/docs (cited in the module docstrings).
   - The unfinished local live text (pieces uploaded while speaking) is
     removed; local dictation stays record-then-write.

## Alternatives

- **Reuse `get_voice_transcriber()` for the microphone** → rejected: its cloud
  branch is the quiet detour this ADR removes.
- **Make `STT_PROVIDER` default to `local` at once** → rejected: installs that
  use the cloud today would lose voice notes on update without a message.
  The empty value keeps them working and says what it does.
- **Convert the recording in the backend (ffmpeg)** → rejected: the backend
  image has none and the local service already converts; adding it would mean
  a bigger image and a second conversion path.

## Changing it later (ADR-093)

Settings gets a block "Speech" (a later PR of this series): provider for
dictation, with "runs on: local / cloud" visible and changed only by the
operator. A new provider is one `register()` call plus its entry in that list.
Until then the setting is `DICTATION_PROVIDER` / `STT_PROVIDER` in the
environment.

## Consequences

### Positive
- The voice leaves the machine only when the operator chose a provider that
  sends it away.
- A cloud provider later does not touch the route or the client.

### Negative
- Two settings (`dictation_provider`, `stt_provider`) for two paths until the
  channel voice notes move onto the same register.
- The reported length is a device claim; the hard bound is the byte limit and,
  after conversion, the service's own limit.

## References

- `backend/app/services/dictation/`, `backend/app/routers/chat_dictation.py`
- `backend/app/services/speech/`, `backend/app/routers/chat_speech.py`, `scripts/tts-server/`
- `backend/app/services/voice_transcription.py`, `scripts/stt-server/`
- Related: ADR-091, ADR-093, ADR-107, ADR-115
