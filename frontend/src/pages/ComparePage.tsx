import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { AlertTriangle, ArrowUpRight, CheckCircle2, GitCompare, Trophy } from "lucide-react";
import { api } from "../api";
import type { CompareResponse } from "../types";
import { formatPercent, scoreColor, titleCase } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge } from "../components/Badge";
import { EmptyState, LoadingBlock } from "../components/EmptyState";
import { ScoreBar } from "../components/ScoreBar";
import { useDocumentTitle } from "../hooks";

export function ComparePage() {
  const { leftId = "", rightId = "" } = useParams();
  useDocumentTitle("Compare · ModelGuard");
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
      .catch((err) => setError(err instanceof Error ? err.message : "Comparison failed"))
      .finally(() => setLoading(false));
  }, [leftId, rightId]);

  if (loading) return <LoadingBlock label="Building comparison…" />;
  if (error || !data) {
    return (
      <div className="page">
        <PageHeader title="Comparison unavailable" back={{ to: "/evaluations", label: "Evaluations" }} />
        <div className="card">
          <EmptyState icon={AlertTriangle} title="Could not compare these runs">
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
        back={{ to: `/evaluations/${leftId}`, label: "Back to run" }}
        eyebrow={data.dataset?.name}
        title="Model comparison"
        description={`${data.cases.length} cases scored with the same rubric`}
        actions={
          <Badge tone="violet">
            <GitCompare size={12} /> head to head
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
                <Trophy size={11} /> wins
              </Badge>
            )}
          </div>
          <h2>{data.left.model}</h2>
          <div className="compare-score-row">
            <span className="compare-score" style={{ color: scoreColor(data.left.avg_score) }}>
              {formatPercent(data.left.avg_score, 1)}
            </span>
            <span className="muted small">
              {data.left.passed_cases}/{data.left.total_cases} passed
            </span>
          </div>
          <ScoreBar value={data.left.avg_score ?? 0} label={`${leftWins} case wins`} />
          <Link className="tiny-link" to={`/evaluations/${data.left.id}`}>
            Open run <ArrowUpRight size={12} />
          </Link>
        </div>

        <div className="compare-vs">VS</div>

        <div className={`compare-side ${rightWins > leftWins ? "winner" : ""}`}>
          <div className="compare-side-top">
            <span className="compare-tag">B</span>
            <span className="muted small">{data.right.provider_name}</span>
            {rightWins > leftWins && (
              <Badge tone="success">
                <Trophy size={11} /> wins
              </Badge>
            )}
          </div>
          <h2>{data.right.model}</h2>
          <div className="compare-score-row">
            <span className="compare-score" style={{ color: scoreColor(data.right.avg_score) }}>
              {formatPercent(data.right.avg_score, 1)}
            </span>
            <span className="muted small">
              {data.right.passed_cases}/{data.right.total_cases} passed
            </span>
          </div>
          <ScoreBar value={data.right.avg_score ?? 0} label={`${rightWins} case wins`} />
          <Link className="tiny-link" to={`/evaluations/${data.right.id}`}>
            Open run <ArrowUpRight size={12} />
          </Link>
        </div>
      </div>

      <div className="compare-summary">
        <span>
          <strong>{leftWins}</strong> cases won by A
        </span>
        <span>
          <strong>{rightWins}</strong> cases won by B
        </span>
        <span>
          <strong>{data.ties}</strong> ties
        </span>
      </div>

      <h2 className="section-heading">
        <CheckCircle2 size={16} /> Per-case outcomes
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
                {item.winner === "tie" ? "tie" : item.winner === "left" ? "A wins" : "B wins"}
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
                    <div className="compare-output-body">{result.output || "No output"}</div>
                    <div className="compare-output-foot">
                      {result.passed ? (
                        <Badge tone="success" dot>passed</Badge>
                      ) : (
                        <Badge tone="danger" dot>failed</Badge>
                      )}
                      {result.trace_id && (
                        <Link className="tiny-link" to={`/traces/${result.trace_id}`}>
                          trace <ArrowUpRight size={12} />
                        </Link>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
            {item.expected && (
              <div className="compare-expected">
                <span className="eval-label">Expected</span> {item.expected}
              </div>
            )}
            {item.winner !== "tie" && (
              <div className="compare-reason">
                {titleCase(item.winner === "left" ? "A" : "B")} scored higher on this case
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}