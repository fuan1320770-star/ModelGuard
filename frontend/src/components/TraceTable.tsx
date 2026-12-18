import { Link } from "react-router-dom";
import type { TraceSummary } from "../types";
import { formatLatency, formatTokens, relativeTime } from "../format";
import { usePreferences } from "../preferences";
import { SourceBadge, StatusBadge } from "./Badge";

export function TraceTable({
  items,
  showSession = false,
  emptyLabel = "No traces yet",
}: {
  items: TraceSummary[];
  showSession?: boolean;
  emptyLabel?: string;
}) {
  const { t } = usePreferences();
  if (!items.length) {
    return <div className="table-empty">{emptyLabel}</div>;
  }
  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th>{t("Trace")}</th>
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
          {items.map((trace) => (
            <tr key={trace.id}>
              <td>
                <Link to={`/traces/${trace.id}`} className="mono id-link" title={trace.id}>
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
              </td>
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
                    <Link className="mono mini-link" to={`/traces?session_id=${encodeURIComponent(trace.session_id)}`}>
                      {trace.session_id}
                    </Link>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </td>
              )}
              <td className="num mono">{formatTokens(trace.total_tokens)}</td>
              <td className="num mono">{formatLatency(trace.latency_ms)}</td>
              <td>
                <StatusBadge status={trace.status} />
              </td>
              <td className="num muted nowrap">{relativeTime(trace.created_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}