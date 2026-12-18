import { Link } from "react-router-dom";
import type { TraceSummary } from "../types";
import { formatLatency, formatTokens, relativeTime } from "../format";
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
  if (!items.length) {
    return <div className="table-empty">{emptyLabel}</div>;
  }
  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th>Trace</th>
            <th>Model</th>
            <th>Source</th>
            {showSession && <th>Session</th>}
            <th className="num">Tokens</th>
            <th className="num">Latency</th>
            <th>Status</th>
            <th className="num">When</th>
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
                  <span className="inline-note" title={`${trace.tool_call_count} tool calls`}>
                    {trace.tool_call_count} tool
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