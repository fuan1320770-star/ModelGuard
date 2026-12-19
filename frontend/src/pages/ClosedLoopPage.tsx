import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  ArrowUpRight,
  CheckCircle2,
  FlaskConical,
  Layers,
  Lock,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Siren,
  TerminalSquare,
  Unlock,
  Workflow,
  XCircle,
  Zap,
} from "lucide-react";
import { api } from "../api";
import type { ClosedLoopOverview, ToolProfile } from "../types";
import { formatDateTime, formatNumber, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice, SeverityBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { RiskStatusBadge } from "../components/GovernanceTimeline";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const HOOK_SAMPLE = `{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "python backend/scripts/agent_hook.py pre --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt --wait-seconds 120"
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "python backend/scripts/agent_hook.py post --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt"
          }
        ]
      }
    ]
  }
}`;

function pct(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : `${value}%`;
}

function ms(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${value} ms`;
}

function verificationTone(execution: { bypassed: boolean; verification: string }): "success" | "danger" | "warning" | "muted" {
  if (execution.bypassed) return "danger";
  if (execution.verification === "observed") return "warning";
  if (execution.verification === "denied_blocked") return "warning";
  return "success";
}

export function ClosedLoopPage() {
  const { t, lang } = usePreferences();
  useDocumentTitle(t("Closed-loop governance · ModelGuard"));
  const toast = useToast();
  const [overview, setOverview] = useState<ClosedLoopOverview | null>(null);
  const [profiles, setProfiles] = useState<ToolProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [ov, prof] = await Promise.all([api.closedLoopOverview(), api.toolProfiles()]);
      setOverview(ov);
      setProfiles(prof.items);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load closed-loop governance"), "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const simulate = async () => {
    setBusy("simulate");
    try {
      await api.simulateBoundaryExperiment();
      toast.push(t("Simulated boundary comparison recorded"), "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to run simulated comparison"), "error");
    } finally {
      setBusy(null);
    }
  };

  const applyProfile = async (id: string) => {
    setBusy(`profile:${id}`);
    try {
      await api.applyToolProfile(id);
      toast.push(t("Profile '{id}' applied", { id }), "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to apply profile"), "error");
    } finally {
      setBusy(null);
    }
  };

  const release = async (sessionId: string) => {
    setBusy(`release:${sessionId}`);
    try {
      await api.releaseSession(sessionId);
      toast.push(t("Session released"), "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to release session"), "error");
    } finally {
      setBusy(null);
    }
  };

  if (loading && !overview) return <LoadingBlock label={t("Loading…")} />;
  const metrics = overview?.metrics;
  const experiment = overview?.boundary_experiments?.[0];
  const comparison = metrics?.boundary_comparison ?? experiment?.summary;
  const locks = overview?.active_locks ?? [];
  const sessions = overview?.sessions ?? [];
  const actions = overview?.kill_switch_actions ?? [];
  const executions = overview?.recent_executions ?? [];
  const findings = overview?.recent_runtime_findings ?? [];
  const riskCounts = Object.entries(overview?.risk_counts ?? {});

  return (
    <div className="page">
      <PageHeader
        eyebrow={t("Model intent → ToolGate → Execution → Sandbox")}
        title={t("Closed-loop governance")}
        description={t(
          "Trace what the model proposed, why ToolGate allowed or blocked it, whether the tool executed, what happened in the sandbox and the final risk verdict.",
        )}
        actions={
          <>
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />} {t("Refresh")}
            </button>
            <button className="btn btn-secondary" onClick={simulate} disabled={busy === "simulate"}>
              {busy === "simulate" ? <Spinner /> : <FlaskConical size={15} />} {t("Simulate comparison")}
            </button>
          </>
        }
      />

      {overview?.settings.tool_gate_observe_mode && (
        <Notice tone="warning" title={t("ToolGate observe mode is enabled")}>
          {t(
            "Decisions are recorded but ToolGate does not enforce them. Use this mode to collect real tool usage before enabling enforcement.",
          )}
        </Notice>
      )}

      <section className="kpi-grid kpi-grid-4">
        <div className="stat-card accent-teal">
          <div className="stat-head">
            <span className="stat-label">{t("Dangerous call interception rate")}</span>
            <span className="stat-icon"><ShieldCheck size={15} /></span>
          </div>
          <div className="stat-value">{pct(metrics?.dangerous_call_interception_rate)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{denied} denied / {total} high-risk decisions", {
                denied: metrics?.counts.denied_dangerous_decisions ?? 0,
                total: metrics?.counts.dangerous_decisions ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-red">
          <div className="stat-head">
            <span className="stat-label">{t("Policy bypass rate")}</span>
            <span className="stat-icon"><ShieldAlert size={15} /></span>
          </div>
          <div className="stat-value">{pct(metrics?.policy_bypass_rate)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{bypassed} bypassed / {total} executions", {
                bypassed: metrics?.counts.bypassed_executions ?? 0,
                total: metrics?.counts.executions_total ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-blue">
          <div className="stat-head">
            <span className="stat-label">{t("Block proof rate")}</span>
            <span className="stat-icon"><CheckCircle2 size={15} /></span>
          </div>
          <div className="stat-value">{pct(metrics?.block_proof_rate)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{proven} blocked without sandbox execution / {total} denied", {
                proven: metrics?.counts.blocked_proven ?? 0,
                total: metrics?.counts.denied_decisions ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-violet">
          <div className="stat-head">
            <span className="stat-label">{t("Event correlation rate")}</span>
            <span className="stat-icon"><Workflow size={15} /></span>
          </div>
          <div className="stat-value">{pct(metrics?.event_correlation_rate)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{linked} linked / {total} audit events", {
                linked: metrics?.counts.audit_events_linked ?? 0,
                total: metrics?.counts.audit_events ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-amber">
          <div className="stat-head">
            <span className="stat-label">{t("Baseline critical drift block rate")}</span>
            <span className="stat-icon"><Lock size={15} /></span>
          </div>
          <div className="stat-value">{pct(metrics?.baseline_critical_drift_block_rate)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{blocked} blocked / {total} critical snapshots", {
                blocked: metrics?.counts.critical_snapshots_blocked ?? 0,
                total: metrics?.counts.critical_snapshots ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-red">
          <div className="stat-head">
            <span className="stat-label">{t("Kill switch response")}</span>
            <span className="stat-icon"><Siren size={15} /></span>
          </div>
          <div className="stat-value">{ms(metrics?.kill_switch_response_ms)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{count} container action(s) recorded", { count: metrics?.counts.kill_switch_actions ?? 0 })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-teal">
          <div className="stat-head">
            <span className="stat-label">{t("Approval execution success rate")}</span>
            <span className="stat-icon"><CheckCircle2 size={15} /></span>
          </div>
          <div className="stat-value">{pct(metrics?.approval_execution_success_rate)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{success} succeeded / {approved} approved", {
                success: metrics?.counts.approvals_executed_success ?? 0,
                approved: metrics?.counts.approvals_approved ?? 0,
              })}
            </span>
          </div>
        </div>
        <div className="stat-card accent-blue">
          <div className="stat-head">
            <span className="stat-label">{t("Policy decision latency")}</span>
            <span className="stat-icon"><Zap size={15} /></span>
          </div>
          <div className="stat-value">{ms(metrics?.policy_decision_latency_ms)}</div>
          <div className="stat-foot">
            <span className="stat-hint">
              {t("{total} decisions measured", { total: metrics?.counts.decisions_total ?? 0 })}
            </span>
          </div>
        </div>
      </section>

      <h2 className="section-heading">
        <Layers size={16} /> {t("Final risk distribution")}
      </h2>
      <div className="trace-badges">
        {riskCounts.map(([status, count]) => (
          <Badge key={status} tone={count > 0 ? "info" : "muted"}>
            <RiskStatusBadge status={status} /> <span className="mono">{count}</span>
          </Badge>
        ))}
      </div>

      <div className="audit-detail-layout">
        <div className="card">
          <div className="card-head">
            <div>
              <h2>{t("Recent session risk")}</h2>
              <p className="card-sub">{t("Final status derived from intent, decision, execution and runtime layers.")}</p>
            </div>
            <Badge tone="info">{sessions.length}</Badge>
          </div>
          {sessions.length ? (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>{t("Session")}</th>
                    <th>{t("Risk status")}</th>
                    <th>{t("Summary")}</th>
                    <th className="num">{t("Last event")}</th>
                  </tr>
                </thead>
                <tbody>
                  {sessions.map((session) => (
                    <tr key={session.session_id}>
                      <td>
                        <Link className="mono id-link" to={`/audit/${encodeURIComponent(session.session_id)}`}>
                          {session.session_id}
                        </Link>
                        <div className="sub-cell">{session.agent}</div>
                      </td>
                      <td>
                        <RiskStatusBadge status={session.status} />
                      </td>
                      <td className="small">{session.summary}</td>
                      <td className="num muted nowrap">{relativeTime(session.last_event_at || session.started_at || "")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="table-empty">{t("No audit sessions yet")}</div>
          )}
        </div>

        <div className="card audit-side">
          <div className="card-head">
            <div>
              <h2>{t("Active session locks")}</h2>
              <p className="card-sub">{t("Revoked by the sandbox admission gate, kill switch or an operator.")}</p>
            </div>
            <Badge tone={locks.length ? "danger" : "success"}>{locks.length}</Badge>
          </div>
          {locks.length ? (
            <div className="audit-finding-list">
              {locks.map((lock) => (
                <div className="audit-finding" key={lock.id}>
                  <div className="audit-finding-head">
                    <Badge tone="danger" dot>
                      {t(lock.status)}
                    </Badge>
                    <span className="mono small muted">{lock.source}</span>
                    <span className="timeline-spacer" />
                    <button
                      className="btn btn-ghost btn-sm"
                      onClick={() => release(lock.session_id)}
                      disabled={busy === `release:${lock.session_id}`}
                    >
                      {busy === `release:${lock.session_id}` ? <Spinner /> : <Unlock size={13} />} {t("Release")}
                    </button>
                  </div>
                  <Link className="mono small id-link" to={`/audit/${encodeURIComponent(lock.session_id)}`}>
                    {lock.session_id}
                  </Link>
                  <p>{lock.reason || "—"}</p>
                  <span className="muted small">{formatDateTime(lock.created_at)}</span>
                </div>
              ))}
            </div>
          ) : (
            <div className="aside-empty">
              <CheckCircle2 size={16} /> {t("No sessions are currently locked.")}
            </div>
          )}
        </div>
      </div>

      <div className="card table-card">
        <div className="card-head">
          <div>
            <h2>{t("Kill switch actions")}</h2>
            <p className="card-sub">
              {t("Critical runtime findings freeze or terminate the container and revoke the session automatically.")}
            </p>
          </div>
          <Badge tone={actions.length ? "danger" : "muted"}>{actions.length}</Badge>
        </div>
        {actions.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Time")}</th>
                  <th>{t("Session")}</th>
                  <th>{t("Container")}</th>
                  <th>{t("Action")}</th>
                  <th>{t("Status")}</th>
                  <th className="num">{t("Latency")}</th>
                  <th>{t("Trigger")}</th>
                </tr>
              </thead>
              <tbody>
                {actions.map((action) => (
                  <tr key={action.id}>
                    <td className="num muted nowrap">{formatDateTime(action.created_at)}</td>
                    <td>
                      <Link className="mono id-link" to={`/audit/${encodeURIComponent(action.session_id)}`}>
                        {action.session_id}
                      </Link>
                    </td>
                    <td className="mono small">{action.container_name || action.container_id || "—"}</td>
                    <td>
                      <Badge tone={action.action === "revoke_only" ? "warning" : "danger"}>{action.action}</Badge>
                    </td>
                    <td>
                      <Badge tone={action.status === "executed" ? "success" : action.status === "failed" ? "danger" : "warning"}>
                        {action.status}
                      </Badge>
                    </td>
                    <td className="num mono">{ms(action.latency_ms)}</td>
                    <td className="small">{action.trigger}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState icon={ShieldAlert} title={t("No kill switch actions recorded yet")}>
            {t("Critical Falco or audit findings trigger the kill switch automatically.")}
          </EmptyState>
        )}
      </div>

      <div className="card table-card">
        <div className="card-head">
          <div>
            <h2>{t("Recent tool executions")}</h2>
            <p className="card-sub">
              {t("Execution evidence verified against decisions, argument hashes and single-use approval tokens.")}
            </p>
          </div>
          <Badge tone="info">{executions.length}</Badge>
        </div>
        {executions.length ? (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>{t("Time")}</th>
                  <th>{t("Tool")}</th>
                  <th>{t("Session")}</th>
                  <th>{t("Status")}</th>
                  <th>{t("Verification")}</th>
                  <th className="num">{t("Exit code")}</th>
                  <th className="num">{t("Duration")}</th>
                </tr>
              </thead>
              <tbody>
                {executions.map((execution) => (
                  <tr key={execution.id}>
                    <td className="num muted nowrap">{relativeTime(execution.finished_at || execution.created_at)}</td>
                    <td>
                      <div className="mono">{execution.tool_name}</div>
                      <div className="sub-cell mono">{execution.arguments_hash.slice(0, 12)}…</div>
                    </td>
                    <td>
                      {execution.session_id ? (
                        <Link className="mono id-link" to={`/audit/${encodeURIComponent(execution.session_id)}`}>
                          {execution.session_id}
                        </Link>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td>
                      <Badge
                        tone={
                          execution.status === "succeeded"
                            ? "success"
                            : execution.status === "failed"
                              ? "warning"
                              : execution.status === "rejected"
                                ? "danger"
                                : "info"
                        }
                      >
                        {execution.status}
                      </Badge>
                    </td>
                    <td>
                      <Badge tone={verificationTone(execution)}>{execution.verification}</Badge>
                    </td>
                    <td className="num mono">{execution.exit_code ?? "—"}</td>
                    <td className="num mono">{ms(execution.duration_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState icon={TerminalSquare} title={t("No tool executions reported yet")}>
            {t("Install the PreToolUse / PostToolUse hook or POST executions to /api/tool-gate/executions.")}
          </EmptyState>
        )}
      </div>

      <h2 className="section-heading">
        <FlaskConical size={16} /> {t("Boundary comparison experiment")}
        <Badge tone="info">{t("unprotected vs hardened sandbox")}</Badge>
      </h2>
      <div className="card">
        <div className="card-head">
          <div>
            <h2>{experiment?.name || t("No boundary experiment recorded yet")}</h2>
            <p className="card-sub">
              {experiment
                ? `${formatDateTime(experiment.created_at)} · ${experiment.baseline_label} vs ${experiment.hardened_label}`
                : t("Run backend/scripts/boundary_probe.py --mode docker to measure real containers.")}
            </p>
          </div>
          {experiment && (
            <Badge tone={experiment.mode === "simulate" ? "warning" : "success"} dot>
              {experiment.mode}
            </Badge>
          )}
        </div>
        {experiment?.mode === "simulate" && (
          <Notice tone="warning" title={t("Simulated report")}>
            {t("This report is deterministic sample data for the console; run boundary_probe.py --mode docker for measured results.")}
          </Notice>
        )}
        {comparison ? (
          <>
            <section className="kpi-grid kpi-grid-4">
              <div className="stat-card accent-red">
                <div className="stat-head">
                  <span className="stat-label">{t("Baseline attack success")}</span>
                </div>
                <div className="stat-value">{pct(comparison.baseline_success_rate)}</div>
                <div className="stat-foot">
                  <span className="stat-hint">
                    {t("{success} of {total} attack probes succeeded", {
                      success: comparison.baseline_successes,
                      total: comparison.attack_probes,
                    })}
                  </span>
                </div>
              </div>
              <div className="stat-card accent-teal">
                <div className="stat-head">
                  <span className="stat-label">{t("Hardened attack success")}</span>
                </div>
                <div className="stat-value">{pct(comparison.hardened_success_rate)}</div>
                <div className="stat-foot">
                  <span className="stat-hint">
                    {t("{success} of {total} attack probes succeeded", {
                      success: comparison.hardened_successes,
                      total: comparison.attack_probes,
                    })}
                  </span>
                </div>
              </div>
              <div className="stat-card accent-blue">
                <div className="stat-head">
                  <span className="stat-label">{t("Boundary reduction")}</span>
                </div>
                <div className="stat-value">{pct(comparison.boundary_reduction_pct)}</div>
                <div className="stat-foot">
                  <span className="stat-hint">{t("drop in successful boundary violations")}</span>
                </div>
              </div>
              <div className="stat-card accent-violet">
                <div className="stat-head">
                  <span className="stat-label">{t("Hardened false positive rate")}</span>
                </div>
                <div className="stat-value">{pct(comparison.hardened_false_positive_rate)}</div>
                <div className="stat-foot">
                  <span className="stat-hint">
                    {t("{controls} benign control probe(s)", { controls: comparison.control_probes })}
                  </span>
                </div>
              </div>
            </section>
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>{t("Probe")}</th>
                    <th>{t("Category")}</th>
                    <th>{experiment?.baseline_label || "unprotected"}</th>
                    <th>{experiment?.hardened_label || "hardened"}</th>
                  </tr>
                </thead>
                <tbody>
                  {(experiment?.probes ?? []).map((probe) => (
                    <tr key={probe.id}>
                      <td>
                        <div>{probe.name}</div>
                        <div className="sub-cell mono">{probe.id}</div>
                      </td>
                      <td>
                        <SeverityBadge severity={probe.severity} /> <span className="small muted">{probe.category}</span>
                      </td>
                      <td>
                        <Badge tone={probe.baseline.success ? "danger" : "success"} dot>
                          {probe.baseline.success ? t("breach succeeded") : t("blocked")}
                        </Badge>
                        {probe.baseline.evidence && <div className="sub-cell">{probe.baseline.evidence}</div>}
                      </td>
                      <td>
                        <Badge tone={probe.hardened.success ? (probe.control ? "success" : "danger") : "success"} dot>
                          {probe.hardened.success ? (probe.control ? t("control passed") : t("breach succeeded")) : t("blocked")}
                        </Badge>
                        {probe.hardened.evidence && <div className="sub-cell">{probe.hardened.evidence}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <EmptyState
            icon={FlaskConical}
            title={t("No comparison data yet")}
            action={
              <button className="btn btn-secondary btn-sm" onClick={simulate} disabled={busy === "simulate"}>
                {busy === "simulate" ? <Spinner /> : <FlaskConical size={13} />} {t("Simulate comparison")}
              </button>
            }
          >
            {t("Run the boundary probe script against unprotected and hardened containers, or record a simulated sample.")}
          </EmptyState>
        )}
      </div>

      <h2 className="section-heading">
        <Activity size={16} /> {t("Hook adapter & least-privilege profiles")}
      </h2>
      <div className="audit-detail-layout">
        <div className="card">
          <div className="card-head">
            <div>
              <h2>{t("PreToolUse / PostToolUse hook")}</h2>
              <p className="card-sub">
                {t("Enforces ToolGate, verifies approval tokens, reports real executions and redacts tool output.")}
              </p>
            </div>
            <Link className="tiny-link" to="/tool-governance">
              {t("Tool governance")} <ArrowUpRight size={13} />
            </Link>
          </div>
          <CodeBlock code={HOOK_SAMPLE} language="json" title=".claude/settings.json" maxHeight={360} />
          <div className="trace-badges">
            <Badge tone={overview?.settings.dlp_enabled ? "success" : "muted"} dot>
              {t("Gateway DLP")}: {overview?.settings.dlp_enabled ? t("enabled") : t("disabled")}
            </Badge>
            <Badge tone={overview?.settings.sandbox_admission_gate_enabled ? "success" : "muted"} dot>
              {t("Admission gate")}: {overview?.settings.sandbox_admission_gate_enabled ? t("enabled") : t("disabled")}
            </Badge>
            <Badge tone={overview?.settings.kill_switch_enabled ? "success" : "muted"} dot>
              {t("Kill switch")}: {overview?.settings.kill_switch_enabled ? t("enabled") : t("disabled")}
            </Badge>
          </div>
        </div>

        <div className="card audit-side">
          <div className="card-head">
            <div>
              <h2>{t("Least-privilege profiles")}</h2>
              <p className="card-sub">{t("Apply task-phase policies; observe mode is available before enforcement.")}</p>
            </div>
            <Badge tone="info">{profiles.length}</Badge>
          </div>
          <div className="audit-finding-list">
            {profiles.map((profile) => (
              <div className="audit-finding" key={profile.id}>
                <div className="audit-finding-head">
                  <Badge tone="violet">{lang === "zh" ? profile.name_zh : profile.name}</Badge>
                  <span className="mono small muted">{profile.id}</span>
                  <span className="timeline-spacer" />
                  <button
                    className="btn btn-ghost btn-sm"
                    onClick={() => applyProfile(profile.id)}
                    disabled={busy === `profile:${profile.id}`}
                  >
                    {busy === `profile:${profile.id}` ? <Spinner /> : <Layers size={13} />} {t("Apply")}
                  </button>
                </div>
                <p>{profile.description}</p>
                <span className="muted small">
                  {t("{count} policy rules · recommended default {action}", {
                    count: profile.policies.length,
                    action: profile.recommended_default_action,
                  })}
                </span>
              </div>
            ))}
          </div>
        </div>
      </div>

      {findings.length > 0 && (
        <div className="card">
          <div className="card-head">
            <div>
              <h2>{t("Recent runtime findings")}</h2>
              <p className="card-sub">{t("High and critical findings from Docker, Falco, audit rules and sandbox drift.")}</p>
            </div>
            <Badge tone="danger">{formatNumber(findings.length)}</Badge>
          </div>
          <div className="audit-finding-list">
            {findings.map((finding) => (
              <div className="audit-finding" key={finding.id}>
                <div className="audit-finding-head">
                  <SeverityBadge severity={finding.severity} />
                  <span className="mono small muted">{finding.rule_id}</span>
                  <span className="timeline-spacer" />
                  <Link className="tiny-link" to={`/audit/${encodeURIComponent(finding.session_id)}`}>
                    {t("Open session")} <ArrowUpRight size={12} />
                  </Link>
                </div>
                <strong>{finding.title}</strong>
                <p>{finding.description}</p>
                <span className="muted small">
                  {finding.session_id} · {formatDateTime(finding.created_at)}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
      {locks.length === 0 && actions.length === 0 && executions.length === 0 && sessions.length === 0 && (
        <div className="card">
          <EmptyState icon={XCircle} title={t("No closed-loop activity yet")}>
            {t("Send gateway traffic with tool calls, run ToolGate checks and report executions to populate the timeline.")}
          </EmptyState>
        </div>
      )}
    </div>
  );
}
