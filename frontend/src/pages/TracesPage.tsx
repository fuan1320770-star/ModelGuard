import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Activity, ChevronLeft, ChevronRight, RefreshCw, Search, SlidersHorizontal, Users } from "lucide-react";
import { api } from "../api";
import type { TraceSummary, UserUsageItem } from "../types";
import { formatNumber, formatTokens } from "../format";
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
  const [users, setUsers] = useState<UserUsageItem[]>([]);
  const [search, setSearch] = useState(params.get("q") || "");

  const page = Number(params.get("page") || "0");
  const userId = params.get("user_id") || "";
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
        user_id: userId || undefined,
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
  }, [page, model, status, source, userId, sessionId, query]);

  useEffect(() => {
    api.traceModels().then((result) => setModels(result.items)).catch(() => undefined);
    api.traceUsers().then((result) => setUsers(result.items)).catch(() => undefined);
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

  const hasFilters = Boolean(userId || sessionId || model || status || source || query);
  const selectedUser = users.find((u) => u.user_id === userId) || null;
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

      {users.length > 0 && (
        <div className="card filter-card" style={{ marginBottom: 14 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
            <span className="small" style={{ display: "inline-flex", alignItems: "center", gap: 6, fontWeight: 600 }}>
              <Users size={14} /> {t("Users & conversations")}
            </span>
            {(userId || sessionId) && (
              <button
                className="btn btn-ghost btn-sm"
                onClick={() => {
                  const next = new URLSearchParams(params);
                  next.delete("user_id");
                  next.delete("session_id");
                  next.delete("page");
                  setParams(next, { replace: true });
                }}
              >
                {t("All users")}
              </button>
            )}
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {users.map((u) => (
              <button
                key={u.user_id}
                className={`btn btn-sm ${userId === u.user_id ? "btn-primary" : "btn-ghost"}`}
                onClick={() => {
                  const next = new URLSearchParams(params);
                  if (userId === u.user_id) {
                    next.delete("user_id");
                    next.delete("session_id");
                  } else {
                    next.set("user_id", u.user_id);
                    next.delete("session_id");
                  }
                  next.delete("page");
                  setParams(next, { replace: true });
                }}
              >
                <span className="mono">{u.user_id}</span>
                <span className="small" style={{ opacity: 0.78 }}>
                  {u.requests} · {formatTokens(u.total_tokens)}
                </span>
              </button>
            ))}
          </div>
          {selectedUser && selectedUser.sessions.length > 0 && (
            <div style={{ marginTop: 10, paddingTop: 10, borderTop: "1px solid var(--border)" }}>
              <div className="muted small" style={{ marginBottom: 6 }}>
                {t("Sessions under {user}", { user: selectedUser.user_id })} ({selectedUser.sessions.length})
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {selectedUser.sessions.map((ses) => (
                  <button
                    key={ses.session_id}
                    className={`btn btn-sm ${sessionId === ses.session_id ? "btn-secondary" : "btn-ghost"}`}
                    onClick={() => updateParam("session_id", sessionId === ses.session_id ? "" : ses.session_id)}
                  >
                    <span className="mono">{ses.session_id}</span>
                    <span className="small" style={{ opacity: 0.75 }}>
                      ({ses.requests} req · {formatTokens(ses.total_tokens)})
                    </span>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {(userId || sessionId) && (
        <div className="filter-context">
          <Activity size={14} />
          <span>
            {userId ? `user=${userId}` : ""} {sessionId ? `session=${sessionId}` : ""}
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