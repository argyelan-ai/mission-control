import { modelMaker } from "@/lib/modelMakers";

/**
 * The maker of a chat's model on a small neutral tile (template 24.12.2026),
 * so marks of different weight line up in a list. An unknown model keeps the
 * tile empty — never a guessed logo. Decorative: the row names the model in
 * words.
 */
export function ModelTile({ model, className = "" }: { model: string | null | undefined; className?: string }) {
  const maker = modelMaker(model);
  return (
    <span
      aria-hidden
      data-testid="model-tile"
      data-maker={maker?.key ?? "none"}
      className={`inline-flex shrink-0 items-center justify-center rounded-md border border-ui-border bg-ui-card text-ui-foreground/90 size-7 touch:size-8 ${className}`}
    >
      {maker && (
        <svg viewBox="0 0 24 24" fill="currentColor" fillRule="evenodd" className="size-[15px] touch:size-[18px]">
          {maker.paths.map((d, i) => (
            <path key={i} d={d} />
          ))}
        </svg>
      )}
    </span>
  );
}
