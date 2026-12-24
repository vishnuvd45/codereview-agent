/**
 * Operations dashboard: pick a service, watch its latency, alerts and
 * incident notes. Metrics are loaded per time range, the summary tiles refresh
 * on a timer and alerts arrive over a live stream.
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import type { FormEvent } from 'react';

import {
  acknowledgeAlert,
  createNote,
  fetchMetrics,
  fetchNotes,
  fetchSummary,
  subscribeToAlerts,
} from '../api/ops';
import type {
  IncidentNote,
  MetricPoint,
  RangeKey,
  ServiceAlert,
  ServiceSummary,
} from '../api/ops';

const RANGES: { key: RangeKey; label: string }[] = [
  { key: '1h', label: 'Last hour' },
  { key: '24h', label: 'Last 24 hours' },
  { key: '7d', label: 'Last 7 days' },
];

const SUMMARY_REFRESH_MS = 30_000;
const MAX_VISIBLE_ALERTS = 100;
const CHART_WIDTH = 640;
const CHART_HEIGHT = 160;

const SEVERITY_ORDER: Record<ServiceAlert['severity'], number> = {
  critical: 0,
  warning: 1,
  info: 2,
};

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'Something went wrong';
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** Wraps every occurrence of the search term in a <mark> element. */
function highlightTerm(text: string, term: string): string {
  if (!term) {
    return text;
  }
  return text.replace(new RegExp(escapeRegExp(term), 'gi'), '<mark>$&</mark>');
}

/** Maps the latency series onto SVG coordinates, oldest point on the left. */
function toPolyline(points: MetricPoint[]): string {
  if (points.length === 0) {
    return '';
  }
  const peak = points.reduce((max, point) => Math.max(max, point.latencyMs), 1);
  const step = points.length > 1 ? CHART_WIDTH / (points.length - 1) : 0;
  return points
    .map((point, index) => {
      const y = CHART_HEIGHT - (point.latencyMs / peak) * CHART_HEIGHT;
      return `${(index * step).toFixed(1)},${y.toFixed(1)}`;
    })
    .join(' ');
}

function LatencyChart({ points }: { points: MetricPoint[] }) {
  const polyline = useMemo(() => toPolyline(points), [points]);
  if (points.length === 0) {
    return <p className="empty">No data for this period.</p>;
  }
  return (
    <svg viewBox={`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`} role="img" aria-label="Latency over time">
      <polyline points={polyline} fill="none" stroke="currentColor" strokeWidth={2} />
    </svg>
  );
}

function SummaryTiles({ summary }: { summary: ServiceSummary | null }) {
  if (!summary) {
    return <p className="empty">Loading summary...</p>;
  }
  return (
    <dl className="tiles">
      <div>
        <dt>Uptime</dt>
        <dd>{summary.uptimePercent.toFixed(2)}%</dd>
      </div>
      <div>
        <dt>Requests</dt>
        <dd>{summary.requestCount.toLocaleString()}</dd>
      </div>
      <div>
        <dt>Open incidents</dt>
        <dd>{summary.openIncidents}</dd>
      </div>
    </dl>
  );
}

interface NoteListProps {
  notes: IncidentNote[];
  term: string;
}

function NoteList({ notes, term }: NoteListProps) {
  const visible = useMemo(() => {
    const needle = term.toLowerCase();
    return notes.filter((note) => note.body.toLowerCase().includes(needle));
  }, [notes, term]);

  if (visible.length === 0) {
    return <p className="empty">No matching notes.</p>;
  }
  return (
    <ul className="notes">
      {visible.map((note) => (
        <li key={note.id}>
          <header>
            <strong>{note.author}</strong>
            <time dateTime={note.createdAt}>{new Date(note.createdAt).toLocaleString()}</time>
          </header>
          <p dangerouslySetInnerHTML={{ __html: highlightTerm(note.body, term) }} />
        </li>
      ))}
    </ul>
  );
}

