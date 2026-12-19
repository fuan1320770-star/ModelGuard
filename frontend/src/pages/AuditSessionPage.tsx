import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  AlertTriangle,
  ArrowUpRight,
  Bot,
  Clock,
  Copy,
  Cpu,
  Fingerprint,
  RefreshCw,
  TerminalSquare,
} from "lucide-react";
import { api } from "../api";
import type { SessionDetail } from "../types";
import { formatDateTime, formatNumber, formatTime, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, SeverityBadge, StatusBadge } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { TraceTable } from "../components/TraceTable";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

export function AuditSessionPage() {
  const { sessionId = "" } = useParams();
  const { t } = usePreferences();
  useDocumentTitle(t("Session audit · ModelGuard"));
  const [data, setData] = useState<SessionDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();

  const load = async () => {
    setLoading(true);
    try {
      const detail = await api.auditSession(sessionId);
      setData(detail);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load session");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  const copy = async () => {
    await navigator.clipboard.writeText(sessionId).catch(() => undefined);
    toast.push("Session id copied", "success");
  };

  if (loading && !data) return <LoadingBlock label={t("Loading session timeline…")} />;
  if (error || !data) {
    return (
      <div className="page">
        <PageHeader title={sessionId} back={{ to: "/audit", label: t("Runtime audit") }} />
        <div className="card">
          <EmptyState
            icon={TerminalSquare}
            title={t("No audit events for this session")}
            action={
              <Link className="btn btn-secondary btn-sm" to={`/traces?session_id=${encodeURIComponent(sessionId)}`}>
                {t("View model traces")}
              </Link>
            }
          >
            {t("The session may only contain model traffic, without sandbox events.")}
          </EmptyState>
        </div>
      </div>
    );
  }

  const { session, events, findings, traces } = data;
  const sandboxSnapshots = data.sandbox_snapshots ?? [];
  const latestSnapshot = sandboxSnapshots[0];

  return (
    <div className="page">
      <PageHeader
        back={{ to: "/audit", label: t("Runtime audit") }}
        eyebrow={t("Agent session · started {time}", { time: formatDateTime(session.started_at) })}
        title={session.id}
        description={session.agent}
        actions={
          <>
            <button className="btn btn-ghost" onClick={copy}>
              <Copy size={15} /> {t("Copy ID")}
            </button>
            <button className="btn btn-ghost" onClick={load} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />}
            </button>
          </>
        }
      />

      <div className="trace-badges">
        <StatusBadge status={session.status} />
        <Badge tone="violet">
          <Bot size={11} /> {session.agent}
        </Badge>
        <Badge tone="muted">
          {t("last event {time}", { time: relativeTime(session.last_event_at) })}
        </Badge>
      </div>

      <section className="metric-row">
        <div className="metric-tile">
          <span className="metric-icon"><TerminalSquare size={15} /></span>
          <span className="metric-label">{t("Sandbox events")}</span>
          <span className="metric-value mono">{session.event_count}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><AlertTriangle size={15} /></span>
          <span className="metric-label">{t("Findings")}</span>
          <span className="metric-value mono" style={{ color: findings.length ? "var(--danger)" : undefined }}>
            {findings.length}
          </span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Cpu size={15} /></span>
          <span className="metric-label">{t("Model calls")}</span>
          <span className="metric-value mono">{data.model_calls}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Fingerprint size={15} /></span>
          <span className="metric-label">{t("Tokens via session")}</span>
          <span className="metric-value mono">{formatNumber(data.total_tokens)}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Clock size={15} /></span>
          <span className="metric-label">First event</span>
          <span className="metric-value mono small-value">{formatTime(data.first_event_at)}</span>
        </div>
      </section>

      {latestSnapshot && (
        <div className="card">
          <div className="card-head">
            <div>
              <h2>{t("Sandbox environment")}</h2>
              <p className="card-sub">{t("Latest snapshot of the agent's sandbox environment against its baseline.")}</p>
            </div>
            <Link className="tiny-link" to="/sandbox">
              {t("Open sandbox consistency")} <ArrowUpRight size={13} />
            </Link>
          </div>
          <div className="trace-badges">
            <Badge tone="muted">{latestSnapshot.container_name || latestSnapshot.container_id}</Badge>
            <Badge tone="muted">{latestSnapshot.image}</Badge>
            <Badge tone={latestSnapshot.status === "drift" ? "danger" : "success"} dot>
              {t(latestSnapshot.status)}
            </Badge>
            <Badge tone="info">
              {t("Consistency score")}: {latestSnapshot.consistency_score}
            </Badge>
            <Badge tone="muted">
              {t("Baseline applied")}: {latestSnapshot.baseline_name}
            </Badge>
          </div>
          {latestSnapshot.findings.length ? (
            <div className="audit-finding-list">
              {latestSnapshot.findings.map((finding, index) => (
                <div className="audit-finding" key={`${finding.rule_id}-${index}`}>
                  <div className="audit-finding-head">
                    <SeverityBadge severity={finding.severity} />
                    <span className="mono small muted">{finding.rule_id}</span>
                  </div>
                  <strong>{finding.title}</strong>
                  <p>{finding.description}</p>
                </div>
              ))}
            </div>
          ) : (
            <div className="aside-empty">{t("No drift in the latest snapshot.")}</div>
          )}
        </div>
      )}

      <div className="audit-detail-layout">
        <div className="card">
          <div className="card-head">
            <div>
              <h2>Event timeline</h2>
              <p className="card-sub">Chronological sandbox activity with rule engine severity</p>
            </div>
            <Badge tone={events.length ? "info" : "muted"}>{events.length} events</Badge>
          </div>
          {events.length ? (
            <div className="timeline">
              {events.map((event) => (
                <div className={`timeline-item sev-${event.severity}`} key={event.id}>
                  <span className="timeline-dot" />
                  <div className="timeline-content">
                    <div className="timeline-head">
                      <span className="mono timeline-time">{formatTime(event.ts)}</span>
                      <Badge tone="info">{event.type}</Badge>
                      <span className="muted small">{event.source}</span>
                      <span className="timeline-spacer" />
                      <SeverityBadge severity={event.severity} />
                    </div>
                    <div className="timeline-target mono">{event.target || "—"}</div>
                    {Object.keys(event.detail).length > 0 && (
                      <details className="timeline-detail">
                        <summary>payload</summary>
                        <pre>{JSON.stringify(event.detail, null, 2)}</pre>
                      </details>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="table-empty">No events recorded</div>
          )}
        </div>

        <div className="card audit-side">
          <div className="card-head">
            <div>
              <h2>Findings</h2>
              <p className="card-sub">Rules triggered in this session</p>
            </div>
            <Badge tone={findings.length ? "danger" : "success"}>{findings.length}</Badge>
          </div>
          {findings.length ? (
            <div className="audit-finding-list">
              {findings.map((finding) => (
                <div className="audit-finding" key={finding.id}>
                  <div className="audit-finding-head">
                    <SeverityBadge severity={finding.severity} />
                    <span className="mono small muted">{finding.rule_id}</span>
                  </div>
                  <strong>{finding.title}</strong>
                  <p>{finding.description}</p>
                  <span className="muted small">event {finding.event_id}</span>
                </div>
              ))}
            </div>
          ) : (
            <div className="aside-empty">No rule matches for this session.</div>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-head">
          <div>
            <h2>Linked model calls</h2>
            <p className="card-sub">
              Traces carrying <code>session_id={session.id}</code>
            </p>
          </div>
          <Link className="tiny-link" to={`/traces?session_id=${encodeURIComponent(session.id)}`}>
            Open in traces <ArrowUpRight size={13} />
          </Link>
        </div>
        <TraceTable
          items={traces}
          emptyLabel="No model calls recorded under this session id yet"
        />
      </div>
    </div>
  );
}