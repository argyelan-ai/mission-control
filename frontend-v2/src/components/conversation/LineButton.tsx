import { Button, type ButtonProps } from "@/components/foundation/Button";
import { cn } from "@/lib/utils";

/**
 * A button with words that stands in a line of text. The words can be long in
 * one language and the letters very large: then it breaks into lines itself,
 * and never pushes anything over the edge of the screen. In a very narrow place
 * 44 px are still enough for a finger: the room is for the words.
 */
export const LineButton = ({ variant = "ghost", size = "sm", className, ...props }: ButtonProps) => (
  <Button variant={variant} size={size} className={cn("h-auto max-w-full min-w-0 shrink text-left whitespace-normal text-ui-foreground wrap-anywhere @max-[16rem]:px-2 @max-[16rem]:touch:min-h-[44px] @max-[16rem]:touch:px-2", size === "md" ? "min-h-9" : "min-h-7", className)} {...props} />
);
