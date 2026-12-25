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
import { Ring } from "@/components/foundation/Indicators";
import { Button } from "@/components/foundation/Button";
import { api } from "@/lib/api";
import { draftTransport } from "@/lib/chatCore/draftTransport";
import { IconDots } from "@tabler/icons-react";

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

function DraftView() {
  const router = useRouter();
  const agents = Number(useSearchParams().get("agents")) || 1;
  const [agent, setAgent] = useState("a1");
  const lead = agents > 1 ? <div className="flex gap-2">{["a1", "a2"].slice(0, agents).map((a) => <Button key={a} variant={a === agent ? "secondary" : "ghost"} size="sm" onClick={() => setAgent(a)}>{`With ${a}`}</Button>)}</div> : undefined;
  return <ConversationView key={agent} chatId={`new-${agent}`} onBack={() => router.push("/conversation")} onOpenChat={(id) => router.replace(`/conversation?chat=${encodeURIComponent(id)}`)} draft={{ transport: () => draftTransport({ agentId: agent, create: (id) => api.chatRecord.createChat(agent, { core: true, id }) }), lead }} />;
}

/** `&panel=380`: the chat in a panel of that width beside something else. */
function Page() {
  const query = useSearchParams();
  const chat = query.get("chat");
  const panel = Number(query.get("panel")) || null;
  const router = useRouter();
  // `?draft=1`: "New chat" as it is on /sessions?new=1 with the core on (the agent is the dev server's "empty" chat).
  if (query.get("draft")) return <main className="h-dvh"><DraftView /></main>;
  if (!chat) return <Chats />;
  // `&pill=1`: a stand-in for the header's right side (context ring + menu), to look at its measures.
  const actions = query.get("pill") ? <><Button variant="ghost" size="icon" aria-label="Context" className="size-11 rounded-full"><Ring pct={69} /></Button><Button variant="ghost" size="icon" aria-label="More" className="size-11 rounded-full"><IconDots aria-hidden className="size-5" /></Button></> : undefined;
  const view = <ConversationView actions={actions} chatId={chat} onBack={() => router.push("/conversation")} onOpenChat={(id) => router.push(`/conversation?chat=${encodeURIComponent(id)}`)} />;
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
