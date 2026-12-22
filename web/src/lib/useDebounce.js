import { useEffect, useState } from 'react';

// Delay for text inputs that start a request: one request after the user stops typing, not one per key.
export const DEBOUNCE_MS = 1000;

/** Returns `value` once it has not changed for `delay` ms. */
export default function useDebounce(value, delay = DEBOUNCE_MS) {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setDebounced(value), delay);
    return () => clearTimeout(t);
  }, [value, delay]);
  return debounced;
}
