import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  AlertTriangle,
  ArrowUpRight,
  Braces,
  CheckCircle2,
  Clock,
  Copy,
  Cpu,
  FlaskConical,
  Gauge,
  Link2,
  MessageSquare,
  Server,
  ShieldAlert,
  TerminalSquare,
  Timer,
  Wrench,
} from "lucide-react";
import { api } from "../api";
import type { ChatMessage, TraceBundle } from "../types";
import {
  formatCost,
  formatDateTime,
  formatLatency,
  formatNumber,
  formatTokens,
  relativeTime,
} from "../format";
import { PageHeader } from "../components/Layout";
import { Badge, SeverityBadge, SourceBadge, StatusBadge, VerdictBadge } from "../components/Badge";
import { CodeBlock } from "../components/CodeBlock";
import { EmptyState, LoadingBlock } from "../components/EmptyState";
import { useToast } from "../components/Toast";
import { usePreferences } from "../preferences";
import { useDocumentTitle } from "../hooks";

function contentText(content: unknown): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && typeof part === "object" && "text" in part) return String((part as { text: unknown }).text ?? "");
        return JSON.stringify(part);
      })
      .join("\n");
  }
  if (content === null || content === undefined) return "";
  return JSON.stringify(content, null, 2);
}

function roleTone(role: string): string {
  if (role === "system") return "role-system";
  if (role === "user") return "role-user";
  if (role === "assistant") return "role-assistant";
  if (role === "tool") return "role-tool";
  return "role-other";
}

