import { lazy, type ComponentType } from 'react';

const RELOAD_GUARD_KEY = 'bee_chunk_reload_at';

/**
 * Wrap React.lazy with automatic one-shot recovery when a hashed chunk fails to
 * fetch right after a backend/Watchtower update (stale index.html referencing a
 * replaced asset hash). Guards with a 15-second sessionStorage cooldown so a
 * genuine offline error never causes an infinite reload loop.
 */
export function lazyWithRetry<T extends ComponentType<any>>(
  loader: () => Promise<{ default: T }>,
) {
  return lazy(async () => {
    try {
      return await loader();
    } catch (err) {
      if (typeof window !== 'undefined' && navigator.onLine !== false) {
        const last = Number(sessionStorage.getItem(RELOAD_GUARD_KEY) || '0');
        const now = Date.now();
        if (now - last > 15_000) {
          sessionStorage.setItem(RELOAD_GUARD_KEY, String(now));
          window.location.reload();
          // Keep Suspense pending while the browser navigates so ErrorBoundary doesn't flash.
          return new Promise<never>(() => {});
        }
      }
      throw err;
    }
  });
}
