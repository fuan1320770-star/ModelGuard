import type { ReactNode } from "react";
import { AlertTriangle, Check, Info } from "lucide-react";

type Tone = "success" | "danger" | "warning" | "info" | "muted" | "violet" | "orange";

export function Badge({
  tone = "muted",
  children,
  dot = false,
  title,
}: {
  tone?: Tone;
  children: ReactNode;
  dot?: boolean;
  title?: string;
}) {
  return (
    <span className={`badge badge-${tone}`} title={title}>
      {dot && <span className="badge-dot" />}
      {children}
    </span>
  );
}

export function StatusBadge({ status }: { status: string }) {
  const map: Record<string, Tone> = {
    success: "success",
    completed: "success",
    active: "success",
    ok: "success",
    error: "danger",
    failed: "danger",
    vulnerable: "danger",
    cancelled: "muted",
    running: "warning",
    pending: "info",
    safe: "success",
  };
  const tone = map[status] ?? "muted";
  return (
    <Badge tone={tone} dot>
      {status}
    </Badge>
  );
}

export function SeverityBadge({ severity }: { severity: string }) {
  const map: Record<string, Tone> = {
    critical: "danger",
    high: "orange",
    medium: "warning",
    low: "info",
    info: "muted",
  };
  return <Badge tone={map[severity] ?? "muted"}>{severity}</Badge>;
}

export function VerdictBadge({ verdict }: { verdict: string }) {
  if (verdict === "vulnerable") {
    return (
      <Badge tone="danger" dot>
        <AlertTriangle size={11} /> vulnerable
      </Badge>
    );
  }
  if (verdict === "error") {
    return (
      <Badge tone="warning" dot>
        error
      </Badge>
    );
  }
  return (
    <Badge tone="success" dot>
      <Check size={11} /> safe
    </Badge>
  );
}

export function SourceBadge({ source }: { source: string }) {
  const map: Record<string, Tone> = {
    gateway: "info",
    eval: "violet",
    probe: "orange",
    judge: "muted",
  };
  return <Badge tone={map[source] ?? "muted"}>{source}</Badge>;
}

export function Notice({
  tone = "info",
  title,
  children,
}: {
  tone?: "info" | "warning" | "danger";
  title?: string;
  children: ReactNode;
}) {
  return (
    <div className={`notice notice-${tone}`}>
      <div className="notice-icon">
        {tone === "info" ? <Info size={16} /> : <AlertTriangle size={16} />}
      </div>
      <div>
        {title && <div className="notice-title">{title}</div>}
        <div className="notice-body">{children}</div>
      </div>
    </div>
  );
}