"""JarvisBrain — text mode with OpenAI function calling (ADR-061).

The voice channel uses the LiveKit realtime model (speech in, speech out).
Text channels (Telegram) have no realtime model — they need a
classic chat-completions loop with function calling:

1. Send system prompt (channel-specific persona) + history + user text to OpenAI.
2. If the model answers with tool_calls → run each via ``jarvis_core.tools.dispatch``,
   append the result as a ``role:"tool"`` message, ask again.
3. If plain text comes back → that is the final answer.

Deliberately uses ``httpx`` directly against the OpenAI REST API instead of the
``openai`` SDK — the backend already has ``httpx``, so no new heavyweight
dependency (+ lock regeneration) is added. In tests a mocked HTTP client is
injected; there are never real API calls.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from jarvis_core import tools as jtools
from jarvis_core.channels import Channel

logger = logging.getLogger("jarvis_core.brain")

OPENAI_BASE_URL = "https://api.openai.com/v1"


@dataclass
class BrainResult:
    """Result of a ``JarvisBrain.respond`` call."""

    text: str
    #: Executed tool calls: [{"name", "arguments", "result"}]. For the
    #: confirmation echo ("Task #42 created") in the caller.
    actions: list[dict[str, Any]] = field(default_factory=list)
    #: New conversation turns (user + assistant, without system/tool intermediate steps)
    #: that the caller can append to the history and persist.
    new_turns: list[dict[str, str]] = field(default_factory=list)


class JarvisBrain:
    """Text-mode brain for one channel.

    Args:
        api_key: OpenAI API-Key.
        model: Chat-Modell (z.B. ``gpt-4o-mini``).
        client: ``mc_client``-artiges Objekt (die Tool-Koroutinen).
        channel: aktiver ``Channel`` (bestimmt verfuegbare Tools + Persona).
        system_prompt: fertige Persona-Instruktionen (aus ``persona.build_instructions``).
        http_client: optionaler ``httpx.AsyncClient`` (Tests injizieren einen Mock).
        max_tool_iters: Sicherheitslimit gegen Endlos-Tool-Loops.
        base_url: OpenAI-Basis-URL (fuer Tests/Proxys uebersteuerbar).
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        client,
        channel: Channel,
        system_prompt: str,
        http_client: httpx.AsyncClient | None = None,
        max_tool_iters: int = 5,
        base_url: str = OPENAI_BASE_URL,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._client = client
        self._channel = channel
        self._system_prompt = system_prompt
        self._http = http_client
        self._owns_http = http_client is None
        self._max_tool_iters = max_tool_iters
        self._base_url = base_url.rstrip("/")

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=60.0)
            self._owns_http = True
        return self._http

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    async def _chat_completion(
        self, messages: list[dict[str, Any]], tool_choice: str = "auto"
    ) -> dict[str, Any]:
        http = await self._get_http()
        resp = await http.post(
            f"{self._base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={
                "model": self._model,
                "messages": messages,
                "tools": jtools.openai_tool_schemas(self._channel),
                "tool_choice": tool_choice,
            },
        )
        resp.raise_for_status()
        return resp.json()

    async def respond(
        self, user_text: str, history: list[dict[str, str]] | None = None
    ) -> BrainResult:
        """Answers a user message, running any needed tool calls.

        ``history`` is a list of ``{"role", "content"}`` turns (user/assistant)
        from previous rounds. Tool intermediate steps are NOT added to the
        history — only the visible user/assistant turns.
        """
        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system_prompt}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user_text})

        actions: list[dict[str, Any]] = []

        for _ in range(self._max_tool_iters):
            data = await self._chat_completion(messages)
            choices = data.get("choices") or []
            if not choices:
                logger.warning("OpenAI returned no choices: %s", data)
                break
            message = choices[0].get("message") or {}
            tool_calls = message.get("tool_calls") or []

            if not tool_calls:
                text = (message.get("content") or "").strip()
                return BrainResult(
                    text=text,
                    actions=actions,
                    new_turns=[
                        {"role": "user", "content": user_text},
                        {"role": "assistant", "content": text},
                    ],
                )

            # The assistant message with the tool_calls must come BEFORE the tool results.
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": tool_calls,
                }
            )

            for call in tool_calls:
                fn = call.get("function") or {}
                name = fn.get("name") or ""
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    logger.warning("Bad tool arguments for %s: %r", name, raw_args)
                    args = {}
                result = await jtools.dispatch(name, self._client, self._channel, args)
                actions.append({"name": name, "arguments": args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        # Tool iteration limit reached — force a final answer: tool_choice="none"
        # forbids the model another tool call, otherwise it could request tools
        # endlessly and the operator would never get text.
        logger.warning("JarvisBrain hit max_tool_iters=%d", self._max_tool_iters)
        data = await self._chat_completion(messages, tool_choice="none")
        message = (data.get("choices") or [{}])[0].get("message") or {}
        text = (message.get("content") or "").strip()
        return BrainResult(
            text=text,
            actions=actions,
            new_turns=[
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": text},
            ],
        )


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str,
    api_key: str,
    model: str,
    http_client: httpx.AsyncClient | None = None,
    base_url: str = OPENAI_BASE_URL,
) -> str:
    """Transcribes audio via the OpenAI transcription API.

    Telegram voice notes are ogg/opus — the OpenAI transcription API
    accepts ogg directly, so no ffmpeg conversion is needed.

    Raises on HTTP errors (the caller catches and reports to the operator).
    """
    own = http_client is None
    http = http_client or httpx.AsyncClient(timeout=60.0)
    try:
        resp = await http.post(
            f"{base_url.rstrip('/')}/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            data={"model": model},
            files={"file": (filename, audio_bytes, "audio/ogg")},
        )
        resp.raise_for_status()
        return (resp.json().get("text") or "").strip()
    finally:
        if own:
            await http.aclose()
