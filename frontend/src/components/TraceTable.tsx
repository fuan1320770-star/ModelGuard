import { Link } from "react-router-dom";
import type { TraceSummary } from "../types";
import { formatLatency, formatTokens, relativeTime } from "../format";
import { usePreferences } from "../preferences";
import { SourceBadge, StatusBadge } from "./Badge";

export function TraceTable({
  items,
  showSession = false,
  showUser = false,
  emptyLabel = "No traces yet",
  onSelectTrace,
  onSelectSession,
  onSelectUser,
}: {
  items: TraceSummary[];
  showSession?: boolean;
  showUser?: boolean;
  emptyLabel?: string;
  onSelectTrace?: (trace: TraceSummary) => void;
  onSelectSession?: (sessionId: string, userId?: string | null) => void;
  onSelectUser?: (userId: string) => void;
}) {
  const { t } = usePreferences();
  if (!items.length) {
    return <div className="table-empty">{emptyLabel}</div>;
  }
  const maxLatency = Math.max(100, ...items.map((item) => item.latency_ms ?? 0));

  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th>{t("Trace & prompt")}</th>
            {showUser && <th>{t("User")}</th>}
            <th>{t("Model")}</th>
            <th>{t("Source")}</th>
            {showSession && <th>{t("Session")}</th>}
            <th className="num">{t("Tokens")}</th>
            <th className="num">{t("Latency")}</th>
            <th>{t("Status")}</th>
            <th className="num">{t("When")}</th>
          </tr>
        </thead>
        <tbody>
          {items.map((trace) => {
            const latencyPct = trace.latency_ms ? Math.min(100, Math.round((trace.latency_ms / maxLatency) * 100)) : 0;
            const resolvedUser = trace.user_id || trace.api_key_name || null;
            return (
              <tr
                key={trace.id}
                className={onSelectTrace ? "row-clickable" : undefined}
                onClick={onSelectTrace ? () => onSelectTrace(trace) : undefined}
              >
                <td className="trace-preview-cell">
                  <div className="trace-id-line">
                    <Link
                      to={`/traces/${trace.id}`}
                      className="mono id-link"
                      title={trace.id}
                      onClick={(event) => event.stopPropagation()}
                    >
                      {trace.id}
                    </Link>
                    {trace.tool_call_count > 0 && (
                      <span
                        className="inline-note"
                        title={t("{count} tool calls", { count: trace.tool_call_count })}
                      >
                        {t("{count} tool", { count: trace.tool_call_count })}
                      </span>
                    )}
                  </div>
                  {(trace.input_preview || trace.preview) && (
                    <div className="trace-snippet" title={trace.input_preview || trace.preview}>
                      {trace.input_preview || trace.preview}
                    </div>
                  )}
                </td>
                {showUser && (
                  <td>
                    {resolvedUser ? (
                      onSelectUser ? (
                        <button
                          type="button"
                          className="chip-link mono"
                          onClick={(event) => {
                            event.stopPropagation();
                            onSelectUser(resolvedUser);
                          }}
                        >
                          {resolvedUser}
                        </button>
                      ) : (
                        <span className="mono small">{resolvedUser}</span>
                      )
                    ) : (
                      <span className="muted small">—</span>
                    )}
                  </td>
                )}
                <td>
                  <span className="model-cell">{trace.model}</span>
                  <span className="sub-cell">{trace.provider_name ?? "—"}</span>
                </td>
                <td>
                  <SourceBadge source={trace.source} />
                </td>
                {showSession && (
                  <td>
                    {trace.session_id ? (
                      onSelectSession ? (
                        <button
                          type="button"
                          className="chip-link mono"
                          onClick={(event) => {
                            event.stopPropagation();
                            onSelectSession(trace.session_id!, resolvedUser);
                          }}
                        >
                          {trace.session_id}
                        </button>
                      ) : (
                        <Link
                          className="mono mini-link"
                          to={`/traces?session_id=${encodeURIComponent(trace.session_id)}`}
                          onClick={(event) => event.stopPropagation()}
                        >
                          {trace.session_id}
                        </Link>
                      )
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                )}
                <td className="num mono">{formatTokens(trace.total_tokens)}</td>
                <td className="num mono">
                  <div className="latency-cell">
                    <span>{formatLatency(trace.latency_ms)}</span>
                    {trace.latency_ms !== null && (
                      <span className="latency-bar-track">
                        <span className="latency-bar-fill" style={{ width: `${Math.max(8, latencyPct)}%` }} />
                      </span>
                    )}
                  </div>
                </td>
                <td>
                  <StatusBadge status={trace.status} />
                </td>
                <td className="num muted nowrap">{relativeTime(trace.created_at)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
