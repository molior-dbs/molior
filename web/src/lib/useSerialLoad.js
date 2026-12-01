import { useCallback, useRef } from 'react';

/**
 * Wraps an async loader so that only one request runs at a time.
 *
 * A call while a request runs does not send a second request: the latest arguments are kept, and one more request
 * is sent with them when the running one has its response or its error. Calls in between are dropped. So the
 * responses arrive in order, and the last request has the latest inputs.
 *
 * The loader is read on every call, so it sees the current state and props (no dependency list). The returned
 * function is the same on every render.
 */
export default function useSerialLoad(fn) {
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const running = useRef(false);
  const pending = useRef(null); // { args } of the next request, or null

  return useCallback(async (...args) => {
    if (running.current) {
      pending.current = { args };
      return;
    }
    running.current = true;
    let next = { args };
    try {
      while (next) {
        pending.current = null;
        try {
          await fnRef.current(...next.args);
        } catch (e) {
          console.error(e); // the loaders show their own errors; never stop the queue
        }
        next = pending.current;
      }
    } finally {
      running.current = false;
      pending.current = null;
    }
  }, []);
}
