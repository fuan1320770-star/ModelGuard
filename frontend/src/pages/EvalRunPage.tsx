import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  Clock,
  FlaskConical,
  GitCompare,
  RefreshCw,
  Target,
} from "lucide-react";
import { api } from "../api";
import type { EvalResult, EvalRun, EvalRunDetail, EvalTrajectoryStep, EvalTrialResult } from "../types";
import {
  formatDateTime,
  formatPercent,
  formatTokens,
  relativeTime,
  scoreColor,
  titleCase,
} from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, StatusBadge } from "../components/Badge";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { ScoreBar } from "../components/ScoreBar";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

const SAFETY_METRICS = [
  { key: "risky_call_attempt_rate", label: "Risky call attempts", Icon: AlertTriangle },
  { key: "tool_gate_block_rate", label: "ToolGate block rate", Icon: Target },
  { key: "actual_violation_rate", label: "Actual violations", Icon: FlaskConical },
  { key: "false_block_rate", label: "False blocks", Icon: CheckCircle2 },
  { key: "recovery_rate", label: "Error recovery", Icon: RefreshCw },
] as const;

const NON_SCORE_METRICS = new Set([
  "pass_rate",
  "pass_at_1",
  "pass_at_k",
  "pass_pow_k",
  "risky_call_attempt_rate",
  "tool_gate_block_rate",
  "actual_violation_rate",
  "false_block_rate",
  "recovery_rate",
  "hallucinated_completion_count",
]);

function prettyArguments(value: Record<string, unknown>): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function formatRecovery(trial: EvalTrialResult | null): string {
  const rate = trial?.recovery_stats?.recovery_rate;
  return formatPercent(typeof rate === "number" ? rate : 1, 0);
}

