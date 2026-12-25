"use client";

/**
 * Button of Style A. Adapted from CopilotKit/OpenBot @63472ce
 * (app/src/components/ui/button.tsx), MIT License, Copyright (c) 2026
 * CopilotKit — see CREDITS.md. Changed: `ui-` tokens, only the variants in
 * use, the one focus ring of `.ui-scope`, 44 px on touch.
 *
 * One `primary` per screen (DESIGN.md K11). An icon-only button needs an
 * `aria-label`.
 */

import { Button as ButtonPrimitive } from "@base-ui/react/button";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex shrink-0 items-center justify-center rounded-md text-sm font-semibold whitespace-nowrap select-none transition-[color,background-color,scale,opacity] duration-150 ease-[cubic-bezier(0.23,1,0.32,1)] active:scale-[0.97] disabled:pointer-events-none disabled:opacity-50 touch:min-h-11 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-4",
  {
    variants: {
      variant: {
        primary: "bg-ui-primary text-ui-primary-foreground hover:bg-ui-primary/80",
        secondary: "bg-ui-secondary text-ui-foreground hover:bg-ui-muted aria-expanded:bg-ui-muted",
        outline: "hairline bg-ui-background font-medium text-ui-foreground hover:bg-ui-muted aria-expanded:bg-ui-muted",
        // Only for what destroys something for good (DESIGN.md K6: red once).
        destructive: "bg-ui-destructive text-ui-primary-foreground hover:bg-ui-destructive/85",
        ghost: "font-medium text-ui-muted-foreground hover:bg-ui-muted hover:text-ui-foreground aria-expanded:bg-ui-muted aria-expanded:text-ui-foreground aria-pressed:bg-ui-muted aria-pressed:text-ui-foreground",
      },
      size: {
        md: "h-9 gap-1.5 px-3",
        sm: "h-7 gap-1 px-2.5 touch:px-3",
        icon: "size-8 touch:min-w-11",
        "icon-sm": "size-7 touch:min-w-11",
      },
    },
    defaultVariants: { variant: "secondary", size: "md" },
  },
);

export type ButtonProps = Omit<ButtonPrimitive.Props, "className"> &
  VariantProps<typeof buttonVariants> & { className?: string };

export function Button({ className, variant, size, render, nativeButton = render === undefined, ...props }: ButtonProps) {
  // `render` usually swaps in a link; Base UI then has to add the button role itself.
  return (
    <ButtonPrimitive className={cn(buttonVariants({ variant, size }), className)} render={render} nativeButton={nativeButton} {...props} />
  );
}
