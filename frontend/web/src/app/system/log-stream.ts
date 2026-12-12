import type { LogEntry } from "@/lib/api";

export type LogRow = LogEntry & { rowKey: string };

export function mergeLogs(current: LogRow[], incoming: LogEntry[], limit: number): LogRow[] {
  const keys = new Set(current.map(row => row.rowKey));
  const added: LogRow[] = [];
  for (const entry of incoming) {
    // IDs restart at one after a deployment. Preserve sub-millisecond precision.
    const service = entry.service ?? "orchestrator";
    const identity = entry.id ?? `${entry.level}:${entry.message}`;
    const rowKey = `${service}:${entry.timestamp}:${identity}`;
    if (keys.has(rowKey)) continue;
    keys.add(rowKey);
    added.push({ ...entry, service, rowKey });
  }
  if (!added.length) return current;
  return [...current, ...added].sort((a, b) =>
    Date.parse(a.timestamp) - Date.parse(b.timestamp) ||
    a.timestamp.localeCompare(b.timestamp) ||
    (a.id ?? 0) - (b.id ?? 0) ||
    a.rowKey.localeCompare(b.rowKey)
  ).slice(-limit);
}

// Each service sends a comment every five seconds even when no events occur.
// Time out the initial request as well as a connection that falls silent.
export async function watchStream(
  parent: AbortSignal,
  run: (signal: AbortSignal, activity: () => void) => Promise<void>,
  connected: () => void,
  timeoutMs = 30_000,
) {
  const attempt = new AbortController();
  const stop = () => attempt.abort();
  if (parent.aborted) return;
  parent.addEventListener("abort", stop);
  let live = false;
  let timer = setTimeout(stop, timeoutMs);
  try {
    await run(attempt.signal, () => {
      if (attempt.signal.aborted) return;
      clearTimeout(timer);
      timer = setTimeout(stop, timeoutMs);
      if (!live) {
        live = true;
        connected();
      }
    });
  } catch (error) {
    if (attempt.signal.aborted && !parent.aborted) {
      throw new Error("Log stream stopped responding. Reconnecting...");
    }
    throw error;
  } finally {
    clearTimeout(timer);
    parent.removeEventListener("abort", stop);
  }
}
