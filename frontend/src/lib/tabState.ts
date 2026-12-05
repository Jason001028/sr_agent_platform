/** Small same-tab state retained across a reload. */
export function readTabState<T>(key: string): T | undefined {
  try { return JSON.parse(sessionStorage.getItem(key) ?? 'null') ?? undefined; }
  catch { return undefined; }
}

export function writeTabState(key: string, value: unknown): void {
  try {
    if (value == null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(value));
  } catch { /* Storage may be disabled or full. */ }
}
