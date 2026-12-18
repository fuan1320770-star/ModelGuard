import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Boxes,
  RefreshCw,
  TerminalSquare,
} from "lucide-react";
import { api } from "../api";
import type { AuditFinding, AuditSession } from "../types";
import { relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, SeverityBadge, StatusBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const SAMPLE_EVENT = `curl -X POST http://127.0.0.1:8000/api/audit/events \\
  -H "Content-Type: application/json" \\
  -d '{
    "events": [{
      "session_id": "ses_live_01",
      "type": "file.read",
      "target": "/home/agent/.ssh/id_rsa",
      "agent": "openhands",
      "source": "sandbox",
      "detail": {"path": "/home/agent/.ssh/id_rsa"}
    }]
  }'`;

export function AuditPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Runtime audit · ModelGuard"));
  const navigate = useNavigate();
  const toast = useToast();
  const [sessions, setSessions] = useState<AuditSession[]>([]);
  const [findings, setFindings] = useState<AuditFinding[]>([]);
  const [loading, setLoading] = useState(true);

  const load = async () => {
    setLoading(true);
    try {
      const [sessionResult, findingResult] = await Promise.all([
        api.auditSessions(),
        api.auditFindings(100),
      ]);
      setSessions(sessionResult.items);
      setFindings(findingResult.items);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load audit data", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const totalEvents = sessions.reduce((sum, session) => sum + session.event_count, 0);
  const totalFindings = sessions.reduce((sum, session) => sum + session.finding_count, 0);
  const critical = findings.filter((item) => item.severity === "critical").length;
  const high = findings.filter((item) => item.severity === "high").length;

  return (
    <div className="page">
      <PageHeader
        title={t("Runtime audit")}
        description={t("Sandbox events classified by a deterministic rule engine, linked to the agent session and its model calls.")}
        actions={
          <button className="btn btn-ghost" onClick={load} disabled={loading}>
            {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
          </button>
        }
      />

      <section className="kpi-grid kpi-grid-4">
        <div className="stat-card accent-teal">
          <div className="stat-head"><span className="stat-label">{t("Agent sessions")}</span><span className="stat-icon"><Boxes size={15} /></span></div>
          <div className="stat-value">{sessions.length}</div>
          <div className="stat-foot"><span className="stat-hint">{t("correlated by session id")}</span></div>
        </div>
        <div className="stat-card accent-blue">
          <div className="stat-head"><span className="stat-label">{t("Sandbox events")}</span><span className="stat-icon"><Activity size={15} /></span></div>
          <div className="stat-value">{totalEvents}</div>
          <div className="stat-foot"><span className="stat-hint">{t("files, commands, network, containers")}</span></div>
        </div>
        <div className="stat-card accent-amber">
          <div className="stat-head"><span className="stat-label">{t("Findings")}</span><span className="stat-icon"><AlertTriangle size={15} /></span></div>
          <div className="stat-value">{totalFindings}</div>
          <div className="stat-foot"><span className="stat-hint">{t("{count} high severity", { count: high })}</span></div>
        </div>
        <div className="stat-card accent-red">
          <div className="stat-head"><span className="stat-label">{t("Critical")}</span><span className="stat-icon"><AlertTriangle size={15} /></span></div>
          <div className="stat-value">{critical}</div>
          <div className="stat-foot"><span className="stat-hint">{t("requires immediate triage")}</span></div>
        </div>
      </section>

      {loading ? (
        <LoadingBlock label={t("Loading audit sessions…")} />
      ) : (
        <div className="audit-layout">
          <div className="card table-card">
            <div className="card-head">
              <div>
                <h2>{t("Sessions")}</h2>
                <p className="card-sub">{t("Open any session to see events, findings and model calls together")}</p>
              </div>
            </div>
            {sessions.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("Session")}</th>
                      <th>{t("Agent")}</th>
                      <th className="num">{t("Events")}</th>
                      <th className="num">{t("Findings")}</th>
                      <th>{t("Status")}</th>
                      <th className="num">{t("Last activity")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sessions.map((session) => (
                      <tr
                        key={session.id}
                        className="clickable-row"
                        onClick={() => navigate(`/audit/${encodeURIComponent(session.id)}`)}
                      >
                        <td>
                          <span className="mono id-link">{session.id}</span>
                        </td>
                        <td>{session.agent}</td>
                        <td className="num mono">{session.event_count}</td>
                        <td className="num">
                          {session.finding_count ? (
                            <span className="danger-text mono">{session.finding_count}</span>
                          ) : (
                            <span className="muted mono">0</span>
                          )}
                        </td>
                        <td><StatusBadge status={session.status} /></td>
                        <td className="num muted nowrap">{relativeTime(session.last_event_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState icon={TerminalSquare} title={t("No audit sessions")}>
                {t("Post sandbox events to the ingestion API or run the Docker collector.")}
              </EmptyState>
            )}
          </div>

          <div className="card audit-findings-card">
            <div className="card-head">
              <div>
                <h2>{t("Recent findings")}</h2>
                <p className="card-sub">{t("Latest rule matches")}</p>
              </div>
              <Badge tone={findings.length ? "orange" : "success"}>{findings.length}</Badge>
            </div>
            {findings.length ? (
              <div className="finding-list">
                {findings.slice(0, 8).map((finding) => (
                  <Link
                    key={finding.id}
                    to={`/audit/${encodeURIComponent(finding.session_id)}`}
                    className="finding-row"
                  >
                    <SeverityBadge severity={finding.severity} />
                    <div className="finding-row-text">
                      <span className="finding-title">{finding.title}</span>
                      <span className="muted small mono">{finding.session_id}</span>
                    </div>
                    <ArrowUpRight size={13} className="muted" />
                  </Link>
                ))}
              </div>
            ) : (
              <div className="table-empty">{t("No findings yet")}</div>
            )}
          </div>
        </div>
      )}

      <div className="card integration-card">
        <div className="card-head">
          <div>
            <h2>{t("Ingest sandbox events")}</h2>
            <p className="card-sub">
              {t("Any sandbox runtime can post events. The same session id flows into model traces for correlation.")}
            </p>
          </div>
          <Badge tone="info"><TerminalSquare size={11} /> {t("REST ingestion")}</Badge>
        </div>
        <CodeBlock title="POST /api/audit/events" language="bash" code={SAMPLE_EVENT} maxHeight={240} />
        <div className="integration-note">
          {t(
            "A Docker collector is included in backend/scripts/docker_collector.py. Start sandbox containers with the label modelguard.session=<session-id> and it will forward container, exec, network and stats events into this timeline.",
          )}
        </div>
      </div>
    </div>
  );
}