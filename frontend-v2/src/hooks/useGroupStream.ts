"use client";

/**
 * useGroupStream — Live-Datenhaken eines Gruppenraums (ADR-075).
 *
 * Unlike `useChatStream` (transcript EVENTS of one CLI agent), the
 * group room hangs on comm_v2 MESSAGES: seq-ordered, from the DB, several
 * senders. The merge therefore follows the ThreadPanel pattern (dedupe via
 * `seq`), the delivery the app's SSE pattern — with polling as a safety net
 * when the stream hangs (same caution as ThreadPanel: better fetched twice
 * than silently stale).
 *
 * Honesty rule as in the sessions chat: if the stream is gone, the
 * hook claims no state — `connected: false` tells the status line that it must
 * show "status unclear" instead of inventing a plausible history.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import {
  EMPTY_GROUP_STREAM_STATE,
  type GroupMessage,
  type GroupStreamState,
} from "@/lib/groupTypes";

/** Safety net under the SSE stream: delta poll so a silent failure does not let the room
 *  freeze (cause class "running ≠ working"). */
const POLL_MS = 10_000;
const PAGE_LIMIT = 200;

export function mergeBySeq(existing: GroupMessage[], incoming: GroupMessage[]): GroupMessage[] {
  if (incoming.length === 0) return existing;
  const bySeq = new Map<number, GroupMessage>();
  for (const m of existing) if (!m.pending) bySeq.set(m.seq, m);
  for (const m of incoming) bySeq.set(m.seq, m);
  const merged = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
  // Optimistic echoes that the server has not yet confirmed stay
  // at the end — until a real message with the same text arrives.
  const settledBodies = new Set(merged.map((m) => m.body));
  const stillPending = existing.filter((m) => m.pending && !settledBodies.has(m.body));
  return [...merged, ...stillPending];
}

/** Live preview per member: what it is currently typing in the terminal before its
 *  message appears in the room (live layer A, group output). Key =
 *  agent ID. An entry disappears on empty text (finished answer,
 *  agent idle, new session) or as soon as the speaker has actually posted. */
export type GroupPreviews = Record<string, { text: string; ts: string | null }>;

export function applyGroupPreviewEvent(
  previews: GroupPreviews,
  event: string,
  data: Record<string, unknown>,
): GroupPreviews {
  if (event === "group.preview") {
    const agentId = data.agent_id as string | undefined;
    if (!agentId) return previews;
    const text = (data.text as string | undefined) ?? "";
    if (!text.trim()) {
      if (!(agentId in previews)) return previews;
      const { [agentId]: _gone, ...rest } = previews;
      return rest;
    }
    return { ...previews, [agentId]: { text, ts: (data.ts as string | null | undefined) ?? null } };
  }
  if (event === "group.message_posted") {
    const msg = data.message as { sender_type?: string; sender_id?: string | null } | undefined;
    const senderId = msg?.sender_type === "agent" ? msg.sender_id : null;
    if (!senderId || !(senderId in previews)) return previews;
    const { [senderId]: _posted, ...rest } = previews;
    return rest;
  }
  return previews;
}

interface UseGroupStreamResult {
  messages: GroupMessage[];
  /** Live-Vorschau je Mitglied (Agent-ID → Text). */
  previews: GroupPreviews;
  state: GroupStreamState;
  connected: boolean;
  loading: boolean;
  error: boolean;
  hasMoreBefore: boolean;
  send: (text: string) => Promise<void>;
  sending: boolean;
  loadOlder: () => void;
  loadingOlder: boolean;
  /** Signal for panels: version of the result document, last seen. */
  docVersion: number | null;
  refresh: () => void;
}