function ServicePanel({ serviceId }: { serviceId: string }) {
  const [range, setRange] = useState<RangeKey>('24h');
  const [metrics, setMetrics] = useState<MetricPoint[]>([]);
  const [summary, setSummary] = useState<ServiceSummary | null>(null);
  const [alerts, setAlerts] = useState<ServiceAlert[]>([]);
  const [notes, setNotes] = useState<IncidentNote[]>([]);
  const [term, setTerm] = useState('');
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setError(null);
    fetchMetrics(serviceId, range)
      .then((points) => setMetrics(points))
      .catch((err: unknown) => setError(errorMessage(err)));
  }, [serviceId, range]);

  // The tiles cover the selected period and refresh in the background.
  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try {
        const next = await fetchSummary(serviceId, range);
        if (active) {
          setSummary(next);
        }
      } catch (err) {
        if (active) {
          setError(errorMessage(err));
        }
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), SUMMARY_REFRESH_MS);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [serviceId]);

  useEffect(() => {
    subscribeToAlerts(serviceId, (alert) => {
      setAlerts((current) =>
        [alert, ...current.filter((item) => item.id !== alert.id)].slice(0, MAX_VISIBLE_ALERTS),
      );
    });
  }, [serviceId]);

  useEffect(() => {
    const controller = new AbortController();
    fetchNotes(serviceId, controller.signal)
      .then((loaded) => {
        // Keep notes that were added while the list was still loading.
        setNotes((current) => {
          const known = new Set(loaded.map((note) => note.id));
          return [...current.filter((note) => !known.has(note.id)), ...loaded];
        });
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setError(errorMessage(err));
        }
      });
    return () => controller.abort();
  }, [serviceId]);

  const orderedAlerts = useMemo(
    () =>
      [...alerts].sort(
        (a, b) =>
          SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity] ||
          Date.parse(b.raisedAt) - Date.parse(a.raisedAt),
      ),
    [alerts],
  );

  const handleAcknowledge = useCallback(
    async (alertId: string) => {
      try {
        await acknowledgeAlert(alertId);
        const target = alerts.find((alert) => alert.id === alertId);
        if (target) {
          target.acknowledged = true;
          setAlerts(alerts);
        }
      } catch (err) {
        setError(errorMessage(err));
      }
    },
    [alerts],
  );

  const handleAddNote = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const body = draft.trim();
    if (!body || saving) {
      return;
    }
    setSaving(true);
    try {
      const note = await createNote(serviceId, body);
      setNotes((current) => [note, ...current.filter((item) => item.id !== note.id)]);
      setDraft('');
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="service-panel">
      <nav aria-label="Time range">
        {RANGES.map(({ key, label }) => (
          <button key={key} type="button" aria-pressed={key === range} onClick={() => setRange(key)}>
            {label}
          </button>
        ))}
      </nav>
      {error && <p role="alert">{error}</p>}

      <SummaryTiles summary={summary} />
      <LatencyChart points={metrics} />

      <h2>Alerts</h2>
      <ul className="alerts">
        {orderedAlerts.map((alert) => (
          <li key={alert.id} data-severity={alert.severity}>
            <span>{alert.title}</span>
            {alert.acknowledged ? (
              <em>Acknowledged</em>
            ) : (
              <button type="button" onClick={() => void handleAcknowledge(alert.id)}>
                Acknowledge
              </button>
            )}
          </li>
        ))}
      </ul>

      <h2>Incident notes</h2>
      <input
        type="search"
        value={term}
        placeholder="Search notes"
        aria-label="Search notes"
        onChange={(event) => setTerm(event.target.value)}
      />
      <NoteList notes={notes} term={term.trim()} />
      <form onSubmit={(event) => void handleAddNote(event)}>
        <textarea
          value={draft}
          aria-label="New note"
          disabled={saving}
          onChange={(event) => setDraft(event.target.value)}
        />
        <button type="submit" disabled={saving || draft.trim() === ''}>
          {saving ? 'Saving...' : 'Add note'}
        </button>
      </form>
    </section>
  );
}

interface OpsDashboardProps {
  services: { id: string; name: string }[];
}

export function OpsDashboard({ services }: OpsDashboardProps) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const activeService = services.find((service) => service.id === selectedId) ?? services[0];

  if (!activeService) {
    return <p className="empty">No services configured.</p>;
  }
  return (
    <main>
      <select
        value={activeService.id}
        aria-label="Service"
        onChange={(event) => setSelectedId(event.target.value)}
      >
        {services.map((service) => (
          <option key={service.id} value={service.id}>
            {service.name}
          </option>
        ))}
      </select>
      {/* The key gives every service a fresh panel, so no state carries over. */}
      <ServicePanel key={activeService.id} serviceId={activeService.id} />
    </main>
  );
}
