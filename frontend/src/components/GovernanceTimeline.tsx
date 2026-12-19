import { Badge, SeverityBadge } from "./Badge";
import { formatTime } from "../format";
import { usePreferences } from "../preferences";
import type { TimelineItem } from "../types";

type Tone = "success" | "danger" | "warning" | "info" | "muted" | "violet" | "orange";

const RISK_TONES: Record<string, Tone> = {
  safe: "success",
  blocked: "violet",
  approved_executed: "success",
  approved_failed: "warning",
  runtime_detected: "danger",
  policy_bypassed: "danger",
  execution_unverified: "warning",
};

export function RiskStatusBadge({ status }: { status: string }) {
  const { t } = usePreferences();
  return (
    <Badge tone={RISK_TONES[status] ?? "muted"} dot>
      {t(status)}
    </Badge>
  );
}

function kindTone(kind: string, severity: string): Tone {
  if (kind === "risk_conclusion") {
    return severity === "danger" ? "danger" : "info";
  }
  const map: Record<string, Tone> = {
    model_request: "info",
    model_intent: "violet",
    tool_decision: "info",
    tool_approval: "warning",
    tool_execution: "info",
    runtime_event: "orange",
    sandbox_snapshot: "info",
    kill_switch: "danger",
    session_lock: "danger",
  };
  return map[kind] ?? "muted";
}

export function GovernanceTimeline({ items }: { items: TimelineItem[] }) {
  const { t } = usePreferences();
  if (!items.length) {
    return <div className="table-empty">{t("No timeline events recorded")}</div>;
  }
  return (
    <div className="timeline">
      {items.map((item) => (
        <div className={`timeline-item sev-${item.severity}`} key={item.id}>
          <span className="timeline-dot" />
          <div className="timeline-content">
            <div className="timeline-head">
              <span className="mono timeline-time">{item.ts ? formatTime(item.ts) : "—"}</span>
              <Badge tone={kindTone(item.kind, item.severity)}>{t(item.kind)}</Badge>
              <strong>{t(item.title)}</strong>
              <span className="timeline-spacer" />
              <SeverityBadge severity={item.severity} />
            </div>
            {item.summary && <div className="timeline-target">{item.summary}</div>}
            {Object.keys(item.detail || {}).length > 0 && (
              <details className="timeline-detail">
                <summary>{t("details")}</summary>
                <pre>{JSON.stringify(item.detail, null, 2)}</pre>
              </details>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}
