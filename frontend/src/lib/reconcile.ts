/**
 * Row-identity reconciliation for polled / streamed tables (Phase D2).
 *
 * Every poll or WS snapshot arrives as brand-new objects, which defeats
 * React.memo: unchanged rows re-render because their props are new
 * references. `reconcileByKey` reuses the previous object for any row
 * whose JSON payload is unchanged, so memoized rows re-render only when
 * their data actually changed. Displayed values are identical either
 * way — this only preserves object identity.
 */

/** Deep equality for plain JSON payloads (API rows are JSON by construction). */
export function jsonEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
}

/**
 * Return `next` with unchanged rows replaced by their `prev` objects
 * (matched by `key`). When every row is unchanged and order/length match,
 * the `prev` array itself is returned so parents can bail out entirely.
 */
export function reconcileByKey<T>(
  prev: readonly T[],
  next: readonly T[],
  key: (row: T) => string,
  equal: (a: T, b: T) => boolean = jsonEqual
): T[] {
  if (prev.length === 0) return [...next];
  const prevByKey = new Map<string, T>();
  for (const row of prev) prevByKey.set(key(row), row);
  let allSame = prev.length === next.length;
  const out = next.map((row, i) => {
    const old = prevByKey.get(key(row));
    if (old !== undefined && equal(old, row)) {
      if (prev[i] !== old) allSame = false;
      return old;
    }
    allSame = false;
    return row;
  });
  return allSame ? (prev as T[]) : out;
}
