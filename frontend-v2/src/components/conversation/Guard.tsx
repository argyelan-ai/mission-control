"use client";

/**
 * One broken part never closes the chat: what cannot be drawn says so in its
 * place, and everything around it goes on. A new `of` (the part has changed)
 * is a new try.
 */
import { Component, type ReactNode } from "react";

interface Props {
  of: unknown;
  /** What stands there instead. */
  instead: ReactNode;
  children: ReactNode;
}

export class Guard extends Component<Props, { failed: boolean; of: unknown }> {
  state = { failed: false, of: this.props.of };
  static getDerivedStateFromError = () => ({ failed: true });
  static getDerivedStateFromProps = (props: Props, state: { of: unknown }) => (props.of === state.of ? null : { failed: false, of: props.of });
  componentDidCatch(error: unknown) {
    console.error("chat: a part could not be shown", error);
  }
  render() {
    return this.state.failed ? this.props.instead : this.props.children;
  }
}
