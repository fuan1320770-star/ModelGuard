import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { Link, useSearchParams } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Bot,
  ChevronLeft,
  ChevronRight,
  Cpu,
  FlaskConical,
  Layers,
  List,
  MessageSquare,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  User,
  Users,
  Wrench,
  X,
} from "lucide-react";
import { api } from "../api";
import type { SessionGovernance, TraceBundle, TraceSummary, UserUsageItem } from "../types";
import {
  formatCost,
  formatDateTime,
  formatLatency,
  formatNumber,
  formatPercent,
  formatTokens,
  relativeTime,
} from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, SourceBadge, StatusBadge } from "../components/Badge";
import { TraceTable } from "../components/TraceTable";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const PAGE_SIZE = 25;

function governanceTone(status: string): "success" | "warning" | "danger" | "info" | "muted" {
  if (status === "safe" || status === "approved_executed") return "success";
  if (status === "blocked") return "info";
  if (status === "execution_unverified" || status === "approved_failed") return "warning";
  if (
    status === "runtime_detected" ||
    status === "policy_bypassed" ||
    status === "hallucinated_completion" ||
    status === "quarantined" ||
    status === "sandbox_drift_critical"
  ) {
    return "danger";
  }
  return "muted";
}

function userInitials(name: string): string {
  const clean = name.replace(/[^a-zA-Z0-9\u4e00-\u9fa5]/g, "");
  return (clean.slice(0, 2) || "U").toUpperCase();
}

