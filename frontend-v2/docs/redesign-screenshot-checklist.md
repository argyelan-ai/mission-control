# Redesign — Screenshot checklist

> Inventory of all pages, panels and pop-ups of frontend-v2.
> Goal: every view is photographed **before/after** — overlays also in their
> **opened state**. Trigger column = how the panel is opened in the screenshot
> script. As of: 2026-07-17, branch `feat/frontend-v3-redesign`.

Status legend: ☐ open · ☑ photographed

## 1. Pages (routes)

| Status | Route | View | Notes |
|---|---|---|---|
| ☐ | `/login` | Login | without auth |
| ☐ | `/` | Homepage / overview | SystemHealthSection, PipelineView, ActivityFeed |
| ☐ | `/tasks` | Kanban board | Lanes inbox/in_progress/review/done |
| ☐ | `/inbox` | Inbox | |
| ☐ | `/agents` | Agent grid | AgentCards |
| ☐ | `/agents/[id]` | Agent detail | Tabs incl. CliTerminalTab (xterm) |
| ☐ | `/agents/wizard` | Agent wizard | multi-step (steps/) |
| ☐ | `/office` | Office | Live view of agents |
| ☐ | `/sessions` | Sessions | StructuredSessionView |
| ☐ | `/insights` | Insights | Charts (recharts) |
| ☐ | `/schedule` | Schedule/cron list | |
| ☐ | `/schedule/[jobId]` | Job detail | |
| ☐ | `/memory` | Memory/notes | |
| ☐ | `/memory/graph` | Memory graph | react-force-graph-2d |
| ☐ | `/repos` | Repos | |
| ☐ | `/files` | Files | |
| ☐ | `/loops` | Loops | |
| ☐ | `/skills` | Skills | SkillMatrix |
| ☐ | `/bench` | Bench | |
| ☐ | `/runtimes` | Runtimes | |
| ☐ | `/settings` | Settings | SettingsNav, CliToolsSection |

## 2. Global overlays (shell)

| Status | Panel | Trigger | Notes |
|---|---|---|---|
| ☐ | CommandPalette | `⌘K` / `Ctrl+K` | cmdk, global in AppShell |
| ☐ | TaskDetailPanel (SlideOver) | Click on task card | SlideOverPanel on the right |
| ☐ | CreateTaskModal | "New task" button | ResponsiveModal |
| ☐ | RuntimeSwitchModal | Runtime switch (RuntimePill) | |
| ☐ | BindAgentModal | Bind agent to task | |
| ☐ | WorkspaceSwitcher-Dropdown | Click on switcher in sidebar | Radix Dropdown |
| ☐ | MobileNav-Drawer | Hamburger (viewport <768px) | Mobile only |
| ☐ | VoiceWidget | Floating voice button | Overlay + cards |
| ☐ | VoicePreviewSheet | from VoiceWidget | Sheet |
| ☐ | Toasts (sonner) | any action | ToastRenderer |

## 3. Task detail tabs (in the SlideOver)

| Status | Tab/Panel | Notes |
|---|---|---|
| ☐ | Comments (TaskComments/CommentCard) | |
| ☐ | History (TaskTimeline/TaskHistory) | |
| ☐ | Deliverables (DeliverablesTab/DeliverableCard) | |
| ☐ | Workspace (WorkspaceTab, DirectoryBrowser, FilePreview) | |
| ☐ | E2E (E2ETab) | |
| ☐ | Git (GitPanel, GitInfoBox) | |
| ☐ | Transcript (TaskTranscript) | |
| ☐ | References (TaskReferences) + ProjectReferencesDialog | |
| ☐ | ReflectionForm | |

## 4. Area panels & dialogs

| Status | Panel/Dialog | Area | Trigger |
|---|---|---|---|
| ☐ | ActivityHistoryPanel | Homepage | Click on activity entry |
| ☐ | JobModal | Schedule | "New job" / edit job |
| ☐ | CreateLoopDialog | Loops | "New loop" |
| ☐ | LoopDetailPanel | Loops | Click on loop |
| ☐ | ImportRepoDialog | Repos | "Import repo" |
| ☐ | RepoDetailPanel | Repos | Click on repo |
| ☐ | FilePreviewPanel | Files | Click on file |
| ☐ | DeleteFilesDialog | Files | Delete action |
| ☐ | PurgeTrashDialog | Files/Trash | "Empty trash" |
| ☐ | FilesActionBar | Files | appears on selection |
| ☐ | NoteSidePanel | Memory | Click on note |
| ☐ | AttachmentPanel | Memory | Open attachment |
| ☐ | AttachmentLightbox | Memory | Click on image attachment |
| ☐ | VaultReadingPanel | Vault/Memory | Click on entry |
| ☐ | ConfirmDeleteModal | Vault | Delete action |
| ☐ | MCPAddServerModal | Settings/MCP | "Add server" |
| ☐ | BrowserLiveView | Office/Tasks | Live browser stream |
| ☐ | Agent context menu | Agents | Dropdown on AgentCard |
| ☐ | SparkRecipeSwitcher | misc. | Switcher dropdown |

## 5. States to photograph as well

- ☐ Sidebar: normal / hover / active entry
- ☐ StatusBar: with running agents vs. empty
- ☐ StatusDot-Varianten (online/busy/error/offline)
- ☐ Empty states at least 1× (e.g. empty inbox)
- ☐ Loading states (skeletons) at least 1×
- ☐ Mobile view (390×844): Home, Tasks, MobileNav open, TaskDetailPanel
- ☐ Focus ring visible (keyboard navigation, `:focus-visible`)

## 6. Technical notes for the script

- Local base URL: `http://127.0.0.1:3000` (Docker frontend) — **not**
  `localhost` (IPv6 conflict with a foreign next-server on `:3000`).
- Auth: `localStorage.setItem("mc_auth_token", …)` before navigation
  (pattern from `scripts/mobile-screenshot.ts`, `MC_TOKEN` env).
- `waitUntil: "domcontentloaded"` + fixed wait time — `networkidle` is
  never reached because of websockets/polling.
- Viewports: Desktop 1600×1000, Mobile 390×844.
