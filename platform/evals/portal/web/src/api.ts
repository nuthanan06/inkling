import { track } from "@inkling/web";

// Every request from the portal goes through here, so failures are tracked in one place.
export async function api<T>(endpoint: string, init?: RequestInit): Promise<T> {
  const response = await fetch(endpoint, { credentials: "include", ...init });
  if (!response.ok) {
    track("api_request_failed", { endpoint, status: response.status });
    throw new Error(`${endpoint} answered ${response.status}`);
  }
  return response.json() as Promise<T>;
}

export async function timed<T extends unknown[]>(query: string, endpoint: string): Promise<T> {
  const started = performance.now();
  const rows = await api<T>(endpoint);
  track("query_completed", {
    query,
    duration_ms: Math.round(performance.now() - started),
    row_count: rows.length,
  });
  return rows;
}
