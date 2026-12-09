"use client";

/**
 * Crash isolation for content drawn from an extension point registry
 * (ADR-107 §2.7). A render error inside one entry shows one quiet card with
 * "Reload" instead of blanking the page; everything around it keeps working.
 *
 * Give it a `key` that changes with the context (for example panel id and
 * chat id) so switching chats starts a fresh boundary.
 */
import { Component, type ErrorInfo, type ReactNode } from "react";
import { AlertTriangle } from "lucide-react";
import { C } from "@/lib/colors";

interface BuildingBlockBoundaryProps {
  children: ReactNode;
  /** One sentence, already translated, e.g. "This panel hit an error". */
  message: string;
  /** Label of the retry button, already translated. */
  retryLabel: string;
  /** For the console line only (entry id). */
  entryId?: string;
}

interface State {
  failed: boolean;
  attempt: number;
}

export class BuildingBlockBoundary extends Component<BuildingBlockBoundaryProps, State> {
  state: State = { failed: false, attempt: 0 };

  static getDerivedStateFromError(): Partial<State> {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error(`[extension point] entry "${this.props.entryId ?? "?"}" failed to render`, error, info.componentStack);
  }

  private retry = () => this.setState((s) => ({ failed: false, attempt: s.attempt + 1 }));

  render() {
    if (!this.state.failed) {
      // `attempt` remounts the subtree on retry.
      return <BoundaryBody key={this.state.attempt}>{this.props.children}</BoundaryBody>;
    }
    return (
      <div
        role="alert"
        data-testid="building-block-error"
        className="flex flex-col items-center justify-center gap-3 flex-1 p-6 text-center"
      >
        <AlertTriangle size={18} style={{ color: C.textMuted }} aria-hidden="true" />
        <p className="text-sm" style={{ color: C.textSecondary }}>
          {this.props.message}
        </p>
        <button
          type="button"
          onClick={this.retry}
          className="min-h-touch px-3 rounded-lg text-sm cursor-pointer hover:bg-[var(--color-bg-hover)]"
          style={{ color: C.textPrimary }}
        >
          {this.props.retryLabel}
        </button>
      </div>
    );
  }
}

function BoundaryBody({ children }: { children: ReactNode }) {
  return <>{children}</>;
}
