import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Activity, ChevronLeft, ChevronRight, RefreshCw, Search, SlidersHorizontal } from "lucide-react";
import { api } from "../api";
import type { TraceSummary } from "../types";
import { formatNumber } from "../format";
import { PageHeader } from "../components/Layout";
import { TraceTable } from "../components/TraceTable";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const PAGE_SIZE = 25;

export function TracesPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Traces · ModelGuard"));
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
      setError(err instanceof Error ? err.message : t("Failed to load traces"));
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

  return (
    <div className="page">
      <PageHeader
        title={t("Traces")}
        description={t("Full prompt/response records for every model call, including evaluation and probe traffic.")}
        actions={
          <button className="btn btn-ghost" onClick={load} disabled={loading}>
            {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
          </button>
        }
      />

      {sessionId && (
        <div className="filter-context">
          <Activity size={14} />
          <span>
            {t("Filtering by {session}", { session: sessionId })}
          </span>
          <Link className="tiny-link" to="/traces">
            {t("Clear")}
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
              placeholder={t("Search response, model, trace or session id…")}
            />
          </label>
          <label className="select-field">
            <SlidersHorizontal size={14} />
            <select value={model} onChange={(event) => updateParam("model", event.target.value)}>
              <option value="">{t("All models")}</option>
              {models.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
          </label>
          <select className="select-plain" value={source} onChange={(event) => updateParam("source", event.target.value)}>
            <option value="">{t("All sources")}</option>
            <option value="gateway">{t("gateway")}</option>
            <option value="eval">{t("eval")}</option>
            <option value="probe">{t("probe")}</option>
            <option value="judge">{t("judge")}</option>
          </select>
          <select className="select-plain" value={status} onChange={(event) => updateParam("status", event.target.value)}>
            <option value="">{t("All statuses")}</option>
            <option value="success">{t("success")}</option>
            <option value="error">{t("error")}</option>
            <option value="running">{t("running")}</option>
            <option value="cancelled">{t("cancelled")}</option>
          </select>
          {hasFilters && (
            <button className="btn btn-ghost btn-sm" onClick={() => setParams({}, { replace: true })}>
              {t("Reset")}
            </button>
          )}
        </div>
        <div className="filter-meta">
          <span>{t("{count} traces", { count: formatNumber(total) })}</span>
          <span>{t("Page {page} of {pages}", { page: page + 1, pages: pageCount })}</span>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      <div className="card table-card">
        {loading && !items.length ? (
          <LoadingBlock label={t("Loading traces…")} />
        ) : items.length ? (
          <TraceTable items={items} showSession emptyLabel={t("No traces match these filters")} />
        ) : (
          <EmptyState icon={Activity} title={t("No traces found")}>
            {t("Send a request to {endpoint} or clear the current filters.", { endpoint: "/v1/chat/completions" })}
          </EmptyState>
        )}
        <div className="pager">
          <button
            className="btn btn-ghost btn-sm"
            disabled={page === 0}
            onClick={() => updateParam("page", String(Math.max(0, page - 1)))}
          >
            <ChevronLeft size={14} /> {t("Previous")}
          </button>
          <span className="muted small">
            {total
              ? t("{start}–{end} of {total}", {
                  start: page * PAGE_SIZE + 1,
                  end: Math.min(total, (page + 1) * PAGE_SIZE),
                  total,
                })
              : t("0 results")}
          </span>
          <button
            className="btn btn-ghost btn-sm"
            disabled={page + 1 >= pageCount}
            onClick={() => updateParam("page", String(page + 1))}
          >
            {t("Next")} <ChevronRight size={14} />
          </button>
        </div>
      </div>
    </div>
  );
}