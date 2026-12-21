import { createJSONStorage, type StateStorage } from "zustand/middleware";
import { useAuthStore } from "./auth";

/**
 * localStorage for per-user preferences (saved explorations with their
 * filter values, favorites, recent items, layouts). Each entry is keyed by
 * the signed-in principal, so on a shared browser the next user starts
 * from their own preferences, not the previous user's.
 */

function currentPrincipal(): string {
  return useAuthStore.getState().session?.principal.urn ?? "anonymous";
}

export function principalScopedKey(name: string, principal: string = currentPrincipal()): string {
  return `${name}::${principal}`;
}

const storage: StateStorage = {
  getItem: (name) => localStorage.getItem(principalScopedKey(name)),
  setItem: (name, value) => localStorage.setItem(principalScopedKey(name), value),
  removeItem: (name) => localStorage.removeItem(principalScopedKey(name)),
};

export const principalScopedStorage = createJSONStorage(() => storage);

interface ScopedStore {
  getInitialState: () => unknown;
  setState: (state: never, replace: true) => void;
  persist: { getOptions: () => { name?: string }; rehydrate: () => Promise<void> | void };
}

const scopedStores: ScopedStore[] = [];

/** Register a store persisted with `principalScopedStorage`. */
export function scopeToPrincipal(store: ScopedStore): void {
  const name = store.persist.getOptions().name;
  // Entries written before scoping cannot be attributed to a user.
  if (name) localStorage.removeItem(name);
  scopedStores.push(store);
}

/** Swap every registered store to the signed-in principal's preferences. */
export function switchPrincipalScopedStores(): void {
  for (const store of scopedStores) {
    const name = store.persist.getOptions().name;
    if (name && localStorage.getItem(principalScopedKey(name)) !== null) {
      void store.persist.rehydrate();
    } else {
      // Rehydrate would keep the previous user's state in memory.
      store.setState(store.getInitialState() as never, true);
    }
  }
}

let lastPrincipal = currentPrincipal();
useAuthStore.subscribe(() => {
  const next = currentPrincipal();
  if (next === lastPrincipal) return;
  lastPrincipal = next;
  switchPrincipalScopedStores();
});
