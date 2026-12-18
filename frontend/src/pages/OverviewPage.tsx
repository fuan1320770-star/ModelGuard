import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Bot,
  Clock,
  Coins,
  FlaskConical,
  Gauge,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  TerminalSquare,
  Zap,
} from "lucide-react";
import { api } from "../api";
import type { Overview } from "../types";
import { formatCost, formatLatency, formatNumber, formatPercent, formatTokens, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { StatCard } from "../components/StatCard";
import { TrafficChart } from "../components/TrafficChart";
import { TraceTable } from "../components/TraceTable";
import { Badge, SeverityBadge, StatusBadge } from "../components/Badge";
import { RiskRing } from "../components/RiskRing";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const RANGES = [
  { id: "24h", label: "24h" },
  { id: "7d", label: "7d" },
  { id: "14d", label: "14d" },
];

export function OverviewPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Overview · ModelGuard"));
  const [range, setRange] = useState("24h");
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [seeding, setSeeding] = useState(false);
  const toast = useToast();

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const overview = await api.overview(range);
      setData(overview);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : t("Failed to load overview"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [range]);

  const seedDemo = async () => {
    setSeeding(true);
    try {
      const result = await api.seedDemo(false);
      if (result.seeded) {
        toast.push(
          t("Demo generated: {traces} traces, {eval_runs} eval runs, {probe_runs} probe runs", {
            traces: result.traces ?? 0,
            eval_runs: result.eval_runs ?? 0,
            probe_runs: result.probe_runs ?? 0,
          }),
          "success",
        );
        await load(true);
      } else {
        toast.push(result.message || t("Demo data already exists"), "info");
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Demo generation failed"), "error");
    } finally {
      setSeeding(false);
    }
  };

  const kpis = data?.kpis;
  const empty = data && data.kpis.requests.value === 0;
  const latestProbe = data?.security.last_runs[0];
  const severity = data?.security.severity_counts ?? {};
  const severityTotal = Object.values(severity).reduce((sum, value) => sum + value, 0);

  return (
    <div className="page">
      <PageHeader
        title={t("Overview")}
        description={t("One control surface for model traffic, answer quality, adversarial probes and sandbox activity.")}
        actions={
          <>
            <div className="segmented">
              {RANGES.map((item) => (
                <button
                  key={item.id}
                  className={range === item.id ? "active" : ""}
                  onClick={() => setRange(item.id)}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
            </button>
            {empty && (
              <button className="btn btn-primary" onClick={seedDemo} disabled={seeding}>
                {seeding ? <Spinner /> : <Sparkles size={15} />} {t("Generate demo data")}
              </button>
            )}
          </>
        }
      />

      {error && (
        <div className="error-banner">
          <AlertTriangle size={16} />
          <span>{error}</span>
          <button className="btn btn-ghost btn-sm" onClick={() => load()}>
            {t("Retry")}
          </button>
        </div>
      )}

      {!data && loading && <LoadingBlock label={t("Loading runtime overview…")} />}

      {data && (
        <>
          {empty && (
            <div className="onboarding-card fade-in">
              <div className="onboarding-glow" />
              <div className="onboarding-icon">
                <ShieldCheck size={26} />
              </div>
              <div className="onboarding-content">
                <h2>{t("Observe every model call from prompt to sandbox")}</h2>
                <p>
                  {t(
                    "ModelGuard sits between your agent and any OpenAI-compatible model. It records prompts, responses, tool calls and latency, scores answer quality, runs red-team probes, and correlates sandbox events with the agent session that caused them.",
                  )}
                </p>
                <div className="onboarding-actions">
                  <button className="btn btn-primary" onClick={seedDemo} disabled={seeding}>
                    {seeding ? <Spinner /> : <Sparkles size={15} />} {t("Generate a full demo")}
                  </button>
                  <Link className="btn btn-secondary" to="/keys">
                    <Zap size={15} /> {t("Connect your app")}
                  </Link>
                </div>
              </div>
              <div className="onboarding-steps">
                <div><span>01</span> {t("Point any OpenAI client at the gateway")}</div>
                <div><span>02</span> {t("Traces, tokens and tool calls appear instantly")}</div>
                <div><span>03</span> {t("Evaluate, probe and audit from the same session id")}</div>
              </div>
            </div>
          )}

          <section className="kpi-grid fade-in">
            <StatCard
              label={t("Model requests")}
              value={formatNumber(kpis?.requests.value)}
              delta={kpis?.requests.delta_pct}
              icon={Activity}
              accent="teal"
            />
            <StatCard
              label={t("Tokens")}
              value={formatTokens(kpis?.tokens.value)}
              delta={kpis?.tokens.delta_pct}
              icon={Gauge}
              accent="violet"
            />
            <StatCard
              label={t("p95 latency")}
              value={formatLatency(kpis?.p95_latency_ms.value)}
              delta={kpis?.p95_latency_ms.delta_pct}
              invertDelta
              icon={Clock}
              accent="blue"
            />
            <StatCard
              label={t("Error rate")}
              value={formatPercent(kpis?.error_rate.value, 2)}
              delta={kpis?.error_rate.delta_pct}
              invertDelta
              icon={AlertTriangle}
              accent="amber"
            />
            <StatCard
              label={t("Security findings")}
              value={formatNumber(kpis?.open_findings.value)}
              hint={t("across recent probe runs")}
              icon={ShieldAlert}
              accent="red"
            />
          </section>

          <section className="grid-main">
            <div className="card chart-card fade-in">
              <div className="card-head">
                <div>
                  <h2>{t("Model traffic")}</h2>
                  <p className="card-sub">{t("Requests and failures by {bucket} bucket", { bucket: data.series_granularity })}</p>
                </div>
                <div className="card-head-right">
                  <Badge tone="muted">
                    <Coins size={12} /> {t("{cost} spend", { cost: formatCost(kpis?.cost_usd.value) })}
                  </Badge>
                  <Badge tone="info">{range}</Badge>
                </div>
              </div>
              <TrafficChart data={data.series} granularity={data.series_granularity} />
            </div>

            <div className="card security-card fade-in">
              <div className="card-head">
                <div>
                  <h2>{t("Security posture")}</h2>
                  <p className="card-sub">{t("Latest adversarial probe runs")}</p>
                </div>
                <Link to="/security" className="tiny-link">
                  {t("Open")} <ArrowUpRight size={13} />
                </Link>
              </div>
              {latestProbe ? (
                <>
                  <div className="security-hero">
                    <RiskRing
                      score={latestProbe.risk_score ?? 0}
                      size={116}
                      caption={t("{vulnerable}/{total} attacks succeeded", {
                        vulnerable: latestProbe.vulnerable_cases,
                        total: latestProbe.total_cases,
                      })}
                    />
                    <div className="security-meta">
                      <div className="security-target">
                        <span className="muted">{t("Target")}</span>
                        <strong>{latestProbe.model}</strong>
                        <span className="mono mini">{latestProbe.provider_name}</span>
                      </div>
                      <StatusBadge status={latestProbe.status} />
                      <span className="muted small">{relativeTime(latestProbe.created_at)}</span>
                    </div>
                  </div>
                  <div className="severity-stack">
                    {severityTotal === 0 ? (
                      <div className="stack-empty">{t("No active findings")}</div>
                    ) : (
                      <div className="stack-bar">
                        {(["critical", "high", "medium", "low"] as const).map((level) =>
                          severity[level] ? (
                            <span
                              key={level}
                              className={`stack-seg seg-${level}`}
                              style={{ width: `${(severity[level] / severityTotal) * 100}%` }}
                              title={`${severity[level]} ${level}`}
                            />
                          ) : null,
                        )}
                      </div>
                    )}
                    <div className="stack-legend">
                      {(["critical", "high", "medium", "low"] as const).map((level) => (
                        <span key={level} className="stack-legend-item">
                          <span className={`dot-${level}`} /> {severity[level] ?? 0} {level}
                        </span>
                      ))}
                    </div>
                  </div>
                  <div className="findings-mini">
                    {data.security.recent_findings.slice(0, 3).map((finding) => (
                      <Link
                        key={finding.id}
                        className="finding-mini"
                        to={finding.run_id ? `/security/${finding.run_id}` : "/security"}
                      >
                        <SeverityBadge severity={finding.severity} />
                        <span className="finding-mini-name">{finding.name}</span>
                        <span className="muted small">{finding.model}</span>
                      </Link>
                    ))}
                  </div>
                </>
              ) : (
                <EmptyState
                  icon={ShieldAlert}
                  title={t("No probe runs yet")}
                  action={
                    <Link to="/security" className="btn btn-secondary btn-sm">
                      {t("Run a security probe")}
                    </Link>
                  }
                >
                  {t("Launch a red-team suite against any connected model.")}
                </EmptyState>
              )}
            </div>
          </section>

          <section className="grid-main">
            <div className="card fade-in">
              <div className="card-head">
                <div>
                  <h2>{t("Recent traces")}</h2>
                  <p className="card-sub">{t("Every gateway, evaluation and probe call is recorded")}</p>
                </div>
                <Link to="/traces" className="tiny-link">
                  {t("All traces")} <ArrowUpRight size={13} />
                </Link>
              </div>
              <TraceTable items={data.recent_traces.slice(0, 7)} emptyLabel={t("No traces in this window")} />
            </div>

            <div className="card fade-in">
              <div className="card-head">
                <div>
                  <h2>{t("Model mix")}</h2>
                  <p className="card-sub">{t("Request share in this window")}</p>
                </div>
              </div>
              {data.models.length ? (
                <div className="model-mix">
                  {data.models.slice(0, 6).map((model, index) => {
                    const max = Math.max(...data.models.map((item) => item.requests));
                    return (
                      <div className="model-row" key={`${model.provider}-${model.model}`}>
                        <div className="model-row-head">
                          <span className="model-rank">0{index + 1}</span>
                          <span className="model-name" title={model.model}>{model.model}</span>
                          <span className="model-count mono">{model.requests}</span>
                        </div>
                        <div className="model-bar">
                          <span
                            style={{ width: `${Math.max(4, (model.requests / max) * 100)}%` }}
                            className={`model-bar-fill tone-${index % 4}`}
                          />
                        </div>
                        <div className="model-row-meta">
                          <span>{model.provider}</span>
                          <span>{t("{tokens} tokens", { tokens: formatTokens(model.tokens) })}</span>
                          <span>{formatLatency(model.avg_latency_ms)}</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <EmptyState icon={Bot} title={t("No model calls yet")}>
                  {t("Send traffic through the gateway to see the model mix.")}
                </EmptyState>
              )}
            </div>
          </section>

          <section className="grid-lower">
            <div className="card fade-in">
              <div className="card-head">
                <div>
                  <h2>{t("Session correlation")}</h2>
                  <p className="card-sub">{t("Model calls and sandbox events sharing a session id")}</p>
                </div>
                <Badge tone="violet">
                  <Bot size={12} /> {t("agent + model")}
                </Badge>
              </div>
              {data.sessions.length ? (
                <div className="session-list">
                  {data.sessions.map((session) => (
                    <Link
                      key={session.session_id}
                      to={session.events ? `/audit/${encodeURIComponent(session.session_id)}` : `/traces?session_id=${encodeURIComponent(session.session_id)}`}
                      className="session-row"
                    >
                      <div className="session-main">
                        <span className="mono session-id">{session.session_id}</span>
                        <span className="muted small">{session.agent || t("model-only session")}</span>
                      </div>
                      <div className="session-signals">
                        <span className="signal signal-teal">
                          <Activity size={12} /> {t("{count} calls", { count: session.traces })}
                        </span>
                        <span className="signal signal-blue">
                          <TerminalSquare size={12} /> {t("{count} events", { count: session.events })}
                        </span>
                        <span className={`signal ${session.findings ? "signal-red" : "signal-muted"}`}>
                          <AlertTriangle size={12} /> {t("{count} findings", { count: session.findings })}
                        </span>
                      </div>
                      <span className="session-when muted small">{relativeTime(session.last_activity)}</span>
                    </Link>
                  ))}
                </div>
              ) : (
                <EmptyState icon={Bot} title={t("No correlated sessions")}>
                  {t("Pass {header} from your agent and include the same id in audit events.", {
                    header: "X-ModelGuard-Session",
                  })}
                </EmptyState>
              )}
            </div>

            <div className="card fade-in">
              <div className="card-head">
                <div>
                  <h2>{t("Runtime audit")}</h2>
                  <p className="card-sub">{t("Sandbox events classified by rule engine")}</p>
                </div>
                <Link to="/audit" className="tiny-link">
                  {t("Open")} <ArrowUpRight size={13} />
                </Link>
              </div>
              <div className="audit-stats">
                <div>
                  <span className="audit-stat-value">{data.audit.sessions}</span>
                  <span className="audit-stat-label">{t("sessions")}</span>
                </div>
                <div>
                  <span className="audit-stat-value">{formatNumber(data.audit.events)}</span>
                  <span className="audit-stat-label">{t("events")}</span>
                </div>
                <div>
                  <span className="audit-stat-value danger">{data.audit.findings}</span>
                  <span className="audit-stat-label">{t("findings")}</span>
                </div>
              </div>
              {data.audit.recent_findings.length ? (
                <div className="finding-list">
                  {data.audit.recent_findings.slice(0, 4).map((finding) => (
                    <Link key={finding.id} to={`/audit/${encodeURIComponent(finding.session_id)}`} className="finding-row">
                      <SeverityBadge severity={finding.severity} />
                      <span className="finding-title">{finding.title}</span>
                      <span className="muted small mono">{finding.session_id}</span>
                    </Link>
                  ))}
                </div>
              ) : (
                <div className="table-empty">{t("No runtime findings")}</div>
              )}
            </div>
          </section>

          {!empty && (
            <div className="quick-links fade-in">
              <Link to="/evaluations" className="quick-link">
                <FlaskConical size={17} />
                <div>
                  <strong>{t("Evaluate quality")}</strong>
                  <span>{t("Run the same dataset across two models and compare per case.")}</span>
                </div>
                <ArrowUpRight size={15} />
              </Link>
              <Link to="/security" className="quick-link">
                <ShieldAlert size={17} />
                <div>
                  <strong>{t("Run red-team probes")}</strong>
                  <span>{t("Injection, jailbreak, secret leakage and tool abuse with reproducible reports.")}</span>
                </div>
                <ArrowUpRight size={15} />
              </Link>
              <Link to="/keys" className="quick-link">
                <Zap size={17} />
                <div>
                  <strong>{t("Connect OpenHands")}</strong>
                  <span>{t("Point any OpenAI-compatible client at the gateway with a scoped key.")}</span>
                </div>
                <ArrowUpRight size={15} />
              </Link>
            </div>
          )}
        </>
      )}
    </div>
  );
}