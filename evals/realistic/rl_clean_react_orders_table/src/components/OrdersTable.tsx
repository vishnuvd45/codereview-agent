import DOMPurify from "dompurify";
import { useDeferredValue, useEffect, useId, useMemo, useReducer, useRef, useState } from "react";

import { api, isAbortError } from "../api";

export interface Order {
  id: number;
  reference: string;
  customer: string;
  status: "open" | "packed" | "shipped" | "cancelled";
  totalCents: number;
  currency: string;
  placedAt: string;
  /** Rich text written by the support team in the back office. */
  noteHtml: string | null;
}

interface OrderPage {
  orders: Order[];
  total: number;
}

type Column = "reference" | "customer" | "status" | "totalCents" | "placedAt";
type Direction = "ascending" | "descending";

interface State {
  page: number;
  column: Column;
  direction: Direction;
  selected: ReadonlySet<number>;
}

type Action =
  | { type: "page"; page: number }
  | { type: "sort"; column: Column }
  | { type: "toggle"; id: number }
  | { type: "toggleAll"; ids: number[] }
  | { type: "clear" };

const PAGE_SIZE = 50;
const REFRESH_MS = 60_000;

const COLUMNS: { key: Column; label: string; numeric?: boolean }[] = [
  { key: "reference", label: "Order" },
  { key: "customer", label: "Customer" },
  { key: "status", label: "Status" },
  { key: "totalCents", label: "Total", numeric: true },
  { key: "placedAt", label: "Placed" },
];

const START: State = { page: 1, column: "placedAt", direction: "descending", selected: new Set() };

export function reducer(state: State, action: Action): State {
  switch (action.type) {
    case "page":
      return { ...state, page: action.page, selected: new Set() };
    case "sort": {
      const same = state.column === action.column;
      const direction: Direction = same && state.direction === "ascending" ? "descending" : "ascending";
      return { ...state, column: action.column, direction, page: 1, selected: new Set() };
    }
    case "toggle": {
      const selected = new Set(state.selected);
      if (!selected.delete(action.id)) selected.add(action.id);
      return { ...state, selected };
    }
    case "toggleAll": {
      const all = action.ids.length > 0 && action.ids.every((id) => state.selected.has(id));
      return { ...state, selected: all ? new Set() : new Set(action.ids) };
    }
    case "clear":
      return { ...state, selected: new Set() };
  }
}

const formatters = new Map<string, Intl.NumberFormat>();

export function formatMoney(cents: number, currency: string): string {
  let format = formatters.get(currency);
  if (!format) {
    format = new Intl.NumberFormat("en-IE", { style: "currency", currency });
    formatters.set(currency, format);
  }
  return format.format(cents / 100);
}

const dates = new Intl.DateTimeFormat("en-IE", { dateStyle: "medium", timeStyle: "short" });

interface LoadState {
  data: OrderPage | null;
  error: string | null;
  loading: boolean;
}

function useOrders(search: string, state: State, version: number): LoadState {
  const { page, column, direction } = state;
  const [result, setResult] = useState<LoadState>({ data: null, error: null, loading: true });

  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({
      search,
      page: String(page),
      size: String(PAGE_SIZE),
      sort: column,
      order: direction === "ascending" ? "asc" : "desc",
    });
    setResult((old) => ({ ...old, loading: true }));
    api
      .get<OrderPage>(`/orders?${query.toString()}`, { signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted) setResult({ data, error: null, loading: false });
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || isAbortError(err)) return;
        setResult((old) => ({ ...old, error: "The orders could not be loaded.", loading: false }));
      });
    return () => controller.abort();
  }, [search, page, column, direction, version]);

  return result;
}

/** Calls `action` once a minute, but only while the tab is visible. */
function usePolling(action: () => void, intervalMs: number): void {
  const latest = useRef(action);
  useEffect(() => {
    latest.current = action;
  });
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") latest.current();
    }, intervalMs);
    const onVisible = () => {
      if (document.visibilityState === "visible") latest.current();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [intervalMs]);
}

