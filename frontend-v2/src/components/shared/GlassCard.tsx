"use client";

import { forwardRef } from "react";
import { cn } from "@/lib/utils";

interface GlassCardProps extends React.HTMLAttributes<HTMLDivElement> {
  glow?: string;
}

/**
 * v3: historical name — has long since stopped being a glass card.
 * Flat surface: bg-surface, 1px border, square radii, no blur,
 * no highlight streak, no glow shadow. `glow` is accepted
 * (API compatibility) but ignored — coloured shadows are forbidden in v3.
 */
export const GlassCard = forwardRef<HTMLDivElement, GlassCardProps>(
  ({ children, className, glow: _glow, onClick, ...props }, ref) => {
    return (
      <div
        ref={ref}
        onClick={onClick}
        className={cn(
          "relative rounded-md",
          "bg-[var(--color-bg-surface)]",
          "border border-[var(--color-border)]",
          "transition-colors duration-200",
          onClick && "cursor-pointer",
          className
        )}
        {...props}
      >
        {children}
      </div>
    );
  }
);

GlassCard.displayName = "GlassCard";
