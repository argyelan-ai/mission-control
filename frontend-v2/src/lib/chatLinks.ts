/**
 * The two chat-list links that more than one door uses (the list's "New
 * chat" button and the Cmd-K commands). Dependency-free on purpose, so a
 * registry file can import it without pulling in components.
 */

/** Where "New chat" leads: an empty draft on the sessions page — the agent
 *  is chosen in a chip above the composer, the chat is made on the first
 *  send (concept "Neuer Chat", P4). No picker in between. */
export const NEW_CHAT_HREF = "/sessions?new=1";

/** The full list: agents by project, head runs with their archive, groups
 *  and the group archive — none of them rows of the side list. Reached
 *  through the search ("All chats" command); on the phone, back from any
 *  chat shows the same list. */
export const ALL_CHATS_HREF = "/sessions?all=1";