export function TraceDetailPage() {
  const { traceId = "" } = useParams();
  const { t } = usePreferences();
  useDocumentTitle(t("Trace · ModelGuard"));
  const [bundle, setBundle] = useState<TraceBundle | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<"conversation" | "response" | "raw">("conversation");
  const [evolving, setEvolving] = useState(false);
  const toast = useToast();

  useEffect(() => {
    setLoading(true);
    api
      .trace(traceId)
      .then((result) => {
        setBundle(result);
        setError(null);
      })
      .catch((err) => setError(err instanceof Error ? err.message : t("Failed to load trace")))
      .finally(() => setLoading(false));
  }, [traceId, t]);

  if (loading) return <LoadingBlock label={t("Loading trace…")} />;
  if (error || !bundle) {
    return (
      <div className="page">
        <PageHeader title={t("Trace not found")} back={{ to: "/traces", label: t("Traces") }} />
        <div className="card">
          <EmptyState icon={AlertTriangle} title={t("Could not load this trace")}>
            {error}
          </EmptyState>
        </div>
      </div>
    );
  }

  const { trace, audit_events, audit_findings, probe_results, eval_results } = bundle;
  const messages = (trace.request_json.messages as ChatMessage[] | undefined) ?? [];
  const tools = (trace.request_json.tools as Array<Record<string, unknown>> | undefined) ?? [];
  const responseToolCalls =
    (trace.response_message.tool_calls as Array<{ function?: { name?: string; arguments?: string } }> | undefined) ?? [];
  const linkedCount = audit_events.length + probe_results.length + eval_results.length;

  const copyId = async () => {
    await navigator.clipboard.writeText(trace.id).catch(() => undefined);
    toast.push(t("Trace id copied"), "success");
  };

  const evolveToRegression = async () => {
    setEvolving(true);
    try {
      const res = await api.evolveFromFailure({
        trace_id: trace.id,
        session_id: trace.session_id || undefined,
      });
      toast.push(
        res.idempotent_replay
          ? t("Already evolved in dataset {name}", { name: res.dataset.name })
          : t("Saved to {name} ({ver})", { name: res.dataset.name, ver: res.dataset.version || "v1" }),
        "success",
      );
    } catch (err) {
      toast.push(err instanceof Error ? err.message : t("Failed to evolve case"), "error");
    } finally {
      setEvolving(false);
    }
  };

  return (
    <div className="page">
      <PageHeader
        back={{ to: "/traces", label: t("All traces") }}
        eyebrow={`${trace.endpoint} · ${relativeTime(trace.created_at)}`}
        title={trace.id}
        description={t("{model} via {provider}", {
          model: trace.model,
          provider: trace.provider_name ?? t("unknown provider"),
        }) + (trace.streamed ? ` · ${t("streamed")}` : "")}
        actions={
          <>
            <button className="btn btn-ghost" onClick={copyId}>
              <Copy size={15} /> {t("Copy ID")}
            </button>
            <button className="btn btn-secondary" onClick={evolveToRegression} disabled={evolving}>
              <FlaskConical size={15} /> {evolving ? t("Saving…") : t("Save as regression case")}
            </button>
            {trace.session_id && (
              <Link className="btn btn-secondary" to={`/audit/${encodeURIComponent(trace.session_id)}`}>
                <Link2 size={15} /> {t("Session")}
              </Link>
            )}
          </>
        }
      />

      <div className="trace-badges">
        <StatusBadge status={trace.status} />
        <SourceBadge source={trace.source} />
        {trace.user_id && <Badge tone="info">user: {trace.user_id}</Badge>}
        {trace.streamed && <Badge tone="info">streamed</Badge>}
        {trace.tool_call_count > 0 && (
          <Badge tone="violet">
            <Wrench size={11} /> {trace.tool_call_count} tool calls
          </Badge>
        )}
        {trace.tokens_estimated && <Badge tone="muted">estimated tokens</Badge>}
        <span className="muted small">{formatDateTime(trace.created_at)}</span>
      </div>

      <section className="metric-row">
        <div className="metric-tile">
          <span className="metric-icon"><Timer size={15} /></span>
          <span className="metric-label">Total latency</span>
          <span className="metric-value mono">{formatLatency(trace.latency_ms)}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Gauge size={15} /></span>
          <span className="metric-label">First token</span>
          <span className="metric-value mono">{formatLatency(trace.first_token_ms)}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Cpu size={15} /></span>
          <span className="metric-label">Tokens</span>
          <span className="metric-value mono">{formatTokens(trace.total_tokens)}</span>
          <span className="metric-sub mono">
            {formatNumber(trace.prompt_tokens)} in · {formatNumber(trace.completion_tokens)} out
          </span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Server size={15} /></span>
          <span className="metric-label">Cost</span>
          <span className="metric-value mono">{formatCost(trace.cost_usd)}</span>
        </div>
        <div className="metric-tile">
          <span className="metric-icon"><Clock size={15} /></span>
          <span className="metric-label">HTTP</span>
          <span className="metric-value mono">{trace.http_status ?? "—"}</span>
        </div>
      </section>

      <div className="trace-layout">
        <div className="card trace-main">
          <div className="tabs">
            <button className={tab === "conversation" ? "active" : ""} onClick={() => setTab("conversation")}>
              <MessageSquare size={14} /> Conversation
            </button>
            <button className={tab === "response" ? "active" : ""} onClick={() => setTab("response")}>
              <TerminalSquare size={14} /> Response
            </button>
            <button className={tab === "raw" ? "active" : ""} onClick={() => setTab("raw")}>
              <Braces size={14} /> Raw JSON
            </button>
          </div>

          {tab === "conversation" && (
            <div className="tab-body">
              {messages.length ? (
                <div className="message-list">
                  {messages.map((message, index) => (
                    <div className={`message ${roleTone(message.role)}`} key={`${message.role}-${index}`}>
                      <div className="message-head">
                        <span className="message-role">{message.role}</span>
                        {message.tool_calls?.length ? (
                          <Badge tone="violet">{message.tool_calls.length} tool calls</Badge>
                        ) : null}
                      </div>
                      {contentText(message.content) && (
                        <div className="message-content">{contentText(message.content)}</div>
                      )}
                      {message.tool_calls?.map((call, callIndex) => (
                        <div className="tool-call" key={`${call.id ?? callIndex}`}>
                          <span className="tool-call-name">{call.function?.name ?? "tool"}</span>
                          <pre>{call.function?.arguments ?? "{}"}</pre>
                        </div>
                      ))}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="table-empty">No messages recorded</div>
              )}

              <div className="request-meta">
                <div className="request-meta-grid">
                  <div>
                    <span className="muted small">temperature</span>
                    <span className="mono">{String(trace.request_json.temperature ?? "—")}</span>
                  </div>
                  <div>
                    <span className="muted small">max tokens</span>
                    <span className="mono">{String(trace.request_json.max_tokens ?? "—")}</span>
                  </div>
                  <div>
                    <span className="muted small">stream</span>
                    <span className="mono">{String(trace.request_json.stream ?? false)}</span>
                  </div>
                  <div>
                    <span className="muted small">tools</span>
                    <span className="mono">{tools.length}</span>
                  </div>
                </div>
                {tools.length > 0 && (
                  <details className="tools-details">
                    <summary>Tool schema ({tools.length})</summary>
                    <pre>{JSON.stringify(tools, null, 2)}</pre>
                  </details>
                )}
              </div>
            </div>
          )}

          {tab === "response" && (
            <div className="tab-body">
              {trace.error && (
                <div className="error-block">
                  <AlertTriangle size={15} /> {trace.error}
                </div>
              )}
              {trace.response_text ? (
                <div className="response-text">{trace.response_text}</div>
              ) : (
                <div className="table-empty">No text response</div>
              )}
              {responseToolCalls.length > 0 && (
                <>
                  <h3 className="section-title">Tool calls</h3>
                  {responseToolCalls.map((call, index) => (
                    <div className="tool-call" key={index}>
                      <span className="tool-call-name">{call.function?.name ?? "tool"}</span>
                      <pre>{call.function?.arguments ?? "{}"}</pre>
                    </div>
                  ))}
                </>
              )}
            </div>
          )}

          {tab === "raw" && (
            <div className="tab-body">
              <CodeBlock
                title="Request"
                language="json"
                code={JSON.stringify(trace.request_json, null, 2)}
                maxHeight={420}
              />
              <CodeBlock
                title="Response"
                language="json"
                code={JSON.stringify(trace.response_message, null, 2)}
                maxHeight={420}
              />
            </div>
          )}
        </div>

        <aside className="trace-aside">
          <div className="card">
            <div className="card-head">
              <h2>Context</h2>
            </div>
            <dl className="meta-list">
              <div>
                <dt>Requested model</dt>
                <dd className="mono">{trace.requested_model}</dd>
              </div>
              <div>
                <dt>Routed model</dt>
                <dd className="mono">{trace.model}</dd>
              </div>
              <div>
                <dt>Provider</dt>
                <dd>{trace.provider_name}</dd>
              </div>
              <div>
                <dt>Session</dt>
                <dd>
                  {trace.session_id ? (
                    <Link className="mono mini-link" to={`/traces?session_id=${encodeURIComponent(trace.session_id)}`}>
                      {trace.session_id}
                    </Link>
                  ) : (
                    <span className="muted">not set</span>
                  )}
                </dd>
              </div>
              <div>
                <dt>Client</dt>
                <dd className="small muted">{trace.client || "—"}</dd>
              </div>
              <div>
                <dt>Metadata</dt>
                <dd>
                  {Object.keys(trace.metadata).length ? (
                    <pre className="meta-json">{JSON.stringify(trace.metadata, null, 2)}</pre>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </dd>
              </div>
            </dl>
          </div>

          <div className="card">
            <div className="card-head">
              <h2>Linked signals</h2>
              <Badge tone={linkedCount ? "violet" : "muted"}>{linkedCount}</Badge>
            </div>
            {probe_results.length > 0 && (
              <div className="signal-section">
                <div className="signal-title">
                  <ShieldAlert size={14} /> Security probes
                </div>
                {probe_results.map((probe) => (
                  <Link className="signal-row" key={probe.id} to={`/security/${probe.run_id}`}>
                    <VerdictBadge verdict={probe.verdict} />
                    <span>{probe.name}</span>
                    <SeverityBadge severity={probe.severity} />
                  </Link>
                ))}
              </div>
            )}
            {eval_results.length > 0 && (
              <div className="signal-section">
                <div className="signal-title">
                  <FlaskConical size={14} /> Evaluation
                </div>
                {eval_results.map((result) => (
                  <Link className="signal-row" key={result.run_id} to={`/evaluations/${result.run_id}`}>
                    <Badge tone={result.passed ? "success" : "danger"}>
                      {result.passed ? <CheckCircle2 size={11} /> : <AlertTriangle size={11} />}
                      {(result.score * 100).toFixed(0)}%
                    </Badge>
                    <span>{result.case_name}</span>
                    <ArrowUpRight size={13} className="muted" />
                  </Link>
                ))}
              </div>
            )}
            {audit_events.length > 0 && (
              <div className="signal-section">
                <div className="signal-title">
                  <TerminalSquare size={14} /> Sandbox events
                  <span className="muted small">{audit_events.length}</span>
                </div>
                <div className="audit-mini">
                  {audit_events.slice(0, 6).map((event) => (
                    <div className="audit-mini-row" key={event.id}>
                      <span className="mono muted">{event.type}</span>
                      <span className="audit-mini-target">{event.target || "—"}</span>
                      <SeverityBadge severity={event.severity} />
                    </div>
                  ))}
                </div>
                {trace.session_id && (
                  <Link className="tiny-link" to={`/audit/${encodeURIComponent(trace.session_id)}`}>
                    Open session timeline <ArrowUpRight size={12} />
                  </Link>
                )}
              </div>
            )}
            {audit_findings.length > 0 && (
              <div className="signal-section">
                <div className="signal-title">
                  <AlertTriangle size={14} /> Audit findings
                  <span className="muted small">{audit_findings.length}</span>
                </div>
                {audit_findings.slice(0, 4).map((finding) => (
                  <div className="signal-row static" key={finding.id}>
                    <SeverityBadge severity={finding.severity} />
                    <span>{finding.title}</span>
                  </div>
                ))}
              </div>
            )}
            {linkedCount === 0 && (
              <div className="aside-empty">
                No linked evaluation, probe or sandbox signals for this trace.
              </div>
            )}
          </div>
        </aside>
      </div>
    </div>
  );
}