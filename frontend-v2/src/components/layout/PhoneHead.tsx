import type { ReactNode } from "react";
import { DrawerButton } from "./ChatDrawer";

/**
 * The phone's head on every page of the shell (template 24.12.2026,
 * `neu-handy`): the menu button, the page's title, the page's actions. 52 px
 * under the safe area, 44 px targets (K11), no line under it. One head for
 * all pages, so no page looks old at the top.
 *
 * The inset is the header's padding, the 52 px stand on the row inside it. Both
 * on one element cut the title off on an iPhone (seen 25.12.2026): every box
 * here is a border-box (`*` in globals.css, unlayered, so `box-content` never
 * applied) and a 59 px inset ate the whole 52 px.
 */
export function PhoneHead({ title, actions = null, testId = "phone-head" }: { title: ReactNode; actions?: ReactNode; testId?: string }) {
  return (
    <header data-testid={testId} className="ui-scope font-sans shrink-0 pt-safe text-ui-foreground">
      <div data-testid={`${testId}-row`} className="flex items-center gap-1 h-13 px-1.5">
        <DrawerButton className="text-ui-muted-foreground" />
        <h1 data-testid={`${testId}-title`} className="flex-1 min-w-0 truncate text-2xl font-semibold tracking-tight">
          {title}
        </h1>
        {actions && <div className="flex items-center shrink-0">{actions}</div>}
      </div>
    </header>
  );
}

/** A head action: 44 px, muted icon (search, new, …). */
export const HEAD_ACTION =
  "flex items-center justify-center size-11 shrink-0 rounded-md cursor-pointer text-ui-muted-foreground transition-colors hover:bg-ui-muted";
