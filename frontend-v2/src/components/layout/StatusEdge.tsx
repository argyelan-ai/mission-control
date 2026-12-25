/**
 * Installed app on iOS 26+: the system blurs the status bar and about 40 px
 * below it, unless it finds a fixed, opaque box across the top (styles:
 * .status-edge). Takes no room and covers only the inset.
 */
export function StatusEdge() {
  return <div aria-hidden data-testid="status-edge" className="ui-scope status-edge" />;
}
