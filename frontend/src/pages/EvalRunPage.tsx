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
import type { EvalRun, EvalRunDetail } from "../types";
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
  const metrics = Object.entries(run.metrics || {}).filter(
    ([key]) => key !== "pass_rate" && typeof run.metrics[key] === "number",
  );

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
            Pass@1 {formatPercent(run.pass_at_1 ?? run.metrics.pass_rate, 0)} · Pass@{run.trials || 1}{" "}
            {formatPercent(run.pass_at_k ?? run.metrics.pass_rate, 0)} · Pass^{run.trials || 1}{" "}
            {formatPercent(run.pass_pow_k ?? run.metrics.pass_rate, 0)}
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
                  </div>
                )}
              </div>
            </div>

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