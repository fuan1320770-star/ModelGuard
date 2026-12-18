import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowRight, Copy, Plug, RefreshCw, RotateCcw } from "lucide-react";
import { api } from "../api";
import type { IntegrationStatus, TraceExportRecord } from "../types";
import { formatDateTime, relativeTime } from "../format";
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
  const [loading, setLoading] = useState(true);
  const [retrying, setRetrying] = useState(false);

  const load = async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const [statusResult, exportsResult] = await Promise.all([
        api.integrations(),
        api.integrationExports(50),
      ]);
      setStatus(statusResult);
      setExports(exportsResult.items);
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

  const origin = typeof window !== "undefined" ? window.location.origin : "http://127.0.0.1:8000";
  const ingestUrl = `${origin}${status?.litellm.ingest_path ?? "/api/integrations/litellm/logs"}`;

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