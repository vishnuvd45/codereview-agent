export type RangeKey = '1h' | '24h' | '7d';

export interface MetricPoint {
  at: string;
  latencyMs: number;
  errorRate: number;
}

export interface ServiceSummary {
  uptimePercent: number;
  requestCount: number;
  openIncidents: number;
}

export interface ServiceAlert {
  id: string;
  title: string;
  severity: 'info' | 'warning' | 'critical';
  raisedAt: string;
  acknowledged: boolean;
}

export interface IncidentNote {
  id: string;
  author: string;
  body: string;
  createdAt: string;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, { credentials: 'same-origin', ...init });
  if (!response.ok) {
    throw new Error(`Request failed with status ${response.status}`);
  }
  return (await response.json()) as T;
}

const servicePath = (serviceId: string) => `/services/${encodeURIComponent(serviceId)}`;

export function fetchMetrics(serviceId: string, range: RangeKey): Promise<MetricPoint[]> {
  return request(`${servicePath(serviceId)}/metrics?range=${range}`);
}

export function fetchSummary(serviceId: string, range: RangeKey): Promise<ServiceSummary> {
  return request(`${servicePath(serviceId)}/summary?range=${range}`);
}

export function fetchNotes(serviceId: string, signal: AbortSignal): Promise<IncidentNote[]> {
  return request(`${servicePath(serviceId)}/notes`, { signal });
}

/** Stores the note as typed; the server returns the saved record. */
export function createNote(serviceId: string, body: string): Promise<IncidentNote> {
  return request(`${servicePath(serviceId)}/notes`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ body }),
  });
}

export async function acknowledgeAlert(alertId: string): Promise<void> {
  await request<{ id: string }>(`/alerts/${encodeURIComponent(alertId)}/ack`, { method: 'POST' });
}

/** Opens a live alert stream. The returned function closes the connection. */
export function subscribeToAlerts(
  serviceId: string,
  onAlert: (alert: ServiceAlert) => void,
): () => void {
  const source = new EventSource(`/api${servicePath(serviceId)}/alerts/stream`);
  source.onmessage = (event) => onAlert(JSON.parse(event.data) as ServiceAlert);
  return () => source.close();
}
