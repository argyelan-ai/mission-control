"use client";

/**
 * One-line text field of Style A, optionally with an icon in front (search).
 * Field colours after CopilotKit/OpenBot @63472ce (input.tsx), MIT License,
 * Copyright (c) 2026 CopilotKit — see CREDITS.md.
 *
 * Needs a name: a <label htmlFor> or `aria-label`; a placeholder is not one.
 */

import type { ComponentProps, ReactNode } from "react";
import { Input as InputPrimitive } from "@base-ui/react/input";
import { cn } from "@/lib/utils";

export function Input({ icon, className, ...props }: ComponentProps<"input"> & { icon?: ReactNode }) {
  return (
    <span
      className={cn(
        "ui-focus-within flex h-9 w-full items-center gap-2 rounded-md hairline border-ui-input bg-ui-background px-2.5 transition-colors touch:h-11",
        "has-[:disabled]:opacity-50 has-[[aria-invalid=true]]:border-ui-destructive",
        "[&>svg]:size-4 [&>svg]:shrink-0 [&>svg]:text-ui-muted-foreground",
        className,
      )}
    >
      {icon}
      <InputPrimitive className="h-full min-w-0 flex-1 bg-transparent text-sm text-ui-foreground placeholder:text-ui-muted-foreground" {...props} />
    </span>
  );
}
