/**
 * Whether a dictation holds the microphone, or is asking for it, anywhere in
 * the page. Reading aloud must not start then: the microphone would record it.
 */
import { useSyncExternalStore } from "react";

const owners = new Set<object>();
const subs = new Set<() => void>();

export function setListening(owner: object, on: boolean): void {
  if (owners.has(owner) === on) return;
  if (on) owners.add(owner);
  else owners.delete(owner);
  subs.forEach((cb) => cb());
}

export const isListening = (): boolean => owners.size > 0;

const subscribe = (cb: () => void) => {
  subs.add(cb);
  return () => void subs.delete(cb);
};

export const useListening = (): boolean => useSyncExternalStore(subscribe, isListening, () => false);
