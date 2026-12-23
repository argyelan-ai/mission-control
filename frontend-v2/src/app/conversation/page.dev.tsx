"use client";

/**
 * Development page of the new chat view: `/conversation?chat=<id>`, with
 * `node scripts/chat-dev/server.mjs` as the backend. The `.dev.tsx` ending
 * keeps it out of every production build, like `/ui-kit`.
 */
import dynamic from "next/dynamic";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { BASE_URL } from "@/lib/authToken";

// The unsent messages of this device are read at the first render: browser only.
const ConversationView = dynamic(() => import("@/components/conversation/ConversationView").then((m) => m.ConversationView), { ssr: false });

/** The chats of the development server, by their ids. */
function Chats() {
  const [ids, setIds] = useState<string[]>([]);
  useEffect(() => {
    fetch(`${BASE_URL}/api/v1/chat-dev/chats`).then((r) => r.json()).then(setIds, () => {});
  }, []);
  return (
    <main className="ui-scope flex min-h-dvh flex-col bg-ui-background p-4">
      {ids.map((id) => <Link key={id} href={`/conversation?chat=${encodeURIComponent(id)}`} className="flex min-h-11 items-center rounded-lg px-3 text-sm hover:bg-ui-muted">{id}</Link>)}
    </main>
  );
}

/** `&panel=380`: the chat in a panel of that width beside something else. */
function Page() {
  const query = useSearchParams();
  const chat = query.get("chat");
  const panel = Number(query.get("panel")) || null;
  const router = useRouter();
  if (!chat) return <Chats />;
  const view = <ConversationView chatId={chat} onBack={() => router.push("/conversation")} onOpenChat={(id) => router.push(`/conversation?chat=${encodeURIComponent(id)}`)} />;
  return panel ? (
    <main className="flex h-dvh justify-end">
      <aside className="h-full" style={{ width: panel }}>{view}</aside>
    </main>
  ) : (
    <main className="h-dvh">{view}</main>
  );
}

export default function ConversationDevPage() {
  return <Suspense><Page /></Suspense>;
}