export function TracesPage() {
  const { t } = usePreferences();
  const toast = useToast();
  useDocumentTitle(t("Traces · ModelGuard"));
  const [params, setParams] = useSearchParams();

  const [viewMode, setViewMode] = useState<"users" | "table">(
    params.get("q") || params.get("model") || params.get("status") || params.get("source") ? "table" : "users",
  );
  const [users, setUsers] = useState<UserUsageItem[]>([]);
  const [usersLoading, setUsersLoading] = useState(true);

  // Table state
  const [items, setItems] = useState<TraceSummary[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [models, setModels] = useState<string[]>([]);
  const [search, setSearch] = useState(params.get("q") || "");

  // Quick Session ID lookup bar
  const [sessionLookup, setSessionLookup] = useState(params.get("session_id") || "");

  // Right-side Drawer state: inspect a user's multi-turn sessions OR a specific session_id
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerUserId, setDrawerUserId] = useState<string | null>(null);
  const [drawerSessionId, setDrawerSessionId] = useState<string | null>(null);
  const [drawerTraces, setDrawerTraces] = useState<TraceSummary[]>([]);
  const [drawerGovernance, setDrawerGovernance] = useState<SessionGovernance | null>(null);
  const [drawerLoading, setDrawerLoading] = useState(false);
  const [expandedTraceId, setExpandedTraceId] = useState<string | null>(null);
  const [expandedBundle, setExpandedBundle] = useState<TraceBundle | null>(null);
  const [evolvingId, setEvolvingId] = useState<string | null>(null);

  const page = Number(params.get("page") || "0");
  const userId = params.get("user_id") || "";
  const sessionId = params.get("session_id") || "";
  const model = params.get("model") || "";
  const status = params.get("status") || "";
  const source = params.get("source") || "";
  const query = params.get("q") || "";

  // Map every known session_id -> its owning user_id for instant attribution
  const sessionOwnerMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const u of users) {
      for (const s of u.sessions) {
        if (!map[s.session_id]) map[s.session_id] = u.user_id;
      }
    }
    return map;
  }, [users]);

  const allSessionSuggestions = useMemo(() => {
    const list: Array<{ session_id: string; user_id: string; requests: number; total_tokens: number }> = [];
    for (const u of users) {
      for (const s of u.sessions) {
        list.push({
          session_id: s.session_id,
          user_id: u.user_id,
          requests: s.requests,
          total_tokens: s.total_tokens,
        });
      }
    }
    return list;
  }, [users]);

  const loadUsers = async () => {
    setUsersLoading(true);
    try {
      const res = await api.traceUsers();
      setUsers(res.items);
    } catch {
      /* ignore */
    } finally {
      setUsersLoading(false);
    }
  };

  const loadTraces = async () => {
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

  const refreshAll = async () => {
    await Promise.all([loadUsers(), loadTraces()]);
  };

  useEffect(() => {
    loadUsers();
    api.traceModels().then((result) => setModels(result.items)).catch(() => undefined);
  }, []);

  useEffect(() => {
    loadTraces();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, model, status, source, userId, sessionId, query]);

  // If URL already specifies user_id or session_id on arrival (e.g. clicked from Gateway page), open drawer directly
  useEffect(() => {
    if (!users.length) return;
    if (sessionId && !drawerOpen) {
      openSessionDrawer(sessionId, userId || sessionOwnerMap[sessionId] || null);
    } else if (userId && !sessionId && !drawerOpen && viewMode === "users") {
      const found = users.find((u) => u.user_id === userId);
      if (found) openUserDrawer(found);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [users]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (search !== query) updateParam("q", search);
    }, 350);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [search]);

  useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setDrawerOpen(false);
    };
    window.addEventListener("keydown", onKey);
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.style.overflow = prev;
    };
  }, [drawerOpen]);

  const updateParam = (key: string, value: string) => {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value);
    else next.delete(key);
    if (key !== "page") next.delete("page");
    setParams(next, { replace: true });
  };

  const loadDrawerSession = async (targetSessionId: string | null, fallbackUserId: string | null) => {
    setDrawerLoading(true);
    setExpandedTraceId(null);
    setExpandedBundle(null);
    try {
      if (targetSessionId) {
        const [trRes, govRes] = await Promise.all([
          api.traces({ session_id: targetSessionId, limit: 100 }),
          api.sessionGovernance(targetSessionId).catch(() => null),
        ]);
        // Chronological order (oldest turn first) for natural multi-turn conversation reading
        const ordered = [...trRes.items].reverse();
        setDrawerTraces(ordered);
        setDrawerGovernance(govRes);
        if (!fallbackUserId && ordered.length > 0) {
          const inferred = ordered[0].user_id || ordered[0].api_key_name || sessionOwnerMap[targetSessionId] || null;
          if (inferred) setDrawerUserId(inferred);
        }
      } else if (fallbackUserId) {
        const trRes = await api.traces({ user_id: fallbackUserId, limit: 50 });
        setDrawerTraces([...trRes.items].reverse());
        setDrawerGovernance(null);
      } else {
        setDrawerTraces([]);
        setDrawerGovernance(null);
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load traces"), "error");
    } finally {
      setDrawerLoading(false);
    }
  };

  const openUserDrawer = (user: UserUsageItem, specificSession?: string) => {
    const firstSession = specificSession || user.sessions[0]?.session_id || null;
    setDrawerUserId(user.user_id);
    setDrawerSessionId(firstSession);
    setDrawerOpen(true);
    void loadDrawerSession(firstSession, user.user_id);
  };

  const openSessionDrawer = (targetSession: string, explicitUser?: string | null) => {
    const clean = targetSession.trim();
    if (!clean) return;
    const owner = explicitUser || sessionOwnerMap[clean] || null;
    setDrawerUserId(owner);
    setDrawerSessionId(clean);
    setDrawerOpen(true);
    void loadDrawerSession(clean, owner);
  };

  const handleSessionLookupSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = sessionLookup.trim();
    if (!trimmed) return;
    // Allow exact or partial match against known sessions
    const match =
      allSessionSuggestions.find((s) => s.session_id === trimmed) ||
      allSessionSuggestions.find((s) => s.session_id.toLowerCase().includes(trimmed.toLowerCase()));
    if (match) {
      openSessionDrawer(match.session_id, match.user_id);
    } else {
      openSessionDrawer(trimmed, null);
    }
  };

  const toggleExpandTrace = async (traceId: string) => {
    if (expandedTraceId === traceId) {
      setExpandedTraceId(null);
      setExpandedBundle(null);
      return;
    }
    setExpandedTraceId(traceId);
    setExpandedBundle(null);
    try {
      const bundle = await api.trace(traceId);
      setExpandedBundle(bundle);
    } catch {
      /* ignore */
    }
  };

  const evolveTrace = async (trace: TraceSummary) => {
    setEvolvingId(trace.id);
    try {
      const res = await api.evolveFromFailure({
        trace_id: trace.id,
        session_id: trace.session_id || undefined,
      });
      toast.push(
        res.idempotent_replay
          ? t("Already evolved in dataset {name}", { name: res.dataset.name })
          : t("Saved to {name} ({ver})", { name: res.dataset.name, ver: res.dataset.version || "v1" }),
        "success",
      );
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to evolve case"), "error");
    } finally {
      setEvolvingId(null);
    }
  };

  const drawerUserObj = users.find((u) => u.user_id === drawerUserId) || null;
  const drawerTotalTokens = drawerTraces.reduce((acc, tr) => acc + (tr.total_tokens || 0), 0);
  const drawerTotalCost = drawerTraces.reduce((acc, tr) => acc + (tr.cost_usd || 0), 0);
  const drawerErrorCount = drawerTraces.filter((tr) => tr.status === "error").length;
  const drawerAvgLatency = useMemo(() => {
    const valid = drawerTraces.map((tr) => tr.latency_ms).filter((v): v is number => v !== null);
    if (!valid.length) return null;
    return Math.round(valid.reduce((a, b) => a + b, 0) / valid.length);
  }, [drawerTraces]);

  const hasFilters = Boolean(userId || sessionId || model || status || source || query);
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  const drawerPortal =
    drawerOpen && typeof document !== "undefined"
      ? createPortal(
          <div
            className="drawer-backdrop"
            onMouseDown={(event) => event.target === event.currentTarget && setDrawerOpen(false)}
          >
            <div className="drawer-panel" role="dialog" aria-modal="true" aria-label={t("Session & multi-turn inspector")}>
              <div className="drawer-head">
                <div className="drawer-head-left">
                  <div className="drawer-title-row">
                    <span className="user-avatar-sm">{userInitials(drawerUserId || "S")}</span>
                    <div>
                      <h3>{drawerSessionId || drawerUserId || t("Conversation details")}</h3>
                      <div className="drawer-sub">
                        <span className="drawer-owner-pill">
                          <User size={12} /> {t("Owner user")}:{" "}
                          <strong className="mono">{drawerUserId || t("Unattributed")}</strong>
                        </span>
                        {drawerSessionId && (
                          <Link
                            className="tiny-link"
                            to={`/audit/${encodeURIComponent(drawerSessionId)}`}
                            onClick={() => setDrawerOpen(false)}
                          >
                            {t("Open audit timeline")} <ArrowUpRight size={12} />
                          </Link>
                        )}
                      </div>
                    </div>
                  </div>
                </div>
                <button className="icon-btn" onClick={() => setDrawerOpen(false)} aria-label={t("Close dialog")}>
                  <X size={18} />
                </button>
              </div>

              <div className="drawer-content">
                {drawerUserObj && drawerUserObj.sessions.length > 0 && (
                  <aside className="drawer-sessions-rail">
                    <div className="drawer-rail-title">
                      <MessageSquare size={13} /> {t("User sessions")} ({drawerUserObj.sessions.length})
                    </div>
                    <div className="drawer-session-list">
                      {drawerUserObj.sessions.map((ses) => {
                        const active = drawerSessionId === ses.session_id;
                        return (
                          <button
                            key={ses.session_id}
                            type="button"
                            className={`drawer-session-item ${active ? "active" : ""}`}
                            onClick={() => {
                              setDrawerSessionId(ses.session_id);
                              void loadDrawerSession(ses.session_id, drawerUserObj.user_id);
                            }}
                          >
                            <div className="drawer-session-id mono" title={ses.session_id}>
                              {ses.session_id}
                            </div>
                            <div className="drawer-session-meta">
                              <span>{t("{count} turns", { count: ses.requests })}</span>
                              <span>{formatTokens(ses.total_tokens)}</span>
                              {ses.error_count > 0 && (
                                <Badge tone="danger">{ses.error_count} err</Badge>
                              )}
                            </div>
                            <div className="muted small" style={{ marginTop: 2 }}>
                              {ses.last_seen ? relativeTime(ses.last_seen) : ""}
                            </div>
                          </button>
                        );
                      })}
                    </div>
                  </aside>
                )}

                <div className="drawer-main">
                  {/* Session Analysis Strip */}
                  <div className="session-analysis-strip">
                    <div className="analysis-stat">
                      <span className="muted small">{t("Turns")}</span>
                      <strong className="mono">{drawerTraces.length}</strong>
                    </div>
                    <div className="analysis-stat">
                      <span className="muted small">{t("Tokens")}</span>
                      <strong className="mono">{formatTokens(drawerTotalTokens)}</strong>
                    </div>
                    <div className="analysis-stat">
                      <span className="muted small">{t("Cost")}</span>
                      <strong className="mono">{formatCost(drawerTotalCost)}</strong>
                    </div>
                    <div className="analysis-stat">
                      <span className="muted small">{t("Avg latency")}</span>
                      <strong className="mono">{formatLatency(drawerAvgLatency)}</strong>
                    </div>
                    <div className="analysis-stat">
                      <span className="muted small">{t("Errors")}</span>
                      <strong className="mono" style={{ color: drawerErrorCount > 0 ? "var(--danger)" : undefined }}>
                        {drawerErrorCount}
                      </strong>
                    </div>
                    {drawerGovernance && (
                      <div className="analysis-stat">
                        <span className="muted small">{t("Governance verdict")}</span>
                        <Badge tone={governanceTone(drawerGovernance.overall_status)} dot>
                          {drawerGovernance.overall_status}
                        </Badge>
                      </div>
                    )}
                  </div>

                  {drawerGovernance &&
                    (drawerGovernance.counts.decisions > 0 ||
                      drawerGovernance.counts.findings > 0 ||
                      drawerGovernance.counts.anomalies > 0) && (
                      <div className="governance-mini-banner">
                        <div className="governance-mini-row">
                          <span className="small">
                            <ShieldCheck size={13} style={{ verticalAlign: "text-bottom", marginRight: 4 }} />
                            {t("Tool decisions")}: <strong>{drawerGovernance.counts.decisions}</strong>
                          </span>
                          <span className="small">
                            <Wrench size={13} style={{ verticalAlign: "text-bottom", marginRight: 4 }} />
                            {t("Executions")}: <strong>{drawerGovernance.counts.executions}</strong>
                          </span>
                          <span className="small">
                            <ShieldAlert size={13} style={{ verticalAlign: "text-bottom", marginRight: 4 }} />
                            {t("Audit findings")}: <strong>{drawerGovernance.counts.findings}</strong>
                          </span>
                          <span className="small">
                            <AlertTriangle size={13} style={{ verticalAlign: "text-bottom", marginRight: 4 }} />
                            {t("Anomalies")}: <strong>{drawerGovernance.counts.anomalies}</strong>
                          </span>
                        </div>
                        {drawerGovernance.anomalies.length > 0 && (
                          <div className="governance-anomaly-list">
                            {drawerGovernance.anomalies.slice(0, 3).map((item, idx) => (
                              <div key={idx} className="small" style={{ color: "var(--danger)" }}>
                                • [{item.type}] {item.message}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}

                  {/* Multi-turn conversation stream */}
                  {drawerLoading ? (
                    <LoadingBlock label={t("Loading conversation…")} />
                  ) : drawerTraces.length === 0 ? (
                    <EmptyState icon={MessageSquare} title={t("No turns found for this session")}>
                      {t("Verify the session ID or select another session on the left.")}
                    </EmptyState>
                  ) : (
                    <div className="conversation-stream">
                      {drawerTraces.map((tr, idx) => {
                        const isExpanded = expandedTraceId === tr.id;
                        return (
                          <div className={`turn-card ${tr.status === "error" ? "turn-error" : ""}`} key={tr.id}>
                            <div className="turn-head">
                              <div className="turn-head-left">
                                <span className="turn-index">#{idx + 1}</span>
                                <span className="mono small">{tr.model}</span>
                                <SourceBadge source={tr.source} />
                                <StatusBadge status={tr.status} />
                                {tr.tool_call_count > 0 && (
                                  <Badge tone="violet">
                                    <Wrench size={11} /> {t("{count} tool calls", { count: tr.tool_call_count })}
                                  </Badge>
                                )}
                              </div>
                              <div className="turn-head-right">
                                <span className="mono muted small">
                                  {formatTokens(tr.total_tokens)} · {formatLatency(tr.latency_ms)}
                                </span>
                                <span className="muted small">{formatDateTime(tr.created_at)}</span>
                              </div>
                            </div>

                            {tr.input_preview && (
                              <div className="turn-bubble turn-user">
                                <span className="turn-role">
                                  <User size={12} /> {t("User prompt")}
                                </span>
                                <p>{tr.input_preview}</p>
                              </div>
                            )}

                            <div className="turn-bubble turn-assistant">
                              <span className="turn-role">
                                <Bot size={12} /> {t("Model output")}
                              </span>
                              <p>{tr.preview || t("No text output (tool call only)")}</p>
                            </div>

                            <div className="turn-foot">
                              <span className="mono muted small">{tr.id}</span>
                              <div className="turn-actions">
                                <button
                                  type="button"
                                  className="btn btn-ghost btn-sm"
                                  onClick={() => void toggleExpandTrace(tr.id)}
                                >
                                  {isExpanded ? t("Hide raw") : t("Inspect detail")}
                                </button>
                                <button
                                  type="button"
                                  className="btn btn-ghost btn-sm"
                                  disabled={evolvingId === tr.id}
                                  onClick={() => void evolveTrace(tr)}
                                >
                                  <FlaskConical size={12} /> {t("Save as regression case")}
                                </button>
                                <Link
                                  className="tiny-link"
                                  to={`/traces/${tr.id}`}
                                  onClick={() => setDrawerOpen(false)}
                                >
                                  {t("Full page")} <ArrowUpRight size={12} />
                                </Link>
                              </div>
                            </div>

                            {isExpanded && (
                              <div className="turn-expanded">
                                {expandedBundle && expandedBundle.trace.id === tr.id ? (
                                  <>
                                    <div className="small muted" style={{ marginBottom: 6 }}>
                                      {t("Prompt tokens")}: {expandedBundle.trace.prompt_tokens} ·{" "}
                                      {t("Completion tokens")}: {expandedBundle.trace.completion_tokens} ·{" "}
                                      {t("Cost")}: {formatCost(expandedBundle.trace.cost_usd)}
                                    </div>
                                    <pre className="turn-json mono">
                                      {JSON.stringify(
                                        {
                                          request_messages: expandedBundle.trace.request_json?.messages,
                                          response_message: expandedBundle.trace.response_message,
                                          metadata: expandedBundle.trace.metadata,
                                        },
                                        null,
                                        2,
                                      )}
                                    </pre>
                                  </>
                                ) : (
                                  <LoadingBlock label={t("Loading trace…")} />
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              </div>
            </div>
          </div>,
          document.body,
        )
      : null;

  return (
    <div className="page">
      <PageHeader
        title={t("Traces")}
        description={t("Inspect multi-turn conversations by user, analyze any session ID, or browse the full call log.")}
        actions={
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <div className="segmented-tabs">
              <button
                type="button"
                className={viewMode === "users" ? "active" : ""}
                onClick={() => setViewMode("users")}
              >
                <Layers size={14} /> {t("By user & session")}
              </button>
              <button
                type="button"
                className={viewMode === "table" ? "active" : ""}
                onClick={() => setViewMode("table")}
              >
                <List size={14} /> {t("All traces table")}
              </button>
            </div>
            <button className="btn btn-ghost" onClick={() => void refreshAll()} disabled={loading || usersLoading}>
              {loading || usersLoading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
            </button>
          </div>
        }
      />

      {/* Quick Session ID Lookup & Attribution Bar */}
      <form className="card session-lookup-bar" onSubmit={handleSessionLookupSubmit}>
        <div className="session-lookup-label">
          <Search size={15} />
          <span>{t("Analyze by Session ID")}</span>
        </div>
        <div className="session-lookup-controls">
          <input
            list="mg-session-suggestions"
            value={sessionLookup}
            onChange={(event) => setSessionLookup(event.target.value)}
            placeholder={t("Enter or pick a session_id to see its owner user, risk verdict and full conversation…")}
          />
          <datalist id="mg-session-suggestions">
            {allSessionSuggestions.map((s) => (
              <option key={s.session_id} value={s.session_id}>
                {s.user_id} · {s.requests} req · {formatTokens(s.total_tokens)}
              </option>
            ))}
          </datalist>
          <button type="submit" className="btn btn-primary btn-sm" disabled={!sessionLookup.trim()}>
            <Activity size={14} /> {t("Analyze session")}
          </button>
        </div>
      </form>

      {viewMode === "users" ? (
        usersLoading && !users.length ? (
          <LoadingBlock label={t("Loading users & conversations…")} />
        ) : users.length ? (
          <div className="user-card-grid">
            {users.map((u) => (
              <div
                key={u.user_id}
                className="card user-trace-card"
                onClick={() => openUserDrawer(u)}
                role="button"
                tabIndex={0}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    openUserDrawer(u);
                  }
                }}
              >
                <div className="user-card-head">
                  <div className="user-card-identity">
                    <span className="user-avatar">{userInitials(u.user_id)}</span>
                    <div>
                      <h3 className="mono">{u.user_id}</h3>
                      <span className="muted small">
                        {u.last_seen ? t("Active {time}", { time: relativeTime(u.last_seen) }) : "—"}
                      </span>
                    </div>
                  </div>
                  <Badge tone={u.error_count > 0 ? "danger" : "success"} dot>
                    {u.error_count > 0
                      ? t("{rate} errors", { rate: formatPercent(u.error_rate, 0) })
                      : t("Healthy")}
                  </Badge>
                </div>

                <div className="user-card-kpis">
                  <div>
                    <span className="muted small">{t("Sessions")}</span>
                    <strong className="mono">{u.sessions.length}</strong>
                  </div>
                  <div>
                    <span className="muted small">{t("Requests")}</span>
                    <strong className="mono">{formatNumber(u.requests)}</strong>
                  </div>
                  <div>
                    <span className="muted small">{t("Tokens")}</span>
                    <strong className="mono">{formatTokens(u.total_tokens)}</strong>
                  </div>
                  <div>
                    <span className="muted small">{t("Cost")}</span>
                    <strong className="mono">{formatCost(u.cost_usd)}</strong>
                  </div>
                </div>

                <div className="user-card-models">
                  {u.models.slice(0, 4).map((m) => (
                    <span className="model-chip" key={m.model}>
                      <Cpu size={11} /> {m.model} ({m.requests})
                    </span>
                  ))}
                </div>

                <div className="user-card-sessions">
                  <div className="muted small" style={{ marginBottom: 6 }}>
                    {t("Recent sessions (click to open multi-turn conversation)")}
                  </div>
                  {u.sessions.length > 0 ? (
                    <div className="session-chip-list">
                      {u.sessions.slice(0, 4).map((ses) => (
                        <button
                          key={ses.session_id}
                          type="button"
                          className="session-pill"
                          onClick={(event) => {
                            event.stopPropagation();
                            openUserDrawer(u, ses.session_id);
                          }}
                        >
                          <span className="mono">{ses.session_id}</span>
                          <span className="session-pill-meta">
                            {ses.requests} · {formatTokens(ses.total_tokens)}
                          </span>
                        </button>
                      ))}
                      {u.sessions.length > 4 && (
                        <span className="muted small" style={{ alignSelf: "center" }}>
                          +{u.sessions.length - 4}
                        </span>
                      )}
                    </div>
                  ) : (
                    <span className="muted small">{t("No session IDs attached")}</span>
                  )}
                </div>

                <div className="user-card-foot">
                  <span className="tiny-link">
                    <MessageSquare size={13} /> {t("Open user drawer")}
                  </span>
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={(event) => {
                      event.stopPropagation();
                      updateParam("user_id", u.user_id);
                      setViewMode("table");
                    }}
                  >
                    {t("View in table")} <ArrowUpRight size={12} />
                  </button>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <div className="card">
            <EmptyState icon={Users} title={t("No user conversations yet")}>
              {t("Send requests through /v1/chat/completions or seed demo data to see user conversation cards.")}
            </EmptyState>
          </div>
        )
      ) : (
        <>
          {(userId || sessionId) && (
            <div className="filter-context">
              <Activity size={14} />
              <span>
                {userId ? `${t("User")}: ${userId}` : ""} {sessionId ? `${t("Session")}: ${sessionId}` : ""}
              </span>
              {sessionId && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => openSessionDrawer(sessionId, userId || null)}
                >
                  {t("Open session analysis")}
                </button>
              )}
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
                  placeholder={t("Search response, model, user, trace or session id…")}
                />
              </label>
              <label className="select-field">
                <Users size={14} />
                <select value={userId} onChange={(event) => updateParam("user_id", event.target.value)}>
                  <option value="">{t("All users")}</option>
                  {users.map((u) => (
                    <option key={u.user_id} value={u.user_id}>
                      {u.user_id} ({u.requests})
                    </option>
                  ))}
                </select>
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
              <select
                className="select-plain"
                value={source}
                onChange={(event) => updateParam("source", event.target.value)}
              >
                <option value="">{t("All sources")}</option>
                <option value="gateway">{t("gateway")}</option>
                <option value="eval">{t("eval")}</option>
                <option value="probe">{t("probe")}</option>
                <option value="judge">{t("judge")}</option>
              </select>
              <select
                className="select-plain"
                value={status}
                onChange={(event) => updateParam("status", event.target.value)}
              >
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
              <TraceTable
                items={items}
                showSession
                showUser
                emptyLabel={t("No traces match these filters")}
                onSelectTrace={(tr) => {
                  if (tr.session_id) {
                    openSessionDrawer(tr.session_id, tr.user_id || tr.api_key_name);
                  } else {
                    const uObj = users.find((u) => u.user_id === (tr.user_id || tr.api_key_name));
                    if (uObj) openUserDrawer(uObj);
                  }
                }}
                onSelectSession={(sid, uid) => openSessionDrawer(sid, uid)}
                onSelectUser={(uid) => {
                  const uObj = users.find((u) => u.user_id === uid);
                  if (uObj) openUserDrawer(uObj);
                  else updateParam("user_id", uid);
                }}
              />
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
        </>
      )}

      {drawerPortal}
    </div>
  );
}
