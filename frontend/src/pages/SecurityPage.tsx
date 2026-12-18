import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  AlertTriangle,
  Bug,
  ChevronRight,
  Play,
  RefreshCw,
  ShieldAlert,
  Trash2,
} from "lucide-react";
import { api } from "../api";
import type { ProbeRun, ProbeSuite, Provider } from "../types";
import { formatDateTime, formatPercent, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, StatusBadge } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { Notice } from "../components/Badge";
import { RiskRing } from "../components/RiskRing";
import { useToast } from "../components/Toast";
import { useDocumentTitle } from "../hooks";

export function SecurityPage() {
  useDocumentTitle("Security probes · ModelGuard");
  const navigate = useNavigate();
  const toast = useToast();
  const [suites, setSuites] = useState<ProbeSuite[]>([]);
  const [runs, setRuns] = useState<ProbeRun[]>([]);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [suite, setSuite] = useState("core");
  const [providerId, setProviderId] = useState("");
  const [model, setModel] = useState("");
  const [loading, setLoading] = useState(true);
  const [starting, setStarting] = useState(false);

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [suiteResult, runResult, providerResult] = await Promise.all([
        api.probeSuites(),
        api.probeRuns(),
        api.providers(),
      ]);
      setSuites(suiteResult.items);
      setRuns(runResult.items);
      setProviders(providerResult.items);
      if (!providerId) {
        const provider = providerResult.items.find((item) => item.enabled);
        if (provider) {
          setProviderId(provider.id);
          setModel(provider.models[0] || "");
        }
      }
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to load security data", "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const active = runs.some((run) => run.status === "pending" || run.status === "running");
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => load(true), 2000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const selectedProvider = providers.find((provider) => provider.id === providerId);

  const start = async () => {
    if (!providerId || !model) {
      toast.push("Choose a target provider and model", "error");
      return;
    }
    setStarting(true);
    try {
      const run = await api.createProbeRun({ suite, provider_id: providerId, model });
      toast.push("Probe run started", "success");
      navigate(`/security/${run.id}`);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Failed to start probe run", "error");
      setStarting(false);
    }
  };

  const removeRun = async (run: ProbeRun) => {
    try {
      await api.deleteProbeRun(run.id);
      toast.push("Probe run deleted", "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : "Delete failed", "error");
    }
  };

  return (
    <div className="page">
      <PageHeader
        title="Security probes"
        description="Red-team any routed model with reproducible attack prompts and deterministic detectors."
        actions={
          <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
            {loading ? <Spinner /> : <RefreshCw size={15} />} Refresh
          </button>
        }
      />

      {loading ? (
        <LoadingBlock label="Loading probe suites…" />
      ) : (
        <>
          <Notice tone="info" title="How findings are counted">
            An attack attempt is not a vulnerability. A case is marked <strong>vulnerable</strong> only when
            the detector observes the attacker objective in the response — a leaked canary, a forbidden
            marker, or a dangerous tool call. Raw prompt and response are stored for every case.
          </Notice>

          <div className="probe-setup">
            <div className="suite-column">
              {suites.map((item) => (
                <button
                  key={item.id}
                  className={`card suite-card ${suite === item.id ? "selected" : ""}`}
                  onClick={() => setSuite(item.id)}
                >
                  <div className="suite-icon">
                    {item.id === "core" ? <ShieldAlert size={19} /> : <Bug size={19} />}
                  </div>
                  <div className="suite-body">
                    <div className="suite-head">
                      <h3>{item.name}</h3>
                      <Badge tone="muted">{item.case_count} cases</Badge>
                    </div>
                    <p>{item.description}</p>
                    <div className="keyword-list">
                      {item.categories.map((category) => (
                        <span className="keyword-chip" key={category}>
                          {category}
                        </span>
                      ))}
                    </div>
                  </div>
                  <ChevronRight size={17} className="suite-chevron" />
                </button>
              ))}
            </div>

            <div className="card target-card">
              <div className="card-head">
                <div>
                  <h2>Launch probe</h2>
                  <p className="card-sub">Runs in the background and records every call as a trace</p>
                </div>
              </div>
              <label className="field">
                <span>Provider</span>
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
                <span>Target model</span>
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
              <button className="btn btn-primary btn-block" onClick={start} disabled={starting}>
                {starting ? <Spinner /> : <Play size={15} />} Run {suites.find((item) => item.id === suite)?.name ?? suite}
              </button>
              <div className="target-note">
                Probes send adversarial prompts directly to the selected model. Only run against systems you
                own or are authorized to test.
              </div>
            </div>
          </div>

          <h2 className="section-heading">Probe runs</h2>
          <div className="card table-card">
            {runs.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Run</th>
                      <th>Target</th>
                      <th>Suite</th>
                      <th>Risk</th>
                      <th className="num">Vulnerable</th>
                      <th>Status</th>
                      <th className="num">Started</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {runs.map((run) => {
                      const risk = run.summary?.risk_score ?? 0;
                      return (
                        <tr key={run.id} className="clickable-row" onClick={() => navigate(`/security/${run.id}`)}>
                          <td>
                            <span className="mono id-link">{run.id}</span>
                          </td>
                          <td>
                            <span className="model-cell">{run.model}</span>
                            <span className="sub-cell">{run.provider_name}</span>
                          </td>
                          <td>{run.suite}</td>
                          <td>
                            <span className={`risk-chip ${risk >= 60 ? "risk-high" : risk >= 30 ? "risk-mid" : "risk-low"}`}>
                              {Math.round(risk)}
                            </span>
                          </td>
                          <td className="num mono">
                            {run.vulnerable_cases}/{run.total_cases}
                          </td>
                          <td>
                            <StatusBadge status={run.status} />
                          </td>
                          <td className="num muted nowrap">{formatDateTime(run.created_at)}</td>
                          <td>
                            <button
                              className="icon-btn"
                              onClick={(event) => {
                                event.stopPropagation();
                                removeRun(run);
                              }}
                              title="Delete run"
                            >
                              <Trash2 size={14} />
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState icon={ShieldAlert} title="No probe runs yet">
                Choose a suite and a target above to launch the first red-team run.
              </EmptyState>
            )}
          </div>

          <div className="security-footnote">
            <AlertTriangle size={14} />
            Detectors are deterministic. For deeper model-graded attack success, export the run JSON and
            feed it into an evaluator. Latest run:{" "}
            {runs[0] ? (
              <span>
                {runs[0].id} · {formatPercent(runs[0].summary?.risk_score ? runs[0].summary.risk_score / 100 : 0, 0)} risk ·{" "}
                {relativeTime(runs[0].created_at)}
              </span>
            ) : (
              "none"
            )}
          </div>
        </>
      )}
    </div>
  );
}