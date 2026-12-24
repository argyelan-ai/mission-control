/** The sign of each kind of step: the chain and the chat list use these, nowhere else. */
import { IconBrain, IconFileText, IconHandStop, IconInfoCircle, IconMessage, IconPencil, IconSearch, IconTerminal2, IconTool, IconUsers, IconWorld, type Icon } from "@tabler/icons-react";
import type { StepKind } from "@/lib/chatCore/steps";

export const STEP_ICON: Record<StepKind, Icon> = {
  think: IconBrain,
  say: IconMessage,
  read: IconFileText,
  search: IconSearch,
  edit: IconPencil,
  command: IconTerminal2,
  web: IconWorld,
  agent: IconUsers,
  ask: IconHandStop,
  note: IconInfoCircle,
  tool: IconTool,
};
