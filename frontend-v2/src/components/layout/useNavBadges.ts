"use client";

import { useMemo } from "react";
import { useWaitingCount } from "@/hooks/useWaitingCount";
import { needsYouCount, type NavBadgeCounts } from "@/lib/navBadges";
import { useChatList } from "./useChatList";
import { useLiveWaiting } from "./useLiveSteps";

/** The navigation's numbers, each for its own row (lib/navBadges.ts). Reads
 *  only queries the list and the inbox already hold — no request of its own. */
export function useNavBadges(): NavBadgeCounts {
  const inbox = useWaitingCount();
  const chats = useChatList();
  const entries = useMemo(() => [...chats.waiting, ...chats.today, ...chats.earlier], [chats.waiting, chats.today, chats.earlier]);
  const live = useLiveWaiting(entries);
  return { waiting: needsYouCount(chats, live), olderWaiting: chats.olderWaiting, inbox };
}