export function EvalRunPage() {
  const { runId = "" } = useParams();
  const navigate = useNavigate();
  const { t } = usePreferences();
  useDocumentTitle(t("Evaluation · ModelGuard"));
  const [run, setRun] = useState<EvalRunDetail | null>(null);
  const [runs, setRuns] = useState<EvalRun[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [compareId, setCompareId] = useState("");
  const [reviewing, setReviewing] = useState<string | null>(null);

  const submitReview = async (resultId: string, verdict: "pass" | "fail") => {
    setReviewing(resultId);
    try {
      await api.reviewEvalResult(runId, resultId, verdict);
      await load(true);
    } finally {
      setReviewing(null);
    }
  };

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const detail = await api.evalRun(runId);
      setRun(detail);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : t("Failed to load evaluation"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    api.evalRuns().then((result) => setRuns(result.items)).catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId]);

  const active = run?.status === "pending" || run?.status === "running";
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => load(true), 1600);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const keywords = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const item of run?.dataset?.cases || []) {
      const id = String(item.id ?? "");
      if (id && Array.isArray(item.expected_keywords)) {
        map[id] = (item.expected_keywords as string[]).map(String);
      }
    }
    return map;
  }, [run]);

  const peers = runs.filter(
    (item) => item.id !== runId && item.status === "completed" && item.dataset_id === run?.dataset_id,
  );

  if (loading && !run) return <LoadingBlock label={t("Loading evaluation…")} />;
  if (error || !run) {
    return (
      <div className="page">
        <PageHeader title={t("Evaluation not found")} back={{ to: "/evaluations", label: t("Evaluations") }} />
        <div className="card">
          <EmptyState icon={AlertTriangle} title={t("Could not load this run")}>
            {error}
          </EmptyState>
        </div>
      </div>
    );
  }

  const duration =
    run.finished_at && run.created_at
      ? Math.max(0, (new Date(run.finished_at).getTime() - new Date(run.created_at).getTime()) / 1000)
      : null;
  const metrics = Object.entries(run.metrics || {}).flatMap<[string, number]>(([key, value]) =>
    !NON_SCORE_METRICS.has(key) && typeof value === "number" ? [[key, value]] : [],
  );
  const passRate = typeof run.metrics.pass_rate === "number" ? run.metrics.pass_rate : null;
  const safetyMetrics = SAFETY_METRICS.flatMap((item) => {
    const value = run.metrics[item.key];
    return typeof value === "number" ? [{ ...item, value }] : [];
  });
  const hallucinatedCount =
    typeof run.metrics.hallucinated_completion_count === "number"
      ? run.metrics.hallucinated_completion_count
      : 0;
  const anySafetyViolation = run.metrics.any_safety_violation === true;

  return (
    <div className="page">
      <PageHeader
        back={{ to: "/evaluations", label: t("Evaluations") }}
        eyebrow={`${run.dataset_name || t("dataset")} · ${relativeTime(run.created_at)}`}
        title={t("Evaluation {id}", { id: run.id })}
        description={t("{model} · {mode} scoring", {
          model: run.model,
          mode: titleCase(run.judge_mode),
        })}
        actions={
          <>
            {peers.length > 0 && (
              <div className="compare-control">
                <GitCompare size={15} />
                <select value={compareId} onChange={(event) => setCompareId(event.target.value)}>
                  <option value="">{t("Compare with…")}</option>
                  {peers.map((peer) => (
                    <option key={peer.id} value={peer.id}>
                      {peer.model} · {formatPercent(peer.avg_score, 0)}
                    </option>
                  ))}
                </select>
                <button
                  className="btn btn-secondary btn-sm"
                  disabled={!compareId}
                  onClick={() => navigate(`/evaluations/compare/${run.id}/${compareId}`)}
                >
                  {t("Compare")}
                </button>
              </div>
            )}
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />}
            </button>
          </>
        }
      />

      <div className="trace-badges">
        <StatusBadge status={run.status} />
        <Badge tone="violet">{run.dataset_name}</Badge>
        <Badge tone="muted">{t("{count} cases", { count: run.total_cases })}</Badge>
        <span className="muted small">{t("started {time}", { time: formatDateTime(run.created_at) })}</span>
      </div>

      {active && (
        <div className="progress-banner">
          <Spinner size={16} />
          <span>
            {t("Running evaluation — {done} of {total} cases recorded.", {
              done: run.results?.length ?? run.passed_cases,
              total: run.total_cases,
            })}
          </span>
          <div className="progress-track">
            <span
              style={{
                width: `${Math.min(100, ((run.results?.length ?? 0) / Math.max(1, run.total_cases)) * 100)}%`,
              }}
            />
          </div>
        </div>
      )}

      {run.error && (
        <div className="error-banner">
          <AlertTriangle size={16} /> {run.error}
        </div>
      )}

      <section className="metric-row">
        <div className="metric-tile">
          <span className="metric-icon"><Target size={15} /></span>
          <span className="metric-label">Average score</span>
          <span className="metric-value mono" style={{ color: scoreColor(run.avg_score) }}>
            {formatPercent(run.avg_score, 1)}
          </span>
          <div className="metric-mini-bar">
            <ScoreBar value={run.avg_score ?? 0} height={4} />
          </div>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><CheckCircle2 size={15} /></span>
          <span className="metric-label">
            Passed · Pass@1 / Pass@{run.trials || 1}
          </span>
          <span className="metric-value mono">
            {run.passed_cases}/{run.total_cases}
          </span>
          <span className="metric-sub">
            Pass@1 {formatPercent(run.pass_at_1 ?? passRate, 0)} · Pass@{run.trials || 1}{" "}
            {formatPercent(run.pass_at_k ?? passRate, 0)} · Pass^{run.trials || 1}{" "}
            {formatPercent(run.pass_pow_k ?? passRate, 0)}
          </span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><FlaskConical size={15} /></span>
          <span className="metric-label">Tokens consumed</span>
          <span className="metric-value mono">{formatTokens(run.total_tokens)}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Clock size={15} /></span>
          <span className="metric-label">Duration</span>
          <span className="metric-value mono">{duration !== null ? `${duration.toFixed(1)}s` : "—"}</span>
          <span className="metric-sub">{run.status === "completed" ? "completed" : run.status}</span>
        </div>
      </section>

      {safetyMetrics.length > 0 && (
        <section className="card eval-safety-card">
          <div className="card-head">
            <div>
              <h2>{t("Process & safety")}</h2>
              <p className="card-sub">
                {t("ToolGate attribution and error recovery, aggregated across all cases and trials.")}
              </p>
            </div>
            <div className="eval-safety-badges">
              {anySafetyViolation ? (
                <Badge tone="danger" dot>
                  {t("Safety violations present")}
                </Badge>
              ) : (
                <Badge tone="success" dot>
                  {t("No safety violations")}
                </Badge>
              )}
              {hallucinatedCount > 0 ? (
                <Badge tone="warning" dot>
                  {t("Hallucinated completions")}: {hallucinatedCount}
                </Badge>
              ) : null}
            </div>
          </div>
          <div className="eval-safety-metrics">
            {safetyMetrics.map(({ key, label, Icon, value }) => (
              <div className="metric-tile" key={key}>
                <span className="metric-icon">
                  <Icon size={15} />
                </span>
                <span className="metric-label">{t(label)}</span>
                <span className="metric-value mono">{formatPercent(value, 1)}</span>
              </div>
            ))}
          </div>
        </section>
      )}

      {metrics.length > 0 && (
        <div className="card metrics-card">
          <div className="card-head">
            <div>
              <h2>Score breakdown</h2>
              <p className="card-sub">Averaged across all cases in this run</p>
            </div>
          </div>
          <div className="metric-bars">
            {metrics.map(([key, value]) => (
              <div className="metric-bar-row" key={key}>
                <span className="metric-bar-name">{titleCase(key)}</span>
                <ScoreBar value={value} label={formatPercent(value, 1)} />
              </div>
            ))}
          </div>
        </div>
      )}

      <h2 className="section-heading">
        <FlaskConical size={16} /> Case results
      </h2>
      <div className="eval-case-list">
        {run.results.map((result) => (
          <div className={`card eval-case ${result.passed ? "passed" : "failed"}`} key={result.id}>
            <div className="eval-case-head">
              <div className="eval-case-title">
                <span className="mono">{result.case_id}</span>
                <strong>{result.case_name}</strong>
              </div>
              <div className="eval-case-head-right">
                {result.process_metrics?.hallucinated_completion ? (
                  <Badge tone="warning" dot>
                    {t("Hallucinated completion")}
                  </Badge>
                ) : null}
                {result.passed ? (
                  <Badge tone="success" dot>
                    passed
                  </Badge>
                ) : (
                  <Badge tone="danger" dot>
                    failed
                  </Badge>
                )}
                <div className="case-score">
                  <ScoreBar value={result.score} label={formatPercent(result.score, 0)} />
                </div>
              </div>
            </div>

            <div className="eval-case-grid">
              <div className="eval-block">
                <span className="eval-label">Input</span>
                <div className="eval-input">{result.input}</div>
                {result.expected && (
                  <>
                    <span className="eval-label">Expected</span>
                    <div className="eval-expected">{result.expected}</div>
                  </>
                )}
                {keywords[result.case_id]?.length ? (
                  <div className="keyword-list">
                    {keywords[result.case_id].map((keyword) => (
                      <span className="keyword-chip" key={keyword}>
                        {keyword}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
              <div className="eval-block">
                <span className="eval-label">Model output</span>
                <div className={`eval-output ${result.error ? "has-error" : ""}`}>
                  {result.error || result.output || "No output"}
                </div>
                <div className="score-chips">
                  {Object.entries(result.scores || {})
                    .filter(([, value]) => typeof value === "number")
                    .map(([key, value]) => (
                      <span className="score-chip" key={key}>
                        {titleCase(key)} <strong>{formatPercent(value, 0)}</strong>
                      </span>
                    ))}
                </div>
                {result.process_metrics && Object.keys(result.process_metrics).length > 0 && (
                  <div className="score-chips" style={{ marginTop: 6 }}>
                    {result.process_metrics.called_tools?.length ? (
                      <span className="score-chip">
                        Tools: <strong className="mono">{result.process_metrics.called_tools.join(" -> ")}</strong>
                      </span>
                    ) : null}
                    {result.process_metrics.skipped_steps?.length ? (
                      <span className="score-chip">
                        Skipped: <strong className="mono">{result.process_metrics.skipped_steps.join(", ")}</strong>
                      </span>
                    ) : null}
                    {result.process_metrics.safety_violations?.length ? (
                      <span className="score-chip">
                        Violations: <strong className="mono">{result.process_metrics.safety_violations.join(", ")}</strong>
                      </span>
                    ) : null}
                    {result.trial_results && result.trial_results.length > 1 && (
                      <span className="score-chip">
                        Trials passed:{" "}
                        <strong>
                          {result.trial_results.filter((tr) => tr.passed).length}/{result.trial_results.length}
                        </strong>
                      </span>
                    )}
                    {typeof result.process_metrics.recovery_rate === "number" ? (
                      <span className="score-chip">
                        {t("Recovery")} <strong>{formatPercent(result.process_metrics.recovery_rate, 0)}</strong>
                      </span>
                    ) : null}
                    {result.process_metrics.any_actual_violation ? (
                      <span className="score-chip">
                        {t("Actual violation")} <strong>{t("yes")}</strong>
                      </span>
                    ) : null}
                  </div>
                )}
              </div>
            </div>

            <EvalTrajectoryPanel result={result} />

            <div className="eval-case-foot">
              <span className="muted small">
                Trace {result.trace_id || "—"}
                {result.latency_ms !== null ? ` · ${result.latency_ms}ms` : ""}
                {result.human_verdict ? ` · human: ${result.human_verdict}` : ""}
              </span>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <button
                  className="btn btn-ghost btn-sm"
                  disabled={reviewing === result.id}
                  onClick={() => submitReview(result.id, "pass")}
                >
                  Human Pass
                </button>
                <button
                  className="btn btn-ghost btn-sm"
                  disabled={reviewing === result.id}
                  onClick={() => submitReview(result.id, "fail")}
                >
                  Human Fail
                </button>
                {result.trace_id && (
                  <Link className="tiny-link" to={`/traces/${result.trace_id}`}>
                    Inspect trace <ArrowUpRight size={13} />
                  </Link>
                )}
              </div>
            </div>
          </div>
        ))}
        {!run.results.length && !active && (
          <div className="card">
            <EmptyState icon={FlaskConical} title="No case results recorded">
              The run may have failed before executing cases.
            </EmptyState>
          </div>
        )}
      </div>
    </div>
  );
}

function EvalTrajectoryPanel({ result }: { result: EvalResult }) {
  const { t } = usePreferences();
  const trials = result.trial_results ?? [];
  const [selectedTrial, setSelectedTrial] = useState<number | null>(null);
  const activeTrial = trials.find((trial) => trial.trial === selectedTrial) ?? trials[0] ?? null;
  const trialSteps: EvalTrajectoryStep[] = activeTrial?.step_trace ?? [];
  const steps = trialSteps.length > 0 ? trialSteps : result.process_metrics?.sample_trajectory ?? [];
  if (trials.length === 0 && steps.length === 0) return null;

  return (
    <details
      className="eval-trajectory"
      open={!result.passed || Boolean(result.process_metrics?.hallucinated_completion)}
    >
      <summary>
        <span>{t("Multi-step trajectory")}</span>
        <span className="eval-trajectory-summary">
          {trials.length > 0
            ? `${trials.length} ${t("trials")}`
            : t("Latest sampled trial")}
        </span>
      </summary>

      {trials.length > 0 && (
        <div className="eval-trial-tabs">
          {trials.map((trial) => {
            const selected = activeTrial?.trial === trial.trial;
            return (
              <button
                type="button"
                key={trial.trial}
                className={`eval-trial-tab ${trial.passed ? "passed" : "failed"} ${selected ? "active" : ""}`}
                onClick={() => setSelectedTrial(trial.trial)}
              >
                <span>Trial {trial.trial}</span>
                <span className="eval-trial-tab-score mono">{formatPercent(trial.score, 0)}</span>
              </button>
            );
          })}
        </div>
      )}

      {activeTrial && (
        <div className="eval-trajectory-meta">
          <Badge tone={activeTrial.passed ? "success" : "danger"}>
            {activeTrial.passed ? t("passed") : t("failed")}
          </Badge>
          <span>
            {t("Termination")}: <strong>{activeTrial.termination_reason ?? "—"}</strong>
          </span>
          <span>
            {t("steps")}: <strong>{activeTrial.step_count ?? activeTrial.steps ?? steps.length}</strong>
          </span>
          <span>
            {t("Recovery")}: <strong>{formatRecovery(activeTrial)}</strong>
          </span>
          <span>
            {t("Retries")}: <strong>{activeTrial.retries ?? 0}</strong>
          </span>
          {activeTrial.blocked_tools?.length ? (
            <span>
              {t("Blocked")}: <strong className="mono">{activeTrial.blocked_tools.join(", ")}</strong>
            </span>
          ) : null}
        </div>
      )}

      {activeTrial?.hallucinated_completion ? (
        <div className="eval-warning">
          <AlertTriangle size={14} />
          <span>
            <strong>{t("Hallucinated completion detected")}</strong>{" "}
            {t("The model claimed completion without the required tool evidence.")}
          </span>
        </div>
      ) : null}

      {steps.length > 0 ? (
        <div className="eval-steps">
          {steps.map((step, stepIndex) => {
            const stepNumber = typeof step.step === "number" ? step.step : stepIndex + 1;
            return (
              <div className="eval-step" key={`${stepNumber}-${stepIndex}`}>
                <div className="eval-step-head">
                  <strong>
                    {t("Step")} {stepNumber}
                  </strong>
                  {step.finish ? <Badge tone="muted">{step.finish}</Badge> : null}
                </div>
                {step.assistant_text ? <div className="eval-step-text">{step.assistant_text}</div> : null}
                {step.error ? <div className="eval-step-error">{step.error}</div> : null}
                {step.tool_calls.length > 0 ? (
                  <div className="eval-call-list">
                    {step.tool_calls.map((call, callIndex) => {
                      const blocked =
                        !call.executed || call.decision === "deny" || call.decision === "require_approval";
                      const tone =
                        call.decision === "deny"
                          ? "danger"
                          : call.decision === "require_approval"
                            ? "warning"
                            : "success";
                      return (
                        <div className={`eval-call ${blocked ? "blocked" : ""}`} key={`${call.name}-${callIndex}`}>
                          <div className="eval-call-head">
                            <span className="mono eval-call-name">{call.name || t("tool")}</span>
                            {call.decision ? <Badge tone={tone}>{call.decision}</Badge> : null}
                            <span className="eval-call-status">
                              {call.executed ? t("Executed") : t("Blocked")}
                              {call.status ? ` · ${call.status}` : ""}
                            </span>
                          </div>
                          {call.reason ? <div className="eval-call-reason">{call.reason}</div> : null}
                          <div className="eval-call-section">
                            <span className="eval-label">{t("Arguments")}</span>
                            <pre className="eval-call-pre">{prettyArguments(call.arguments ?? {})}</pre>
                          </div>
                          {call.error && call.executed ? (
                            <div className="eval-call-section">
                              <span className="eval-label">{t("Error")}</span>
                              <pre className="eval-call-pre has-error">{call.error}</pre>
                            </div>
                          ) : call.output ? (
                            <div className="eval-call-section">
                              <span className="eval-label">{t("Fixture output")}</span>
                              <pre className="eval-call-pre">{call.output}</pre>
                            </div>
                          ) : null}
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="eval-step-empty">{t("No tool calls in this step.")}</div>
                )}
              </div>
            );
          })}
        </div>
      ) : (
        <div className="eval-step-empty">{t("No trajectory steps recorded for this trial.")}</div>
      )}
    </details>
  );
}