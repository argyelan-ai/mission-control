"use client";

import { useContext, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/foundation/Button";
import { useOverflows } from "@/hooks/useOverflows";
import { cn } from "@/lib/utils";
import { Grown } from "./useFollow";
import { useHold } from "./useHold";

/** Shortens long content; the button appears only when something is cut off. */
export function Clamp({ children, more, less, lines = "max-h-60", className }: { children: ReactNode; more: string; less: string; lines?: string; className?: string }) {
  const [open, setOpen] = useState(false);
  const { ref, overflows } = useOverflows<HTMLDivElement>(children);
  const id = useId();
  const hold = useHold();
  const box = useRef<HTMLDivElement>(null);
  const grown = useContext(Grown);
  useLayoutEffect(grown, [grown, overflows]);
  return (
    <div ref={box} className={className}>
      <div id={id} ref={ref} className={cn("min-w-0", !open && `${lines} overflow-hidden`)}>
        {children}
      </div>
      {overflows || open ? (
        <Button variant="ghost" size="sm" className="mt-1 -ml-2.5 touch:-ml-3" aria-expanded={open} aria-controls={id} onClick={(e) => hold(open ? e.currentTarget : box.current, () => setOpen(!open))}>
          {open ? less : more}
        </Button>
      ) : null}
    </div>
  );
}
