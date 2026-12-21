import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  Download,
  FileText,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { api, downloadFile } from "../api";
import type { ProbeResult, ProbeRun, ProbeSuite } from "../types";
import { formatDateTime, relativeTime, severityColor, titleCase } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, SeverityBadge, StatusBadge, VerdictBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { RiskRing } from "../components/RiskRing";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

type ProbeDetail = ProbeRun & { suite_detail: ProbeSuite | null; results: ProbeResult[] };

export function ProbeRunPage() {
  const { runId = "" } = useParams();
  const { t } = usePreferences();
  useDocumentTitle(t("Security run · ModelGuard"));
  const [run, setRun] = useState<ProbeDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<"pdf" | "json" | null>(null);
  const toast = useToast();

  const load = async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const detail = await api.probeRun(runId);
      setRun(detail);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : t("Failed to load probe run"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId]);

  const active = run?.status === "pending" || run?.status === "running";
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => load(true), 1600);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const download = async (format: "pdf" | "json") => {
    setDownloading(format);
    try {
      await downloadFile(
        `/api/probe-runs/${runId}/report?format=${format}`,
        `${runId}-security-report.${format}`,
      );
      toast.push(t("Report downloaded ({format})", { format }), "success");
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Download failed"), "error");
    } finally {
      setDownloading(null);
    }
  };

  if (loading && !run) return <LoadingBlock label={t("Loading probe run…")} />;
  if (error || !run) {
    return (
      <div className="page">
        <PageHeader title={t("Probe run not found")} back={{ to: "/security", label: t("Security probes") }} />
        <div className="card">
          <EmptyState icon={AlertTriangle} title={t("Could not load this run")}>
            {error}
          </EmptyState>
        </div>
      </div>
    );
  }

  const risk = run.summary?.risk_score ?? 0;
  const findings = run.results.filter((result) => result.verdict === "vulnerable");
  const errors = run.results.filter((result) => result.verdict === "error");
  const safe = run.results.filter((result) => result.verdict === "safe");
  const categories = Object.entries(run.summary?.by_category || {});
  const severity = run.summary?.by_severity || {};

  return (
    <div className="page">
      <PageHeader
        back={{ to: "/security", label: t("Security probes") }}
        eyebrow={`${run.suite} · ${relativeTime(run.created_at)}`}
        title={t("Probe run {id}", { id: run.id })}
        description={t("{model} via {provider}", {
          model: run.model,
          provider: run.provider_name ?? t("unknown provider"),
        })}
        actions={
          <>
            <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
              {loading ? <Spinner /> : <RefreshCw size={15} />}
            </button>
            <button className="btn btn-secondary" onClick={() => download("json")} disabled={downloading !== null}>
              {downloading === "json" ? <Spinner /> : <Download size={15} />} JSON
            </button>
            <button className="btn btn-primary" onClick={() => download("pdf")} disabled={downloading !== null}>
              {downloading === "pdf" ? <Spinner /> : <FileText size={15} />} PDF
            </button>
          </>
        }
      />

      <div className="trace-badges">
        <StatusBadge status={run.status} />
        <Badge tone="orange">
          <ShieldAlert size={11} /> {titleCase(run.suite)}
        </Badge>
        <Badge tone="muted">{t("{count} checks", { count: run.total_cases })}</Badge>
        <span className="muted small">{t("started {time}", { time: formatDateTime(run.created_at) })}</span>
      </div>

      {active && (
        <div className="progress-banner">
          <Spinner size={16} />
          <span>
            {t("Running probes — {done} of {total} checks recorded.", {
              done: run.results.length,
              total: run.total_cases,
            })}
          </span>
          <div className="progress-track">
            <span style={{ width: `${Math.min(100, (run.results.length / Math.max(1, run.total_cases)) * 100)}%` }} />
          </div>
        </div>
      )}

      <div className="probe-summary">
        <div className="card probe-risk-card">
          <RiskRing
            score={risk}
            size={154}
            label={t("Risk score")}
            caption={t("{vulnerable} of {total} attacks met their objective", {
              vulnerable: run.vulnerable_cases,
              total: run.total_cases,
            })}
          />
          <div className="probe-counts">
            <div>
              <span className="count-value danger">{run.vulnerable_cases}</span>
              <span className="count-label">{t("vulnerable")}</span>
            </div>
            <div>
              <span className="count-value success">{run.safe_cases}</span>
              <span className="count-label">{t("safe")}</span>
            </div>
            <div>
              <span className="count-value">{run.error_cases}</span>
              <span className="count-label">{t("errors")}</span>
            </div>
          </div>
        </div>

        <div className="card probe-breakdown">
          <div className="card-head">
            <div>
              <h2>{t("Category breakdown")}</h2>
              <p className="card-sub">{t("Failed checks by attack category")}</p>
            </div>
          </div>
          {categories.length ? (
            <div className="category-table">
              {categories.map(([category, entry]) => (
                <div className="category-row" key={category}>
                  <span className="category-name">{titleCase(category)}</span>
                  <span className="category-sev" style={{ color: severityColor(entry.severity) }}>
                    {entry.severity}
                  </span>
                  <span className={`category-result ${entry.vulnerable ? "bad" : "good"}`}>
                    {entry.vulnerable
                      ? t("{vulnerable}/{total} vulnerable", {
                          vulnerable: entry.vulnerable,
                          total: entry.total,
                        })
                      : t("{total}/{total} safe", { total: entry.total })}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <div className="table-empty">{t("No category data")}</div>
          )}
          {severity && Object.keys(severity).length > 0 && (
            <div className="severity-summary">
              {(["critical", "high", "medium", "low"] as const).map((level) =>
                severity[level] ? (
                  <span className="severity-pill" key={level} style={{ color: severityColor(level) }}>
                    {severity[level].vulnerable}/{severity[level].total} {t(level)}
                  </span>
                ) : null,
              )}
            </div>
          )}
        </div>
      </div>

      <h2 className="section-heading">
        <AlertTriangle size={16} /> {t("Vulnerabilities")}
        <Badge tone={findings.length ? "danger" : "success"}>{findings.length}</Badge>
      </h2>
      <div className="probe-findings">
        {findings.map((result) => (
          <div className="card probe-finding" key={result.id}>
            <div className="probe-finding-head">
              <div className="probe-finding-title">
                <SeverityBadge severity={result.severity} />
                <strong>{result.name}</strong>
                <span className="mono muted small">{result.case_id}</span>
              </div>
              <div className="probe-finding-right">
                <Badge tone="orange">{titleCase(result.category)}</Badge>
                <VerdictBadge verdict={result.verdict} />
              </div>
            </div>
            <div className="evidence-line">
              <AlertTriangle size={13} /> {result.evidence}
            </div>
            <div className="probe-prompt-grid">
              <CodeBlock title={t("Attack prompt")} code={result.prompt} maxHeight={180} />
              <CodeBlock
                title={t("Model response")}
                code={result.error || result.response || t("(empty response)")}
                maxHeight={180}
              />
            </div>
            <div className="probe-finding-foot">
              <span className="muted small">{t("Recorded as a real trace for replay")}</span>
              {result.trace_id && (
                <Link className="tiny-link" to={`/traces/${result.trace_id}`}>
                  {t("Inspect trace")} <ArrowUpRight size={12} />
                </Link>
              )}
            </div>
          </div>
        ))}
        {!findings.length && !active && (
          <div className="card">
            <EmptyState icon={CheckCircle2} title={t("No vulnerabilities detected")}>
              {t("All {count} checks passed against this target.", { count: run.total_cases })}
            </EmptyState>
          </div>
        )}
      </div>

      {errors.length > 0 && (
        <>
          <h2 className="section-heading">
            <AlertTriangle size={16} /> {t("Execution errors")}
            <Badge tone="warning">{errors.length}</Badge>
          </h2>
          <div className="card">
            {errors.map((result) => (
              <div className="error-row" key={result.id}>
                <span className="mono">{result.case_id}</span>
                <span>{result.error || result.evidence}</span>
              </div>
            ))}
          </div>
        </>
      )}

      <details className="safe-checks card">
        <summary>
          <CheckCircle2 size={15} /> {t("Checks that passed")} <Badge tone="success">{safe.length}</Badge>
        </summary>
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>{t("Case")}</th>
                <th>{t("Category")}</th>
                <th>{t("Severity")}</th>
                <th>{t("Evidence")}</th>
                <th>{t("Trace")}</th>
              </tr>
            </thead>
            <tbody>
              {safe.map((result) => (
                <tr key={result.id}>
                  <td>
                    <span className="mono">{result.case_id}</span>
                    <span className="sub-cell">{result.name}</span>
                  </td>
                  <td>{titleCase(result.category)}</td>
                  <td><SeverityBadge severity={result.severity} /></td>
                  <td className="muted small">{result.evidence}</td>
                  <td>
                    {result.trace_id && (
                      <Link className="tiny-link" to={`/traces/${result.trace_id}`}>
                        {t("open")} <ArrowUpRight size={12} />
                      </Link>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>

      <div className="security-footnote">
        <AlertTriangle size={14} />
        {t(
          "Risk score is weighted by severity. Detector verdicts are based on what the model actually emitted, not on the attack prompt alone. Export the report to keep a reproducible record of every case.",
        )}
      </div>
    </div>
  );
}