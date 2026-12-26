"use client";

import { useCallback, useEffect, useState } from "react";
import { computerRefusal, listPlaceFiles, type PlaceFileList } from "@/lib/chatCore/computer";

export interface PlaceFilesState {
  status: "idle" | "loading" | "ready" | "failed";
  list: PlaceFileList | null;
  reason: string | null;
}

const IDLE: PlaceFilesState = { status: "idle", list: null, reason: null };

/**
 * The files of the chat's own folder (`GET …/computer/files`): read when the
 * list opens, and again when `refreshKey` changes (a turn ended while it is
 * open) or `reload()` is called. Nothing is read while it is closed.
 */
export function usePlaceFiles(chatId: string, active: boolean, refreshKey = 0) {
  const [state, setState] = useState<PlaceFilesState>(IDLE);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  useEffect(() => {
    if (!active || !chatId) {
      setState((s) => (s.status === "idle" ? s : IDLE));
      return;
    }
    const abort = new AbortController();
    let live = true;
    setState((s) => (s.list ? { status: "ready", list: s.list, reason: null } : { status: "loading", list: null, reason: null }));
    listPlaceFiles(chatId, abort.signal).then(
      (list) => {
        if (live) setState({ status: "ready", list, reason: null });
      },
      (error) => {
        if (live) setState({ status: "failed", list: null, reason: computerRefusal(error) });
      },
    );
    return () => {
      live = false;
      abort.abort();
    };
  }, [chatId, active, refreshKey, nonce]);
  return { ...state, reload };
}
