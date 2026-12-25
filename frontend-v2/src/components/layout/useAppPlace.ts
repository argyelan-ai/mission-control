"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { rememberPage } from "@/lib/appStart";
import { CHATS_HREF, CHAT_ENTRY_PARAM, isPhoneViewport, onListBehind, standOnList, takeDirectLoad } from "@/lib/chatHistory";

/** Pages that are no place to stand on the list from: the list itself, and
 *  the doors before the app (sign-in, first setup). */
const NO_LIST_BENEATH = new Set([CHATS_HREF, "/login", "/setup"]);

function here(): string {
  const url = new URL(window.location.href);
  url.searchParams.delete(CHAT_ENTRY_PARAM);
  const query = url.searchParams.toString();
  return `${url.pathname}${query ? `?${query}` : ""}`;
}

/**
 * Where the app stands, for the next start and for back (ADR-102, amended
 * 24.12.2026; lib/appStart.ts, lib/chatHistory.ts):
 *
 * - The page on screen is remembered on every route change and when the app
 *   goes to the background — the moment before iOS may end it.
 * - A page loaded straight (a start that brings it back, a typed address, a
 *   link from outside) stands on the chat list on the phone: back and the
 *   edge swipe lead there, not out of the app. The chat pages settle their
 *   own arrival first (their effects run before this one).
 * - Back onto such a list entry shows the list.
 */
export function useAppPlace(pathname: string | null): void {
  const router = useRouter();

  useEffect(() => onListBehind(() => router.replace(CHATS_HREF, { scroll: false })), [router]);

  useEffect(() => {
    if (!pathname) return;
    if (takeDirectLoad() && isPhoneViewport() && !NO_LIST_BENEATH.has(pathname)) standOnList(here());
  }, [pathname]);

  useEffect(() => {
    if (pathname) rememberPage(here());
  }, [pathname]);

  useEffect(() => {
    const leave = () => {
      if (document.visibilityState === "hidden") rememberPage(here());
    };
    const hide = () => rememberPage(here());
    document.addEventListener("visibilitychange", leave);
    window.addEventListener("pagehide", hide);
    return () => {
      document.removeEventListener("visibilitychange", leave);
      window.removeEventListener("pagehide", hide);
    };
  }, []);
}