export function useGroupStream(groupId: string | null): UseGroupStreamResult {
  const [messages, setMessages] = useState<GroupMessage[]>([]);
  const [state, setState] = useState<GroupStreamState>(EMPTY_GROUP_STREAM_STATE);
  const [previews, setPreviews] = useState<GroupPreviews>({});
  const [connected, setConnected] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const [hasMoreBefore, setHasMoreBefore] = useState(false);
  const [sending, setSending] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);

  const latestSeq = useRef(0);
  const oldestSeq = useRef(0);

  const applyIncoming = useCallback((incoming: GroupMessage[]) => {
    if (incoming.length === 0) return;
    setMessages((prev) => {
      const merged = mergeBySeq(prev, incoming);
      const settled = merged.filter((m) => !m.pending);
      if (settled.length > 0) {
        latestSeq.current = Math.max(latestSeq.current, settled[settled.length - 1].seq);
        oldestSeq.current = oldestSeq.current === 0
          ? settled[0].seq
          : Math.min(oldestSeq.current, settled[0].seq);
      }
      return merged;
    });
  }, []);

  // Initial load — from scratch on every group change (reset like session_changed).
  useEffect(() => {
    latestSeq.current = 0;
    oldestSeq.current = 0;
    setMessages([]);
    setState(EMPTY_GROUP_STREAM_STATE);
    setPreviews({});
    setError(false);
    if (!groupId) return;
    let cancelled = false;
    setLoading(true);
    api.groups
      .messages(groupId, { limit: PAGE_LIMIT })
      .then((res) => {
        if (cancelled) return;
        setConnected(true);
        applyIncoming(res.messages);
        setHasMoreBefore(res.messages.length >= PAGE_LIMIT);
      })
      .catch(() => !cancelled && setError(true))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [groupId, applyIncoming]);

  const pullDelta = useCallback(() => {
    if (!groupId) return;
    api.groups
      .messages(groupId, { sinceSeq: latestSeq.current })
      .then((res) => {
        // A successful fetch IS the proof that the view is current —
        // no matter whether the SSE stream or the safety net underneath delivered it.
        // Previously `connected` hung solely on incoming group events;
        // in a quiet group none ever came, and the status line claimed
        // "connection lost" while everything was running (operator finding 21.08.).
        setConnected(true);
        applyIncoming(res.messages);
      })
      .catch(() => setConnected(false));
  }, [groupId, applyIncoming]);

  // SSE: messages come along directly; round/gate/doc events maintain
  // the derived state for the status line and result panel.
  useSSE(groupId ? `/api/v1/groups/${groupId}/stream` : "", {
    enabled: !!groupId,
    onEvent: (event, data) => {
      setConnected(true);
      setPreviews((p) => applyGroupPreviewEvent(p, event, data));
      switch (event) {
        case "group.message_posted": {
          const msg = data.message as GroupMessage | undefined;
          if (msg) applyIncoming([msg]);
          break;
        }
        case "group.round_started":
          setState((s) => ({
            ...s,
            roundNo: (data.round_no as number) ?? s.roundNo,
            maxRounds: (data.max_rounds as number) ?? s.maxRounds,
            pendingSpeakers: (data.pending_speakers as string[]) ?? [],
            activeSpeaker: null,
            gateQuestion: null,
          }));
          break;
        case "group.turn_started":
          setState((s) => ({ ...s, activeSpeaker: (data.speaker as string) ?? null }));
          break;
        case "group.round_completed":
          setState((s) => ({
            ...s,
            pendingSpeakers: [],
            activeSpeaker: null,
            lastRoundCostUsd: (data.cost_usd as number) ?? s.lastRoundCostUsd,
          }));
          break;
        case "group.doc_updated":
          setState((s) => ({ ...s, docVersion: (data.version as number) ?? s.docVersion }));
          break;
        case "group.gate_requested":
          setState((s) => ({ ...s, gateQuestion: (data.question as string) ?? "" }));
          break;
        case "group.status_changed":
          setState((s) => ({
            ...s,
            pendingSpeakers: [],
            activeSpeaker: null,
            gateQuestion: data.status === "waiting_gate" ? s.gateQuestion : null,
          }));
          break;
        default:
          break;
      }
    },
    onError: () => setConnected(false),
  });

  // Polling safety net. Deliberately keeps running even with an existing SSE stream (cheap,
  // deduplicated via seq) — a silently dead stream would otherwise look like
  // a quiet group.
  useEffect(() => {
    if (!groupId || error) return;
    const id = setInterval(pullDelta, POLL_MS);
    return () => clearInterval(id);
  }, [groupId, error, pullDelta]);

  const send = useCallback(
    async (text: string) => {
      const body = text.trim();
      if (!groupId || !body || sending) return;
      setSending(true);
      // Optimistic echo: the own message stands in the room immediately, clearly
      // marked as "in transit" — the server assigns the real seq.
      const echo: GroupMessage = {
        id: `pending-${Date.now()}`,
        thread_id: "",
        seq: Number.MAX_SAFE_INTEGER,
        sender_type: "user",
        sender_id: null,
        message_type: "message",
        body,
        mentions: [],
        created_at: new Date().toISOString(),
        pending: true,
      };
      setMessages((prev) => [...prev, echo]);
      try {
        const posted = await api.groups.postMessage(groupId, body);
        applyIncoming([posted]);
      } catch {
        setMessages((prev) => prev.filter((m) => m.id !== echo.id));
        throw new Error("send_failed");
      } finally {
        setSending(false);
      }
    },
    [groupId, sending, applyIncoming],
  );

  const loadOlder = useCallback(() => {
    if (!groupId || loadingOlder || oldestSeq.current <= 1) return;
    setLoadingOlder(true);
    api.groups
      .messages(groupId, { limit: PAGE_LIMIT })
      .then((res) => {
        applyIncoming(res.messages);
        setHasMoreBefore(false);
      })
      .catch(() => {})
      .finally(() => setLoadingOlder(false));
  }, [groupId, loadingOlder, applyIncoming]);

  const value = useMemo<UseGroupStreamResult>(
    () => ({
      messages,
      previews,
      state,
      connected,
      loading,
      error,
      hasMoreBefore,
      send,
      sending,
      loadOlder,
      loadingOlder,
      docVersion: state.docVersion,
      refresh: pullDelta,
    }),
    [messages, previews, state, connected, loading, error, hasMoreBefore, send, sending, loadOlder, loadingOlder, pullDelta],
  );

  return value;
}
