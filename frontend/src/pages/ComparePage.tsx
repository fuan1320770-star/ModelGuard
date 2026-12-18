import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { AlertTriangle, ArrowUpRight, CheckCircle2, GitCompare, Trophy } from "lucide-react";
import { api } from "../api";
import type { CompareResponse } from "../types";
import { formatPercent, scoreColor } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge } from "../components/Badge";
import { EmptyState, LoadingBlock } from "../components/EmptyState";
import { ScoreBar } from "../components/ScoreBar";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

export function ComparePage() {
  const { leftId = "", rightId = "" } = useParams();
  const { t } = usePreferences();
  useDocumentTitle(t("Compare · ModelGuard"));
  const [data, setData] = useState<CompareResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    setLoading(true);
    api
      .compareRuns(leftId, rightId)
      .then((result) => {
        setData(result);
        setError(null);
      })
      .catch((err) => setError(err instanceof Error ? err.message : t("Comparison failed")))
      .finally(() => setLoading(false));
  }, [leftId, rightId, t]);

  if (loading) return <LoadingBlock label={t("Building comparison…")} />;
  if (error || !data) {
    return (
      <div className="page">
        <PageHeader title={t("Comparison unavailable")} back={{ to: "/evaluations", label: t("Evaluations") }} />
        <div className="card">
          <EmptyState icon={AlertTriangle} title={t("Could not compare these runs")}>
            {error}
          </EmptyState>
        </div>
      </div>
    );
  }

  const leftWins = data.left_wins;
  const rightWins = data.right_wins;

  return (
    <div className="page">
      <PageHeader
        back={{ to: `/evaluations/${leftId}`, label: t("Back to run") }}
        eyebrow={data.dataset?.name}
        title={t("Model comparison")}
        description={t("{count} cases scored with the same rubric", { count: data.cases.length })}
        actions={
          <Badge tone="violet">
            <GitCompare size={12} /> {t("head to head")}
          </Badge>
        }
      />

      <div className="compare-hero">
        <div className={`compare-side ${leftWins > rightWins ? "winner" : ""}`}>
          <div className="compare-side-top">
            <span className="compare-tag">A</span>
            <span className="muted small">{data.left.provider_name}</span>
            {leftWins > rightWins && (
              <Badge tone="success">
                <Trophy size={11} /> {t("wins")}
              </Badge>
            )}
          </div>
          <h2>{data.left.model}</h2>
          <div className="compare-score-row">
            <span className="compare-score" style={{ color: scoreColor(data.left.avg_score) }}>
              {formatPercent(data.left.avg_score, 1)}
            </span>
            <span className="muted small">
              {t("{passed}/{total} passed", {
                passed: data.left.passed_cases,
                total: data.left.total_cases,
              })}
            </span>
          </div>
          <ScoreBar value={data.left.avg_score ?? 0} label={t("{count} case wins", { count: leftWins })} />
          <Link className="tiny-link" to={`/evaluations/${data.left.id}`}>
            {t("Open run")} <ArrowUpRight size={12} />
          </Link>
        </div>

        <div className="compare-vs">VS</div>

        <div className={`compare-side ${rightWins > leftWins ? "winner" : ""}`}>
          <div className="compare-side-top">
            <span className="compare-tag">B</span>
            <span className="muted small">{data.right.provider_name}</span>
            {rightWins > leftWins && (
              <Badge tone="success">
                <Trophy size={11} /> {t("wins")}
              </Badge>
            )}
          </div>
          <h2>{data.right.model}</h2>
          <div className="compare-score-row">
            <span className="compare-score" style={{ color: scoreColor(data.right.avg_score) }}>
              {formatPercent(data.right.avg_score, 1)}
            </span>
            <span className="muted small">
              {t("{passed}/{total} passed", {
                passed: data.right.passed_cases,
                total: data.right.total_cases,
              })}
            </span>
          </div>
          <ScoreBar value={data.right.avg_score ?? 0} label={t("{count} case wins", { count: rightWins })} />
          <Link className="tiny-link" to={`/evaluations/${data.right.id}`}>
            {t("Open run")} <ArrowUpRight size={12} />
          </Link>
        </div>
      </div>

      <div className="compare-summary">
        <span>
          <strong>{leftWins}</strong> {t("cases won by A")}
        </span>
        <span>
          <strong>{rightWins}</strong> {t("cases won by B")}
        </span>
        <span>
          <strong>{data.ties}</strong> {t("ties")}
        </span>
      </div>

      <h2 className="section-heading">
        <CheckCircle2 size={16} /> {t("Per-case outcomes")}
      </h2>
      <div className="compare-list">
        {data.cases.map((item, index) => (
          <div className="card compare-case" key={item.case_id}>
            <div className="compare-case-head">
              <div>
                <span className="mono muted">#{String(index + 1).padStart(2, "0")}</span>
                <strong>{item.name}</strong>
              </div>
              <Badge tone={item.winner === "tie" ? "muted" : "success"}>
                {item.winner === "tie" ? t("tie") : item.winner === "left" ? t("A wins") : t("B wins")}
              </Badge>
            </div>
            <div className="compare-case-input">{item.input}</div>
            <div className="compare-case-grid">
              {(["left", "right"] as const).map((side) => {
                const result = item[side];
                const model = side === "left" ? data.left : data.right;
                return (
                  <div
                    key={side}
                    className={`compare-output ${item.winner === side ? "winner" : ""} ${
                      result.passed ? "passed" : "failed"
                    }`}
                  >
                    <div className="compare-output-head">
                      <span className="mono small">{side === "left" ? "A" : "B"} · {model.model}</span>
                      <span className="compare-output-score" style={{ color: scoreColor(result.score) }}>
                        {formatPercent(result.score, 0)}
                      </span>
                    </div>
                    <div className="compare-output-body">{result.output || t("No output")}</div>
                    <div className="compare-output-foot">
                      {result.passed ? (
                        <Badge tone="success" dot>{t("passed")}</Badge>
                      ) : (
                        <Badge tone="danger" dot>{t("failed")}</Badge>
                      )}
                      {result.trace_id && (
                        <Link className="tiny-link" to={`/traces/${result.trace_id}`}>
                          {t("trace")} <ArrowUpRight size={12} />
                        </Link>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
            {item.expected && (
              <div className="compare-expected">
                <span className="eval-label">{t("Expected")}</span> {item.expected}
              </div>
            )}
            {item.winner !== "tie" && (
              <div className="compare-reason">
                {t("{side} scored higher on this case", {
                  side: item.winner === "left" ? "A" : "B",
                })}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}