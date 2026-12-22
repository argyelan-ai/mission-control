"use client";

import { useId, useState, type ReactNode } from "react";
import { Button } from "@/components/foundation/Button";
import { useOverflows } from "@/hooks/useOverflows";
import { cn } from "@/lib/utils";

/** Shortens long content; the button appears only when something is cut off. */
export function Clamp({ children, more, less, lines = "max-h-60", className }: { children: ReactNode; more: string; less: string; lines?: string; className?: string }) {
  const [open, setOpen] = useState(false);
  const { ref, overflows } = useOverflows<HTMLDivElement>(children);
  const id = useId();
  return (
    <div className={className}>
      <div id={id} ref={ref} className={cn("min-w-0", !open && `${lines} overflow-hidden`)}>
        {children}
      </div>
      {overflows || open ? (
        <Button variant="ghost" size="sm" className="mt-1 -ml-2.5 touch:-ml-3" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
          {open ? less : more}
        </Button>
      ) : null}
    </div>
  );
}
