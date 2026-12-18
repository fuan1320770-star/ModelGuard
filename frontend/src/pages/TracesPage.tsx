import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Activity, ChevronLeft, ChevronRight, RefreshCw, Search, SlidersHorizontal } from "lucide-react";
import { api } from "../api";
import type { TraceSummary } from "../types";
import { formatNumber } from "../format";
import { PageHeader } from "../components/Layout";
import { TraceTable } from "../components/TraceTable";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { useDocumentTitle } from "../hooks";

const PAGE_SIZE = 25;

export function TracesPage() {
  useDocumentTitle("Traces · ModelGuard");
  const [params, setParams] = useSearchParams();
  const [items, setItems] = useState<TraceSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [models, setModels] = useState<string[]>([]);
  const [search, setSearch] = useState(params.get("q") || "");

  const page = Number(params.get("page") || "0");
  const sessionId = params.get("session_id") || "";
  const model = params.get("model") || "";
  const status = params.get("status") || "";
  const source = params.get("source") || "";
  const query = params.get("q") || "";

  const load = async () => {
    setLoading(true);
    try {
      const result = await api.traces({
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
        model: model || undefined,
        status: status || undefined,
        source: source || undefined,
        session_id: sessionId || undefined,
        q: query || undefined,
      });
      setItems(result.items);
      setTotal(result.total);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load traces");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, model, status, source, sessionId, query]);

  useEffect(() => {
    api.traceModels().then((result) => setModels(result.items)).catch(() => undefined);
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (search !== query) updateParam("q", search);
    }, 350);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [search]);

  const updateParam = (key: string, value: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    if (key !== "page") next.delete("page");
    setParams(next, { replace: true });
  };

  const hasFilters = Boolean(sessionId || model || status || source || query);
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  const sessionLabel = useMemo(() => (sessionId ? `Session ${sessionId}` : ""), [sessionId]);

  return (
    <div className="page">
      <PageHeader
        title="Traces"
        description="Full prompt/response records for every model call, including evaluation and probe traffic."
        actions={
          <button className="btn btn-ghost" onClick={load} disabled={loading}>
            {loading ? <Spinner /> : <RefreshCw size={15} />} Refresh
          </button>
        }
      />

      {sessionLabel && (
        <div className="filter-context">
          <Activity size={14} />
          <span>
            Filtering by <strong className="mono">{sessionId}</strong>
          </span>
          <Link className="tiny-link" to="/traces">
            Clear
          </Link>
        </div>
      )}

      <div className="card filter-card">
        <div className="filter-row">
          <label className="search-field">
            <Search size={15} />
            <input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search response, model, trace or session id…"
            />
          </label>
          <label className="select-field">
            <SlidersHorizontal size={14} />
            <select value={model} onChange={(event) => updateParam("model", event.target.value)}>
              <option value="">All models</option>
              {models.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
          </label>
          <select className="select-plain" value={source} onChange={(event) => updateParam("source", event.target.value)}>
            <option value="">All sources</option>
            <option value="gateway">gateway</option>
            <option value="eval">eval</option>
            <option value="probe">probe</option>
            <option value="judge">judge</option>
          </select>
          <select className="select-plain" value={status} onChange={(event) => updateParam("status", event.target.value)}>
            <option value="">All statuses</option>
            <option value="success">success</option>
            <option value="error">error</option>
            <option value="running">running</option>
            <option value="cancelled">cancelled</option>
          </select>
          {hasFilters && (
            <button className="btn btn-ghost btn-sm" onClick={() => setParams({}, { replace: true })}>
              Reset
            </button>
          )}
        </div>
        <div className="filter-meta">
          <span>{formatNumber(total)} traces</span>
          <span>Page {page + 1} of {pageCount}</span>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      <div className="card table-card">
        {loading && !items.length ? (
          <LoadingBlock label="Loading traces…" />
        ) : items.length ? (
          <TraceTable items={items} showSession emptyLabel="No traces match these filters" />
        ) : (
          <EmptyState icon={Activity} title="No traces found">
            Send a request to <code>/v1/chat/completions</code> or clear the current filters.
          </EmptyState>
        )}
        <div className="pager">
          <button
            className="btn btn-ghost btn-sm"
            disabled={page === 0}
            onClick={() => updateParam("page", String(Math.max(0, page - 1)))}
          >
            <ChevronLeft size={14} /> Previous
          </button>
          <span className="muted small">
            {total ? `${page * PAGE_SIZE + 1}–${Math.min(total, (page + 1) * PAGE_SIZE)} of ${total}` : "0 results"}
          </span>
          <button
            className="btn btn-ghost btn-sm"
            disabled={page + 1 >= pageCount}
            onClick={() => updateParam("page", String(page + 1))}
          >
            Next <ChevronRight size={14} />
          </button>
        </div>
      </div>
    </div>
  );
}