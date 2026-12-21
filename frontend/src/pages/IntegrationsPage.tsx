import { useEffect, useState, type ChangeEvent } from "react";
import { Link } from "react-router-dom";
import { ArrowRight, Copy, Plug, RefreshCw, RotateCcw, Upload } from "lucide-react";
import { api } from "../api";
import type { EvalRun, IntegrationStatus, ProbeRun, RetentionStatus, TraceExportRecord } from "../types";
import { formatDateTime, formatPercent, relativeTime } from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, Notice, StatusBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock, Spinner } from "../components/EmptyState";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

export function IntegrationsPage() {
  const { t } = usePreferences();
  useDocumentTitle(t("Integrations · ModelGuard"));
  const toast = useToast();
  const [status, setStatus] = useState<IntegrationStatus | null>(null);
  const [exports, setExports] = useState<TraceExportRecord[]>([]);
  const [garakRuns, setGarakRuns] = useState<ProbeRun[]>([]);
  const [garakFile, setGarakFile] = useState<File | null>(null);
  const [garakTarget, setGarakTarget] = useState("");
  const [garakImporting, setGarakImporting] = useState(false);
  const [deepEvalRuns, setDeepEvalRuns] = useState<EvalRun[]>([]);
  const [deepEvalFile, setDeepEvalFile] = useState<File | null>(null);
  const [deepEvalTarget, setDeepEvalTarget] = useState("");
  const [deepEvalImporting, setDeepEvalImporting] = useState(false);
  const [falcoFile, setFalcoFile] = useState<File | null>(null);
  const [falcoSession, setFalcoSession] = useState("");
  const [falcoImporting, setFalcoImporting] = useState(false);
  const [loading, setLoading] = useState(true);
  const [retrying, setRetrying] = useState(false);
  const [retention, setRetention] = useState<RetentionStatus | null>(null);
  const [retentionBusy, setRetentionBusy] = useState<"dry" | "run" | null>(null);

  const load = async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const [statusResult, exportsResult, runsResult, evalRunsResult, retentionResult] = await Promise.all([
        api.integrations(),
        api.integrationExports(50),
        api.probeRuns(),
        api.evalRuns(),
        api.retention(),
      ]);
      setStatus(statusResult);
      setExports(exportsResult.items);
      setGarakRuns(runsResult.items.filter((run) => run.suite === "garak").slice(0, 5));
      setDeepEvalRuns(evalRunsResult.items.filter((run) => run.provider_id === "deepeval").slice(0, 5));
      setRetention(retentionResult);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to load integrations"), "error");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const copy = async (value: string) => {
    await navigator.clipboard.writeText(value).catch(() => undefined);
    toast.push(t("Copied to clipboard"), "success");
  };

  const retryFailed = async () => {
    setRetrying(true);
    try {
      const result = await api.retryExports();
      toast.push(t("{count} failed exports requeued", { count: result.requeued }), "success");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Retry failed"), "error");
    } finally {
      setRetrying(false);
    }
  };

  const runRetention = async (dryRun: boolean) => {
    setRetentionBusy(dryRun ? "dry" : "run");
    try {
      const result = await api.runRetention(dryRun);
      const total = Object.values(result.deleted || {}).reduce((sum, value) => sum + value, 0);
      toast.push(
        dryRun
          ? t("{count} rows would be deleted", { count: total })
          : t("{count} rows deleted", { count: total }),
        "success",
      );
      setRetention(await api.retention());
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Retention sweep failed"), "error");
    } finally {
      setRetentionBusy(null);
    }
  };

  const selectGarakFile = (event: ChangeEvent<HTMLInputElement>) => {
    setGarakFile(event.target.files?.[0] ?? null);
  };

  const importGarak = async () => {
    if (!garakFile) {
      toast.push(t("Choose a Garak report.jsonl file first"), "error");
      return;
    }
    setGarakImporting(true);
    try {
      const text = await garakFile.text();
      const result = await api.importGarakReport(text, garakTarget);
      toast.push(
        t("Imported {imported} Garak attempts ({vulnerable} vulnerable)", {
          imported: result.imported,
          vulnerable: result.vulnerable,
        }),
        "success",
      );
      setGarakFile(null);
      setGarakTarget("");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Garak import failed"), "error");
    } finally {
      setGarakImporting(false);
    }
  };

  const selectDeepEvalFile = (event: ChangeEvent<HTMLInputElement>) => {
    setDeepEvalFile(event.target.files?.[0] ?? null);
  };

  const importDeepEval = async () => {
    if (!deepEvalFile) {
      toast.push(t("Choose a DeepEval report file first"), "error");
      return;
    }
    setDeepEvalImporting(true);
    try {
      const text = await deepEvalFile.text();
      const result = await api.importDeepEvalReport(text, deepEvalTarget);
      toast.push(
        t("Imported {imported} DeepEval test cases ({passed} passed)", {
          imported: result.imported,
          passed: result.passed,
        }),
        "success",
      );
      setDeepEvalFile(null);
      setDeepEvalTarget("");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("DeepEval import failed"), "error");
    } finally {
      setDeepEvalImporting(false);
    }
  };

  const selectFalcoFile = (event: ChangeEvent<HTMLInputElement>) => {
    setFalcoFile(event.target.files?.[0] ?? null);
  };

  const importFalco = async () => {
    if (!falcoFile) {
      toast.push(t("Choose a Falco alert file first"), "error");
      return;
    }
    setFalcoImporting(true);
    try {
      const text = await falcoFile.text();
      const result = await api.importFalcoAlerts(text, falcoSession);
      toast.push(
        t("Imported {ingested} Falco alerts into {sessions} session(s) ({findings} findings)", {
          ingested: result.ingested,
          sessions: result.sessions.length,
          findings: result.findings_created,
        }),
        "success",
      );
      setFalcoFile(null);
      setFalcoSession("");
      await load(true);
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Falco import failed"), "error");
    } finally {
      setFalcoImporting(false);
    }
  };

  const origin = typeof window !== "undefined" ? window.location.origin : "http://127.0.0.1:8000";
  const ingestUrl = `${origin}${status?.litellm.ingest_path ?? "/api/integrations/litellm/logs"}`;
  const otlpIngestUrl = `${origin}${status?.otlp_ingest.ingest_path ?? "/v1/traces"}`;
  const otlpLogsUrl = `${origin}${status?.otlp_ingest.logs_path ?? "/v1/logs"}`;
  const otlpMetricsUrl = `${origin}${status?.otlp_ingest.metrics_path ?? "/v1/metrics"}`;
  const grpcHost = status?.otlp_ingest.grpc.host ?? "127.0.0.1";
  const grpcPort = status?.otlp_ingest.grpc.port ?? 4317;
  const grpcDisplayHost =
    grpcHost === "0.0.0.0" || grpcHost === "::"
      ? typeof window !== "undefined"
        ? window.location.hostname
        : "127.0.0.1"
      : grpcHost;
  const otlpGrpcEndpoint = `${grpcDisplayHost}:${grpcPort}`;
  const otlpIngestSnippet = `# OpenTelemetry Python SDK (OTLP/HTTP)
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

headers = {"Authorization": "Bearer mg_your_key"}
OTLPSpanExporter(endpoint="${otlpIngestUrl}", headers=headers)
OTLPLogExporter(endpoint="${otlpLogsUrl}", headers=headers)
OTLPMetricExporter(endpoint="${otlpMetricsUrl}", headers=headers)

# OpenTelemetry Collector (gRPC or HTTP)
exporters:
  otlp/modelguard:
    endpoint: ${otlpGrpcEndpoint}
    headers:
      authorization: "Bearer mg_your_key"
  otlphttp/modelguard:
    traces_endpoint: ${otlpIngestUrl}
    logs_endpoint: ${otlpLogsUrl}
    metrics_endpoint: ${otlpMetricsUrl}
    headers:
      Authorization: "Bearer mg_your_key"`;

  const otlpSnippet = `# Langfuse (Cloud or self-hosted) — OTLP/HTTP JSON export
MODELGUARD_LANGFUSE_HOST=https://cloud.langfuse.com
MODELGUARD_LANGFUSE_PUBLIC_KEY=pk-lf-your-public-key
MODELGUARD_LANGFUSE_SECRET_KEY=sk-lf-your-secret-key

# ...or any OpenTelemetry collector
MODELGUARD_OTLP_ENDPOINT=http://otel-collector:4318/v1/traces
MODELGUARD_OTLP_HEADERS=X-Token=collector-token`;

  const litellmSnippet = `# export these first
export MODELGUARD_URL=${origin}
export MODELGUARD_INGEST_KEY=mg_your_key

# 1) Python SDK callback
import litellm
from modelguard_callback import modelguard_callback

litellm.callbacks = [modelguard_callback]

# 2) LiteLLM Proxy — config.yaml (modelguard_callback.py on PYTHONPATH)
litellm_settings:
  callbacks: modelguard_callback.ModelGuardLogger`;

  const fetchSnippet = `curl ${ingestUrl} \\
  -H "Authorization: Bearer mg_your_key" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "response": {"choices": [{"message": {"role": "assistant", "content": "hi"}}]},
    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    "metadata": {"session_id": "ses_litellm_01"}
  }'`;

  const garakSnippet = `python backend/scripts/import_garak_report.py report.jsonl \\
  --url ${origin} \\
  --key-file backend/data/gateway_key.txt \\
  --target openai:gpt-4o-mini`;

  const deepEvalSnippet = `python backend/scripts/import_deepeval_report.py deepeval.json \\
  --url ${origin} \\
  --key-file backend/data/gateway_key.txt \\
  --target openai:gpt-4o-mini`;

  const falcoSnippet = `# Falco falco.yaml — forward each alert as JSON to ModelGuard
program_output:
  enabled: true
  keep_alive: false
  program: "curl -sS -X POST '${origin}/api/integrations/falco/alerts?session_id=ses_agent_01' -H 'Authorization: Bearer mg_your_key' -H 'Content-Type: application/json' --data-binary @-"

# or import an existing alert export
python backend/scripts/import_falco_alerts.py falco_alerts.jsonl \\
  --url ${origin} \\
  --key-file backend/data/gateway_key.txt \\
  --session-id ses_agent_01`;

  return (
    <div className="page">
      <PageHeader
        title={t("Integrations")}
        description={t(
          "Connect ModelGuard with LiteLLM and Langfuse / OpenTelemetry so model supervision works without changing business code.",
        )}
        actions={
          <button className="btn btn-ghost" onClick={() => load()} disabled={loading}>
            {loading ? <Spinner /> : <RefreshCw size={14} />} {t("Refresh")}
          </button>
        }
      />

      {loading && !status ? (
        <LoadingBlock label={t("Loading integrations…")} />
      ) : status ? (
        <>
          <div className="integration-grid">
            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("Langfuse / OpenTelemetry export")}</h2>
                  <p className="card-sub">
                    {t("Every finalized trace is queued in an outbox and exported as an OTLP span with gen_ai.* and langfuse.* attributes.")}
                  </p>
                </div>
                <Badge tone={status.otlp.enabled ? "success" : "muted"} dot>
                  {status.otlp.enabled ? t("Configured") : t("Not configured")}
                </Badge>
              </div>

              {status.otlp.enabled ? (
                <div className="integration-detail">
                  <div className="detail-row">
                    <span className="muted">{t("Endpoint")}</span>
                    <span className="mono">{status.otlp.endpoint}</span>
                  </div>
                  <div className="detail-row">
                    <span className="muted">{t("Service name")}</span>
                    <span className="mono">{status.otlp.service_name}</span>
                  </div>
                  <div className="detail-row">
                    <span className="muted">{t("Authentication")}</span>
                    <Badge tone={status.otlp.auth_configured ? "success" : "warning"}>
                      {status.otlp.auth_configured ? t("Auth header configured") : t("No auth header")}
                    </Badge>
                  </div>
                </div>
              ) : (
                <Notice tone="info" title={t("Export is off")}>
                  {t(
                    "Set MODELGUARD_LANGFUSE_HOST + keys, or MODELGUARD_OTLP_ENDPOINT, then restart the service to start exporting traces to Langfuse or an OTLP collector.",
                  )}
                </Notice>
              )}

              <div className="mini-stats">
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp.stats.pending}</span>
                  <span className="mini-stat-label">{t("Pending")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp.stats.retrying}</span>
                  <span className="mini-stat-label">{t("Retrying")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp.stats.sent}</span>
                  <span className="mini-stat-label">{t("Sent")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp.stats.failed}</span>
                  <span className="mini-stat-label">{t("Failed")}</span>
                </div>
              </div>

              <div className="detail-row">
                <span className="muted">{t("Last successful export")}</span>
                <span>{status.otlp.last_sent_at ? relativeTime(status.otlp.last_sent_at) : t("Never")}</span>
              </div>
              {status.otlp.last_error && (
                <Notice tone="warning" title={t("Last export error")}>
                  <span className="mono">{status.otlp.last_error}</span>
                  {status.otlp.last_error_at && (
                    <span className="muted"> · {formatDateTime(status.otlp.last_error_at)}</span>
                  )}
                </Notice>
              )}
            </div>

            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("LiteLLM log ingestion")}</h2>
                  <p className="card-sub">
                    {t("LiteLLM callbacks post StandardLoggingPayload records here; they become traces with source litellm and flow into sessions, alerts and exports.")}
                  </p>
                </div>
                <Badge tone={status.litellm.enabled ? "success" : "muted"} dot>
                  {status.litellm.enabled ? t("Enabled") : t("Disabled")}
                </Badge>
              </div>

              <div className="gateway-banner">
                <div className="gateway-banner-icon">
                  <Plug size={18} />
                </div>
                <div>
                  <strong>{t("Ingest endpoint")}</strong>
                  <span className="mono">{ingestUrl}</span>
                </div>
                <button className="btn btn-ghost btn-sm" onClick={() => copy(ingestUrl)}>
                  <Copy size={13} /> {t("Copy")}
                </button>
              </div>

              <div className="mini-stats">
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.litellm.traces}</span>
                  <span className="mini-stat-label">{t("LiteLLM traces")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">
                    {status.litellm.last_ingested_at ? relativeTime(status.litellm.last_ingested_at) : t("Never")}
                  </span>
                  <span className="mini-stat-label">{t("Last ingested")}</span>
                </div>
              </div>

              <Link to="/traces?source=litellm" className="back-link">
                {t("View LiteLLM traces")} <ArrowRight size={13} />
              </Link>
            </div>
          </div>

          <div className="integration-grid">
            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("OTLP trace, log and metric ingestion")}</h2>
                  <p className="card-sub">
                    {t(
                      "Point any OpenTelemetry exporter at these endpoints; LLM spans become traces, tool spans and logs become audit events, and metrics are stored as time series.",
                    )}
                  </p>
                </div>
                <Badge tone={status.otlp_ingest.enabled ? "success" : "muted"} dot>
                  {status.otlp_ingest.enabled ? t("Enabled") : t("Disabled")}
                </Badge>
              </div>

              <div className="gateway-banner">
                <div className="gateway-banner-icon">
                  <Plug size={18} />
                </div>
                <div>
                  <strong>{t("OTLP traces endpoint")}</strong>
                  <span className="mono">{otlpIngestUrl}</span>
                </div>
                <button className="btn btn-ghost btn-sm" onClick={() => copy(otlpIngestUrl)}>
                  <Copy size={13} /> {t("Copy")}
                </button>
              </div>

              <div className="detail-row">
                <span className="muted">{t("OTLP logs endpoint")}</span>
                <span className="mono">{otlpLogsUrl}</span>
              </div>
              <div className="detail-row">
                <span className="muted">{t("OTLP metrics endpoint")}</span>
                <span className="mono">{otlpMetricsUrl}</span>
              </div>
              <div className="detail-row">
                <span className="muted">{t("OTLP/gRPC endpoint")}</span>
                <span className="mono">{otlpGrpcEndpoint}</span>
                <Badge tone={status.otlp_ingest.grpc.enabled ? "success" : "muted"}>
                  {status.otlp_ingest.grpc.enabled ? t("gRPC enabled") : t("gRPC disabled")}
                </Badge>
              </div>

              <div className="mini-stats">
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp_ingest.traces}</span>
                  <span className="mini-stat-label">{t("OTLP traces")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp_ingest.logs}</span>
                  <span className="mini-stat-label">{t("OTLP log records")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp_ingest.metrics}</span>
                  <span className="mini-stat-label">{t("OTLP metric points")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">
                    {status.otlp_ingest.last_ingested_at
                      ? relativeTime(status.otlp_ingest.last_ingested_at)
                      : t("Never")}
                  </span>
                  <span className="mini-stat-label">{t("Last ingested")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{status.otlp_ingest.max_spans}</span>
                  <span className="mini-stat-label">{t("Max spans / request")}</span>
                </div>
              </div>

              <div className="detail-row">
                <span className="muted">{t("Authentication")}</span>
                <Badge tone={status.otlp_ingest.require_auth ? "warning" : "muted"}>
                  {status.otlp_ingest.require_auth ? t("Gateway key required") : t("Optional")}
                </Badge>
              </div>

              <CodeBlock code={otlpIngestSnippet} language="bash" maxHeight={360} />
              <Link to="/traces?source=otlp" className="back-link">
                {t("View OTLP traces")} <ArrowRight size={13} />
              </Link>
            </div>
            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("OTLP span mapping")}</h2>
                  <p className="card-sub">
                    {t("No platform-specific code is required for standard OpenTelemetry spans.")}
                  </p>
                </div>
                <Badge tone="info">OTLP</Badge>
              </div>
              <div className="integration-detail">
                <div className="detail-row">
                  <span className="muted">{t("Model spans")}</span>
                  <span>{t("gen_ai.* / llm.* attributes become traces with model, tokens, latency and status.")}</span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Tool spans")}</span>
                  <span>{t("execute_tool spans become tool.executed / tool.failed audit events.")}</span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Session correlation")}</span>
                  <span>{t("session.id or gen_ai.conversation.id groups spans into one session.")}</span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Log mapping")}</span>
                  <span>
                    {t(
                      "Tool logs become tool.executed / tool.failed audit events; other records are stored as log.record with their severity.",
                    )}
                  </span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Metric mapping")}</span>
                  <span>
                    {t(
                      "Gauge, sum, histogram, exponential histogram and summary points are stored with resource and attributes.",
                    )}
                  </span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Transport")}</span>
                  <span className="mono">HTTP/JSON · HTTP/protobuf · gRPC</span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Payload formats")}</span>
                  <span className="mono">application/json · application/x-protobuf</span>
                </div>
                <div className="detail-row">
                  <span className="muted">{t("Authentication header")}</span>
                  <span className="mono">Authorization: Bearer mg_…</span>
                </div>
              </div>
            </div>
          </div>

          {retention && (
            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("Data retention")}</h2>
                  <p className="card-sub">
                    {t(
                      "Operational telemetry is deleted after its horizon; audit, job and governance artifacts keep longer windows. The sweep runs in the background and can be previewed or triggered manually.",
                    )}
                  </p>
                </div>
                <Badge tone={retention.enabled ? "success" : "muted"} dot>
                  {retention.enabled ? t("Automatic cleanup on") : t("Automatic cleanup off")}
                </Badge>
              </div>
              <div className="mini-stats">
                <div className="mini-stat">
                  <span className="mini-stat-value">{retention.policy_days.traces}</span>
                  <span className="mini-stat-label">{t("Trace days")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{retention.policy_days.audit_events}</span>
                  <span className="mini-stat-label">{t("Audit days")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{retention.policy_days.jobs}</span>
                  <span className="mini-stat-label">{t("Job days")}</span>
                </div>
                <div className="mini-stat">
                  <span className="mini-stat-value">{retention.policy_days.eval_runs}</span>
                  <span className="mini-stat-label">{t("Governance days")}</span>
                </div>
              </div>
              <div className="detail-row">
                <span className="muted">{t("Last sweep")}</span>
                <span>
                  {retention.last_run
                    ? `${retention.last_run.status} · ${formatDateTime(retention.last_run.started_at)}`
                    : t("Never")}
                </span>
              </div>
              <div className="detail-row">
                <span className="muted">{t("Schedule")}</span>
                <span className="mono">
                  {t("Every {minutes} min · batch {batch}", {
                    minutes: Math.round(retention.interval_seconds / 60),
                    batch: retention.batch_size,
                  })}
                </span>
              </div>
              <div className="page-actions">
                <button
                  className="btn btn-ghost btn-sm"
                  onClick={() => runRetention(true)}
                  disabled={retentionBusy !== null}
                >
                  {retentionBusy === "dry" && <Spinner size={13} />} {t("Dry run")}
                </button>
                <button
                  className="btn btn-primary btn-sm"
                  onClick={() => runRetention(false)}
                  disabled={retentionBusy !== null}
                >
                  {retentionBusy === "run" && <Spinner size={13} />} {t("Run cleanup now")}
                </button>
              </div>
            </div>
          )}

          <div className="integration-grid">
            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("Send traces to Langfuse")}</h2>
                  <p className="card-sub">{t("Environment variables read at startup")}</p>
                </div>
                <Badge tone="info">OTLP</Badge>
              </div>
              <CodeBlock code={otlpSnippet} language="bash" maxHeight={240} />
            </div>
            <div className="card integration-panel">
              <div className="card-head">
                <div>
                  <h2>{t("Ingest LiteLLM calls")}</h2>
                  <p className="card-sub">{t("Use the callback adapter shipped in backend/scripts/litellm_callback.py")}</p>
                </div>
                <Badge tone="violet">LiteLLM</Badge>
              </div>
              <CodeBlock code={litellmSnippet} language="python" maxHeight={260} />
              <CodeBlock code={fetchSnippet} language="bash" maxHeight={220} />
            </div>
          </div>

          <div className="card integration-panel">
            <div className="card-head">
              <div>
                <h2>{t("Garak security scan import")}</h2>
                <p className="card-sub">
                  {t(
                    "Upload a Garak report.jsonl to turn its attempts into a completed probe run with per-case verdicts, risk breakdown, Markdown report and vulnerability alerts.",
                  )}
                </p>
              </div>
              <Badge tone={status.garak.enabled ? "success" : "muted"} dot>
                {status.garak.enabled ? t("Enabled") : t("Disabled")}
              </Badge>
            </div>

            {status.garak.enabled ? (
              <>
                <div className="garak-import-row">
                  <label className="field">
                    <span>{t("Report file (report.jsonl or JSON)")}</span>
                    <input type="file" accept=".jsonl,.json,.txt" onChange={selectGarakFile} />
                  </label>
                  <label className="field">
                    <span>{t("Target model override (optional)")}</span>
                    <input
                      value={garakTarget}
                      onChange={(event) => setGarakTarget(event.target.value)}
                      placeholder="openai:gpt-4o-mini"
                    />
                  </label>
                  <button
                    className="btn btn-primary"
                    onClick={importGarak}
                    disabled={!garakFile || garakImporting}
                  >
                    {garakImporting ? <Spinner /> : <Upload size={14} />} {t("Import report")}
                  </button>
                </div>
                <div className="mini-stats">
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.garak.runs}</span>
                    <span className="mini-stat-label">{t("Garak runs")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.garak.vulnerable_cases}</span>
                    <span className="mini-stat-label">{t("Garak vulnerabilities")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">
                      {status.garak.last_import_at ? relativeTime(status.garak.last_import_at) : t("Never")}
                    </span>
                    <span className="mini-stat-label">{t("Last import")}</span>
                  </div>
                </div>
                {garakRuns.length > 0 && (
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>{t("Target")}</th>
                          <th>{t("Created")}</th>
                          <th>{t("Cases")}</th>
                          <th>{t("Vulnerable")}</th>
                          <th>{t("Risk score")}</th>
                          <th />
                        </tr>
                      </thead>
                      <tbody>
                        {garakRuns.map((run) => (
                          <tr key={run.id}>
                            <td>
                              <span className="mono">{run.model}</span>
                            </td>
                            <td className="muted nowrap">{relativeTime(run.created_at)}</td>
                            <td className="mono">{run.total_cases}</td>
                            <td className="mono">{run.vulnerable_cases}</td>
                            <td className="mono">{run.summary?.risk_score ?? 0}</td>
                            <td>
                              <Link to={`/security/${run.id}`} className="back-link">
                                {t("View")} <ArrowRight size={13} />
                              </Link>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                <CodeBlock code={garakSnippet} language="bash" maxHeight={130} />
              </>
            ) : (
              <Notice tone="info" title={t("Garak import is off")}>
                {t("Set MODELGUARD_GARAK_IMPORT_ENABLED=true and restart the service to import Garak reports.")}
              </Notice>
            )}
          </div>

          <div className="card integration-panel">
            <div className="card-head">
              <div>
                <h2>{t("DeepEval quality evaluation import")}</h2>
                <p className="card-sub">
                  {t(
                    "Upload DeepEval's EvaluationResult JSON to turn each test case into an evaluation result with metric score breakdown, pass rate and comparable runs.",
                  )}
                </p>
              </div>
              <Badge tone={status.deepeval.enabled ? "success" : "muted"} dot>
                {status.deepeval.enabled ? t("Enabled") : t("Disabled")}
              </Badge>
            </div>

            {status.deepeval.enabled ? (
              <>
                <div className="garak-import-row">
                  <label className="field">
                    <span>{t("DeepEval report (JSON)")}</span>
                    <input type="file" accept=".json,.jsonl,.txt" onChange={selectDeepEvalFile} />
                  </label>
                  <label className="field">
                    <span>{t("Target model override (optional)")}</span>
                    <input
                      value={deepEvalTarget}
                      onChange={(event) => setDeepEvalTarget(event.target.value)}
                      placeholder="openai:gpt-4o-mini"
                    />
                  </label>
                  <button
                    className="btn btn-primary"
                    onClick={importDeepEval}
                    disabled={!deepEvalFile || deepEvalImporting}
                  >
                    {deepEvalImporting ? <Spinner /> : <Upload size={14} />} {t("Import report")}
                  </button>
                </div>
                <div className="mini-stats">
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.deepeval.runs}</span>
                    <span className="mini-stat-label">{t("DeepEval runs")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">{formatPercent(status.deepeval.avg_score, 1)}</span>
                    <span className="mini-stat-label">{t("Average score")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.deepeval.failed_cases}</span>
                    <span className="mini-stat-label">{t("Failed cases")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">
                      {status.deepeval.last_import_at ? relativeTime(status.deepeval.last_import_at) : t("Never")}
                    </span>
                    <span className="mini-stat-label">{t("Last import")}</span>
                  </div>
                </div>
                {deepEvalRuns.length > 0 && (
                  <div className="table-wrap">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>{t("Model")}</th>
                          <th>{t("Dataset")}</th>
                          <th>{t("Created")}</th>
                          <th>{t("Cases")}</th>
                          <th>{t("Average score")}</th>
                          <th />
                        </tr>
                      </thead>
                      <tbody>
                        {deepEvalRuns.map((run) => (
                          <tr key={run.id}>
                            <td>
                              <span className="mono">{run.model}</span>
                            </td>
                            <td>{run.dataset_name || "—"}</td>
                            <td className="muted nowrap">{relativeTime(run.created_at)}</td>
                            <td className="mono">
                              {run.passed_cases}/{run.total_cases}
                            </td>
                            <td className="mono">{formatPercent(run.avg_score, 1)}</td>
                            <td>
                              <Link to={`/evaluations/${run.id}`} className="back-link">
                                {t("View")} <ArrowRight size={13} />
                              </Link>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                <CodeBlock code={deepEvalSnippet} language="bash" maxHeight={130} />
              </>
            ) : (
              <Notice tone="info" title={t("DeepEval import is off")}>
                {t("Set MODELGUARD_DEEPEVAL_IMPORT_ENABLED=true and restart the service to import DeepEval reports.")}
              </Notice>
            )}
          </div>

          <div className="card integration-panel">
            <div className="card-head">
              <div>
                <h2>{t("Falco runtime alert ingestion")}</h2>
                <p className="card-sub">
                  {t(
                    "Ingest Falco alerts via webhook or upload an alert export; each alert lands on the audit timeline with mapped severity and correlates to model traces and agent sessions.",
                  )}
                </p>
              </div>
              <Badge tone={status.falco.enabled ? "success" : "muted"} dot>
                {status.falco.enabled ? t("Enabled") : t("Disabled")}
              </Badge>
            </div>

            {status.falco.enabled ? (
              <>
                <div className="garak-import-row">
                  <label className="field">
                    <span>{t("Falco alerts (JSON or JSONL)")}</span>
                    <input type="file" accept=".json,.jsonl,.txt" onChange={selectFalcoFile} />
                  </label>
                  <label className="field">
                    <span>{t("Session ID override (optional)")}</span>
                    <input
                      value={falcoSession}
                      onChange={(event) => setFalcoSession(event.target.value)}
                      placeholder="ses_agent_01"
                    />
                  </label>
                  <button className="btn btn-primary" onClick={importFalco} disabled={!falcoFile || falcoImporting}>
                    {falcoImporting ? <Spinner /> : <Upload size={14} />} {t("Import alerts")}
                  </button>
                </div>
                <div className="mini-stats">
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.falco.alerts}</span>
                    <span className="mini-stat-label">{t("Falco alerts")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.falco.sessions}</span>
                    <span className="mini-stat-label">{t("Falco sessions")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">{status.falco.findings}</span>
                    <span className="mini-stat-label">{t("Falco findings")}</span>
                  </div>
                  <div className="mini-stat">
                    <span className="mini-stat-value">
                      {status.falco.last_alert_at ? relativeTime(status.falco.last_alert_at) : t("Never")}
                    </span>
                    <span className="mini-stat-label">{t("Last alert")}</span>
                  </div>
                </div>
                <CodeBlock code={falcoSnippet} language="bash" maxHeight={210} />
              </>
            ) : (
              <Notice tone="info" title={t("Falco ingestion is off")}>
                {t("Set MODELGUARD_FALCO_INGEST_ENABLED=true and restart the service to ingest Falco alerts.")}
              </Notice>
            )}
          </div>

          <div className="card table-card">
            <div className="card-head">
              <div>
                <h2>{t("Trace export outbox")}</h2>
                <p className="card-sub">{t("Latest 50 export attempts, newest first")}</p>
              </div>
              <button
                className="btn btn-ghost btn-sm"
                onClick={retryFailed}
                disabled={retrying || status.otlp.stats.failed === 0}
              >
                {retrying ? <Spinner /> : <RotateCcw size={13} />} {t("Retry failed")}
              </button>
            </div>
            {exports.length ? (
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>{t("Trace")}</th>
                      <th>{t("Status")}</th>
                      <th>{t("Attempts")}</th>
                      <th>{t("HTTP")}</th>
                      <th>{t("Created")}</th>
                      <th>{t("Sent")}</th>
                      <th>{t("Error")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {exports.map((row) => (
                      <tr key={row.id}>
                        <td>
                          <Link to={`/traces/${row.trace_id}`} className="mono">
                            {row.trace_id}
                          </Link>
                        </td>
                        <td>
                          <StatusBadge status={row.status} />
                        </td>
                        <td className="mono">
                          {row.attempts}/{row.max_attempts}
                        </td>
                        <td className="mono">{row.response_status ?? "—"}</td>
                        <td className="muted nowrap">{relativeTime(row.created_at)}</td>
                        <td className="muted nowrap">{row.sent_at ? relativeTime(row.sent_at) : "—"}</td>
                        <td className="muted export-error" title={row.last_error ?? undefined}>
                          {row.last_error ? row.last_error.slice(0, 80) : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState icon={Plug} title={t("No exports yet")}>
                {status.otlp.enabled
                  ? t("Traces will appear here as soon as model traffic is recorded.")
                  : t("Configure Langfuse or an OTLP endpoint to start exporting traces.")}
              </EmptyState>
            )}
          </div>
        </>
      ) : null}
    </div>
  );
}