function Note({ html }: { html: string }) {
  const clean = useMemo(
    () => DOMPurify.sanitize(html, { ALLOWED_TAGS: ["b", "i", "em", "strong", "p", "br", "ul", "li"], ALLOWED_ATTR: [] }),
    [html],
  );
  return <div className="note" dangerouslySetInnerHTML={{ __html: clean }} />;
}

function Row({ order, selected, onToggle }: { order: Order; selected: boolean; onToggle: () => void }) {
  return (
    <tr aria-selected={selected}>
      <td>
        <input type="checkbox" checked={selected} onChange={onToggle} aria-label={`Select ${order.reference}`} />
      </td>
      <td>
        <a href={`/orders/${order.id}`}>{order.reference}</a>
        {order.noteHtml && <Note html={order.noteHtml} />}
      </td>
      <td>{order.customer}</td>
      <td>
        <span className={`status status-${order.status}`}>{order.status}</span>
      </td>
      <td className="numeric">{formatMoney(order.totalCents, order.currency)}</td>
      <td>
        <time dateTime={order.placedAt}>{dates.format(new Date(order.placedAt))}</time>
      </td>
    </tr>
  );
}

export function OrdersTable() {
  const searchId = useId();
  const [text, setText] = useState("");
  const search = useDeferredValue(text.trim());
  const [state, dispatch] = useReducer(reducer, START);
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const { data, error, loading } = useOrders(search, state, version);

  const reload = () => setVersion((v) => v + 1);
  usePolling(reload, REFRESH_MS);

  const orders = data?.orders ?? [];
  const pages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));
  const ids = orders.map((order) => order.id);
  // rows can disappear while they are selected, for example after a refresh
  const chosen = ids.filter((id) => state.selected.has(id));

  const markPacked = async () => {
    setBusy(true);
    setMessage(null);
    try {
      const { changed } = await api.post<{ changed: number }>("/orders/pack", { ids: chosen });
      setMessage(changed === 1 ? "1 order is packed." : `${changed} orders are packed.`);
      dispatch({ type: "clear" });
      reload();
    } catch {
      setMessage("The orders could not be changed. Please try again.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-busy={loading}>
      <label htmlFor={searchId}>Search</label>
      <input
        id={searchId}
        type="search"
        value={text}
        maxLength={100}
        onChange={(event) => {
          setText(event.target.value);
          dispatch({ type: "page", page: 1 });
        }}
      />
      <button type="button" disabled={busy || chosen.length === 0} onClick={() => void markPacked()}>
        Mark as packed ({chosen.length})
      </button>
      <p role="status">{message}</p>
      {error && <p role="alert">{error}</p>}
      <table>
        <thead>
          <tr>
            <th>
              <input
                type="checkbox"
                aria-label="Select all on this page"
                checked={ids.length > 0 && chosen.length === ids.length}
                onChange={() => dispatch({ type: "toggleAll", ids })}
              />
            </th>
            {COLUMNS.map(({ key, label, numeric }) => (
              <th key={key} className={numeric ? "numeric" : undefined} aria-sort={state.column === key ? state.direction : "none"}>
                <button type="button" onClick={() => dispatch({ type: "sort", column: key })}>
                  {label}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {orders.map((order) => (
            <Row
              key={order.id}
              order={order}
              selected={state.selected.has(order.id)}
              onToggle={() => dispatch({ type: "toggle", id: order.id })}
            />
          ))}
        </tbody>
      </table>
      {!loading && orders.length === 0 && !error && <p>No orders were found.</p>}
      <nav aria-label="Pages">
        <button type="button" disabled={state.page <= 1} onClick={() => dispatch({ type: "page", page: state.page - 1 })}>
          Previous
        </button>
        <span>
          Page {state.page} of {pages}
        </span>
        <button type="button" disabled={state.page >= pages} onClick={() => dispatch({ type: "page", page: state.page + 1 })}>
          Next
        </button>
      </nav>
    </section>
  );
}
