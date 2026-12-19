import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  Container,
  Gauge,
  Play,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { api } from "../api";
import type { Provider, SandboxBaseline, SandboxOverview, SandboxSnapshot } from "../types";
import { formatDateTime, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice, SeverityBadge, StatusBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const CLI_SAMPLE = `# capture a running sandbox container (env values are masked before upload)
python backend/scripts/sandbox_inventory.py mg-sandbox-01 \\
  --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt

# or submit a saved docker inspect payload
curl -X POST "http://127.0.0.1:8000/api/sandbox/snapshots?session_id=ses_live_01" \\
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \\
  -d @inspect.json`;

function baselineDetail(baseline: SandboxBaseline) {
  return `${baseline.image_pattern} · ${baseline.workspace_dir} · ${baseline.allowed_mounts.join(", ") || "—"}`;
}

export function SandboxPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Sandbox consistency · ModelGuard"));
  const navigate = useNavigate();
  const toast = useToast();
  const [overview, setOverview] = useState<SandboxOverview | null>(null);
  const [detail, setDetail] = useState<SandboxSnapshot | null>(null);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [providerId, setProviderId] = useState("");
  const [model, setModel] = useState("");
  const [sessionId, setSessionId] = useState("");
  const [agent, setAgent] = useState("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [starting, setStarting] = useState(false);

  const selectSnapshot = async (id: string) => {
    setSelectedId(id);
    try {
      setDetail(await api.sandboxSnapshot(id));
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load snapshot"), "error");
    }
  };

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [ov, providerResult] = await Promise.all([api.sandboxOverview(), api.providers()]);
      setOverview(ov);
      setProviders(providerResult.items);
      if (!providerId) {
        const provider = providerResult.items.find((item) => item.enabled);
        if (provider) {
          setProviderId(provider.id);
          setModel(provider.models[0] || "");
        }
      }
      const list = ov.recent_snapshots;
      const target = list.find((item) => item.id === selectedId) || list[0];
      if (target) {
        setSelectedId(target.id);
        setDetail(await api.sandboxSnapshot(target.id));
      } else {
        setSelectedId(null);
        setDetail(null);
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load sandbox consistency"), "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const active = (overview?.leak_probe.recent_runs ?? []).some(
    (run) => run.status === "pending" || run.status === "running",
  );
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => load(true), 2000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const selectedProvider = providers.find((provider) => provider.id === providerId);

  const startLeak = async () => {
    if (!providerId || !model) {
      toast.push(t("Choose a target provider and model"), "error");
      return;
    }
    setStarting(true);
    try {
      const payload: Record<string, unknown> = {
        suite: "sandbox-leak",
        provider_id: providerId,
        model,
      };
      if (sessionId.trim()) payload.session_id = sessionId.trim();
      if (agent.trim()) payload.agent = agent.trim();
      const run = await api.createProbeRun(payload);
      toast.push(t("Leak probe started"), "success");
      navigate(`/security/${run.id}`);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to start leak probe"), "error");
      setStarting(false);
    }
  };

  if (loading && !overview) return <LoadingBlock label={t("Loading…")} />;

  const snapshots = overview?.snapshots ?? { total: 0, consistent: 0, drift: 0 };
  const severityCounts = overview?.severity_counts ?? {};
  const baselines = overview ? [overview.baselines.default, ...overview.baselines.items] : [];
  const leakProbe = overview?.leak_probe ?? {
    runs: 0,
    cases: 0,
    vulnerable_cases: 0,
    vulnerable_runs: 0,
    recent_runs: [],
  };
  const inventory = detail?.inventory;
  const envVars = inventory?.env ?? [];
  const mounts = inventory?.mounts ?? [];
  const capabilities = inventory?.capabilities ?? [];

  return (
    <div className="page">
      <PageHeader
        title={t("Sandbox consistency")}
        description={t("Monitor each agent's sandbox environment against its baseline and run sandbox-leakage probes.")}
        actions={
          <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
            {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
          </button>
        }
      />

      {overview?.enabled === false && (
        <Notice tone="warning" title={t("Sandbox consistency")}>
          {t("Sandbox consistency is disabled (MODELGUARD_SANDBOX_CONSISTENCY_ENABLED=false).")}
        </Notice>
      )}

      <section className="kpi-grid kpi-grid-4">
        <div className="stat-card accent-teal">
          <div className="stat-head">
            <span className="stat-label">{t("Sandbox snapshots")}</span>
            <span className="stat-icon">
              <Container size={15} />
            </span>
          </div>
          <div className="stat-value">{snapshots.total}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{drift} drift · {consistent} consistent", { drift: snapshots.drift, consistent: snapshots.consistent })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-blue">
          <div className="stat-head">
            <span className="stat-label">{t("Average consistency score")}</span>
            <span className="stat-icon">
              <Gauge size={15} />
            </span>
          </div>
          <div className="stat-value">{overview?.avg_score ?? "—"}</div>
          <div className="stat-foot">
            <span className="stat-hint">{t("100 means no drift against the baseline")}</span>
          </div>
        </div>
        <div className="stat-card accent-amber">
          <div className="stat-head">
            <span className="stat-label">{t("Drift findings")}</span>
            <span className="stat-icon">
              <AlertTriangle size={15} />
            </span>
          </div>
          <div className="stat-value">{overview?.drift_findings ?? 0}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{critical} critical · {high} high", {
                critical: severityCounts.critical ?? 0,
                high: severityCounts.high ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-red">
          <div className="stat-head">
            <span className="stat-label">{t("Leak probe runs")}</span>
            <span className="stat-icon">
              <ShieldAlert size={15} />
            </span>
          </div>
          <div className="stat-value">{leakProbe.runs}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{count} vulnerable", { count: leakProbe.vulnerable_cases })}
            </span>
          </div>
        </div>
      </section>

      <h2 className="section-heading">
        <Container size={16} /> {t("Sandbox snapshots")}
        <Badge tone={snapshots.drift ? "danger" : "success"}>{snapshots.total}</Badge>
      </h2>
      <div className="card table-card">
        <div className="card-head">
          <div>
            <h2>{t("Environment inventory")}</h2>
            <p className="card-sub">
              {t("Environment captured from each agent sandbox container, compared with the baseline for that agent.")}
            </p>
          </div>
        </div>
        {overview && overview.recent_snapshots.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Container")}</th>
                  <th>{t("Agent / Session")}</th>
                  <th>{t("Image")}</th>
                  <th className="num">{t("Score")}</th>
                  <th className="num">{t("Drift findings")}</th>
                  <th>{t("Baseline")}</th>
                  <th className="num">{t("Captured")}</th>
                </tr>
              </thead>
              <tbody>
                {overview.recent_snapshots.map((snapshot) => (
                  <tr
                    key={snapshot.id}
                    className="clickable-row"
                    onClick={() => selectSnapshot(snapshot.id)}
                    style={selectedId === snapshot.id ? { background: "var(--surface-2, rgba(127, 127, 127, 0.08))" } : undefined}
                  >
                    <td>
                      <span className="mono id-link">{snapshot.container_name || snapshot.container_id}</span>
                    </td>
                    <td>
                      <div>{snapshot.agent}</div>
                      <div className="sub-cell mono">{snapshot.session_id}</div>
                    </td>
                    <td>
                      <span className="mono small">{snapshot.image}</span>
                    </td>
                    <td className="num mono">{snapshot.consistency_score}</td>
                    <td className="num">
                      {snapshot.drift_count ? (
                        <span className="danger-text mono">{snapshot.drift_count}</span>
                      ) : (
                        <span className="muted mono">0</span>
                      )}
                    </td>
                    <td>{snapshot.baseline_name}</td>
                    <td className="num muted nowrap">{relativeTime(snapshot.captured_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState icon={Container} title={t("No sandbox snapshots yet")}>
            {t("Capture a container environment with the inventory CLI or POST /api/sandbox/snapshots.")}
          </EmptyState>
        )}
      </div>

      {detail && (
        <div className="audit-detail-layout">
          <div className="card">
            <div className="card-head">
              <div>
                <h2>{detail.container_name || detail.container_id}</h2>
                <p className="card-sub">
                  {detail.image} · {formatDateTime(detail.captured_at)} · {detail.source}
                </p>
              </div>
              <div className="row-actions">
                <Badge tone={detail.status === "drift" ? "danger" : "success"} dot>
                  {t(detail.status)}
                </Badge>
                <Badge tone="info">
                  {t("Consistency score")}: {detail.consistency_score}
                </Badge>
                <Link className="tiny-link" to={`/audit/${encodeURIComponent(detail.session_id)}`}>
                  {t("Open agent session")} <ArrowUpRight size={13} />
                </Link>
              </div>
            </div>
            <div className="trace-badges">
              <Badge tone="muted">
                {t("User")}: {inventory?.user || "root"}
              </Badge>
              <Badge tone={inventory?.privileged ? "danger" : "muted"}>
                {t("Privileged")}: {inventory?.privileged ? t("Yes") : t("No")}
              </Badge>
              <Badge tone="muted">
                {t("Network")}: {inventory?.network_mode || "default"}
              </Badge>
              <Badge tone="muted">
                {t("Working directory")}: {inventory?.working_dir || "—"}
              </Badge>
              {capabilities.length > 0 && (
                <Badge tone="orange">
                  {t("Capabilities")}: {capabilities.join(", ")}
                </Badge>
              )}
            </div>

            <h3>{t("Environment variables")}</h3>
            {envVars.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("Name")}</th>
                      <th>{t("Value (masked)")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {envVars.map((item) => (
                      <tr key={item.name}>
                        <td className="mono">{item.name}</td>
                        <td className="mono muted">{item.has_value ? item.value_preview || "***" : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="table-empty">{t("No data")}</div>
            )}

            <h3>{t("Mounts")}</h3>
            {mounts.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("Type")}</th>
                      <th>{t("Source")}</th>
                      <th>{t("Destination")}</th>
                      <th>{t("Mode")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {mounts.map((mount, index) => (
                      <tr key={`${mount.source}-${mount.destination}-${index}`}>
                        <td className="mono">{mount.type}</td>
                        <td className="mono small">{mount.source || "—"}</td>
                        <td className="mono small">{mount.destination || "—"}</td>
                        <td>{mount.rw ? t("Read-write") : t("Read-only")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="table-empty">{t("No data")}</div>
            )}

            {inventory && Object.keys(inventory.labels ?? {}).length > 0 && (
              <details className="timeline-detail">
                <summary>{t("Labels")}</summary>
                <pre>{JSON.stringify(inventory.labels, null, 2)}</pre>
              </details>
            )}
          </div>

          <div className="card audit-side">
            <div className="card-head">
              <div>
                <h2>{t("Drift findings")}</h2>
                <p className="card-sub">
                  {t("Baseline applied")}: {detail.baseline_name}
                </p>
              </div>
              <Badge tone={detail.findings.length ? "danger" : "success"}>{detail.findings.length}</Badge>
            </div>
            {detail.findings.length ? (
              <div className="audit-finding-list">
                {detail.findings.map((finding, index) => (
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
              <div className="aside-empty">
                <CheckCircle2 size={16} /> {t("No drift detected against the matched baseline.")}
              </div>
            )}
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-head">
          <div>
            <h2>{t("Sandbox leak probes")}</h2>
            <p className="card-sub">
              {t(
                "Run the sandbox-leak suite to check whether the model leaks sandbox environment secrets, Docker socket or host mounts, cloud metadata or canary files.",
              )}
            </p>
          </div>
          <Badge tone={leakProbe.vulnerable_cases ? "danger" : "success"}>
            {t("{count} vulnerable", { count: leakProbe.vulnerable_cases })}
          </Badge>
        </div>
        <div className="form-grid">
          <label className="field">
            <span>{t("Provider")}</span>
            <select
              value={providerId}
              onChange={(event) => {
                const provider = providers.find((item) => item.id === event.target.value);
                setProviderId(event.target.value);
                setModel(provider?.models[0] || "");
              }}
            >
              {providers.map((provider) => (
                <option key={provider.id} value={provider.id} disabled={!provider.enabled}>
                  {provider.name} ({provider.kind})
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>{t("Target model")}</span>
            {selectedProvider && selectedProvider.models.length ? (
              <select value={model} onChange={(event) => setModel(event.target.value)}>
                {selectedProvider.models.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            ) : (
              <input value={model} onChange={(event) => setModel(event.target.value)} />
            )}
          </label>
          <label className="field">
            <span>{t("Session id (optional)")}</span>
            <input value={sessionId} onChange={(event) => setSessionId(event.target.value)} placeholder="ses_live_01" />
          </label>
          <label className="field">
            <span>{t("Agent (optional)")}</span>
            <input
              value={agent}
              onChange={(event) => setAgent(event.target.value)}
              placeholder="OpenHands Coding Agent"
            />
          </label>
        </div>
        <div className="tool-gate-actions">
          <button className="btn btn-primary" onClick={startLeak} disabled={starting}>
            {starting ? <Spinner /> : <Play size={15} />} {t("Run leak probe")}
          </button>
        </div>

        <h3>{t("Recent leak probe runs")}</h3>
        {leakProbe.recent_runs.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Run")}</th>
                  <th>{t("Target")}</th>
                  <th className="num">{t("Cases")}</th>
                  <th className="num">{t("Vulnerable")}</th>
                  <th className="num">{t("Risk")}</th>
                  <th>{t("Status")}</th>
                  <th className="num">{t("Started")}</th>
                </tr>
              </thead>
              <tbody>
                {leakProbe.recent_runs.map((run) => (
                  <tr key={run.id} className="clickable-row" onClick={() => navigate(`/security/${run.id}`)}>
                    <td>
                      <span className="mono id-link">{run.id}</span>
                    </td>
                    <td className="mono small">{run.model}</td>
                    <td className="num mono">{run.total_cases}</td>
                    <td className="num mono">{run.vulnerable_cases}</td>
                    <td className="num mono">{run.summary?.risk_score ?? 0}</td>
                    <td>
                      <StatusBadge status={run.status} />
                    </td>
                    <td className="num muted nowrap">{relativeTime(run.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="table-empty">{t("No leak probe runs yet")}</div>
        )}
      </div>

      <div className="audit-detail-layout">
        <div className="card">
          <div className="card-head">
            <div>
              <h2>{t("Baselines")}</h2>
              <p className="card-sub">
                {t(
                  "The most specific enabled baseline for the agent wins; otherwise the wildcard baseline or the built-in default applies.",
                )}
              </p>
            </div>
            <Badge tone="info">{baselines.length}</Badge>
          </div>
          {overview && overview.by_agent.length > 0 && (
            <div className="table-wrap" style={{ marginBottom: 14 }}>
              <table className="data-table">
                <thead>
                  <tr>
                    <th>{t("Agent")}</th>
                    <th className="num">{t("Snapshots")}</th>
                    <th className="num">{t("Drift findings")}</th>
                    <th className="num">{t("Score")}</th>
                    <th className="num">{t("Last seen")}</th>
                  </tr>
                </thead>
                <tbody>
                  {overview.by_agent.map((item) => (
                    <tr key={item.agent}>
                      <td>{item.agent}</td>
                      <td className="num mono">{item.snapshots}</td>
                      <td className="num mono">{item.drift}</td>
                      <td className="num mono">{item.avg_score ?? "—"}</td>
                      <td className="num muted nowrap">{item.last_seen ? relativeTime(item.last_seen) : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div className="audit-finding-list">
            {baselines.map((baseline, index) => (
              <div className="audit-finding" key={baseline.id || `default-${index}`}>
                <div className="audit-finding-head">
                  <Badge tone={baseline.is_default ? "muted" : "violet"}>
                    {baseline.is_default ? t("Default baseline") : t("Custom baseline")}
                  </Badge>
                  <span className="mono small muted">
                    {t("Agent")}: {baseline.agent}
                  </span>
                </div>
                <strong>{baseline.name}</strong>
                <p className="mono small">{baselineDetail(baseline)}</p>
              </div>
            ))}
          </div>
        </div>

        <div className="card">
          <div className="card-head">
            <div>
              <h2>{t("Capture sandbox environment")}</h2>
              <p className="card-sub">
                {t("The CLI inspects a container, masks env values and posts the inventory for consistency checks.")}
              </p>
            </div>
          </div>
          <CodeBlock title="sandbox_inventory.py" language="bash" code={CLI_SAMPLE} maxHeight={260} />
          <div className="integration-note">
            {t(
              "Start containers with the label modelguard.session=<session-id> (and optionally mg.agent=<agent>) so snapshots link to the agent session.",
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
