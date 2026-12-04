"use client";

import { create } from "zustand";
import { persist } from "zustand/middleware";
import type { Board } from "./types";

// ── Notification Store ─────────────────────────────────────────────────────────

export type NotificationType = "success" | "error" | "warning" | "info";

export interface AppNotification {
  id: string;
  type: NotificationType;
  message: string;
  timestamp: Date;
  persistent: boolean;
  dismissed: boolean;
}

interface NotificationState {
  notifications: AppNotification[];
  addNotification: (n: { type: NotificationType; message: string; persistent: boolean }) => void;
  dismissNotification: (id: string) => void;
  clearNotifications: () => void;
}

export const useNotificationStore = create<NotificationState>((set, get) => ({
  notifications: [],

  addNotification: ({ type, message, persistent }) => {
    const now = Date.now();
    // Deduplizierung: gleiche message+type innerhalb 3s ignorieren
    const recent = get().notifications.find(
      (n) => !n.dismissed && n.type === type && n.message === message && now - n.timestamp.getTime() < 3000
    );
    if (recent) return;

    const id = `notif-${now}-${Math.random().toString(36).slice(2, 7)}`;
    set((s) => ({
      notifications: [
        ...s.notifications,
        { id, type, message, timestamp: new Date(), persistent, dismissed: false },
      ],
    }));
  },

  dismissNotification: (id) =>
    set((s) => ({
      notifications: s.notifications.map((n) => (n.id === id ? { ...n, dismissed: true } : n)),
    })),

  clearNotifications: () =>
    set({ notifications: [] }),
}));

export interface AuthUser {
  id: string;
  email: string;
  name: string;
  role: string;
}

interface AppState {
  // Active board
  activeBoardId: string | null;
  setActiveBoardId: (id: string | null) => void;

  // Sidebar
  sidebarCollapsed: boolean;
  toggleSidebar: () => void;

  // Command palette
  commandPaletteOpen: boolean;
  setCommandPaletteOpen: (open: boolean) => void;

  // Board data (cached from API)
  boards: Board[];
  setBoards: (boards: Board[]) => void;

  // Auth
  currentUser: AuthUser | null;
  setCurrentUser: (user: AuthUser | null) => void;
}

export const useAppStore = create<AppState>()(
  persist(
    (set) => ({
      activeBoardId: null,
      setActiveBoardId: (id) => set({ activeBoardId: id }),

      sidebarCollapsed: false,
      toggleSidebar: () => set((s) => ({ sidebarCollapsed: !s.sidebarCollapsed })),

      commandPaletteOpen: false,
      // No-op when nothing changes: zustand notifies every subscriber on each
      // set(), and pages that read the store without a selector re-render.
      // The global Esc shortcut calls this on EVERY Esc press — an idle
      // re-render of the whole page in the middle of that key press is what
      // made open dialogs miss a real Esc (see hooks/useEscapeKey.ts).
      setCommandPaletteOpen: (open) =>
        set((s) => (s.commandPaletteOpen === open ? s : { commandPaletteOpen: open })),

      boards: [],
      setBoards: (boards) => set({ boards }),


      currentUser: null,
      setCurrentUser: (currentUser) => set({ currentUser }),
    }),
    {
      name: "mc-app-state",
      partialize: (state) => ({
        activeBoardId: state.activeBoardId,
        sidebarCollapsed: state.sidebarCollapsed,
      }),
    }
  )
);
