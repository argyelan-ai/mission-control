import { create } from "zustand";

/**
 * The phone's chat drawer state — the one source for "is the menu open"
 * (components/layout/ChatDrawer.tsx). It lives outside React context so a page
 * that renders the shell itself (the sessions page renders <AppShell>) can open
 * it too: the browser's back from an open chat (Safari's edge swipe) opens
 * this drawer instead of the old full-screen chats list.
 *
 * Not persisted: every shell mount starts closed (MobileNavProvider resets it).
 */
type ChatDrawerState = {
  open: boolean;
  /** The chat URL the drawer stands in front of. Set when the phone's back
   *  left a chat for the list entry behind it — the drawer now plays that
   *  list. Dismissing the drawer without a pick (scrim, Esc, swipe) goes
   *  forward to this chat again, so the next back swipe opens the drawer
   *  again instead of leaving the chats. */
  returnTo: string | null;
  /** How many drawer buttons (sidebar icons) are on screen. The edge swipe
   *  only opens the drawer where the page itself offers that button. */
  menuButtons: number;
  setOpen: (open: boolean) => void;
  openForBack: (returnTo: string) => void;
  /** Close without a pick; returns where to go back to, if anywhere. */
  dismiss: () => string | null;
  registerMenuButton: () => () => void;
  reset: () => void;
};

export const useChatDrawerStore = create<ChatDrawerState>()((set, get) => ({
  open: false,
  returnTo: null,
  menuButtons: 0,
  setOpen: (open) =>
    set((s) => (s.open === open && (open || s.returnTo === null) ? s : { open, returnTo: open ? s.returnTo : null })),
  openForBack: (returnTo) => set({ open: true, returnTo }),
  dismiss: () => {
    const { returnTo } = get();
    set({ open: false, returnTo: null });
    return returnTo;
  },
  registerMenuButton: () => {
    set((s) => ({ menuButtons: s.menuButtons + 1 }));
    return () => set((s) => ({ menuButtons: Math.max(0, s.menuButtons - 1) }));
  },
  reset: () => set({ open: false, returnTo: null }),
}));
