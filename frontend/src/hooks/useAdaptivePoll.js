import { useEffect } from 'react';

/**
 * Visibility-gated adaptive polling hook.
 *
 * - Runs `callback` once immediately when `enabled && immediate` (and again whenever `callback` changes).
 * - Polls at `activeMs` while `active` is true, otherwise backs off to `idleMs` (45–60s).
 * - Skips background ticks while `document.visibilityState === 'hidden'` and refreshes on return to `'visible'`.
 */
export function useAdaptivePoll(callback, {
  active = false,
  activeMs = 4000,
  idleMs = 60000,
  enabled = true,
  immediate = true,
} = {}) {
  const intervalMs = active ? activeMs : idleMs;

  useEffect(() => {
    if (!enabled || !immediate) return undefined;
    callback();
    return undefined;
  }, [callback, enabled, immediate]);

  useEffect(() => {
    if (!enabled) return undefined;
    const tick = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      callback();
    };
    const onVisibility = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
        callback();
      }
    };
    const timer = setInterval(tick, intervalMs);
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibility);
    }
    return () => {
      clearInterval(timer);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility);
      }
    };
  }, [callback, enabled, intervalMs]);
}
