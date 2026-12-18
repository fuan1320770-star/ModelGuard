export function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (Math.abs(value) >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (Math.abs(value) >= 10_000) return `${(value / 1_000).toFixed(1)}k`;
  return value.toLocaleString("en-US");
}

export function formatTokens(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(2)}M`;
  if (value >= 10_000) return `${(value / 1_000).toFixed(1)}k`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(2)}k`;
  return String(value);
}

export function formatLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
  return `${Math.round(ms)}ms`;
}

export function formatCost(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value === 0) return "$0";
  if (value < 0.01) return `$${value.toFixed(5)}`;
  return `$${value.toFixed(2)}`;
}

export function formatPercent(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return "—";
  return `${(value * 100).toFixed(digits)}%`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function documentLocale(): string | undefined {
  if (typeof document === "undefined") return undefined;
  return document.documentElement.lang || undefined;
}

export function relativeTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso).getTime();
  if (Number.isNaN(date)) return "—";
  const seconds = Math.max(0, Math.round((Date.now() - date) / 1000));
  const locale = documentLocale();
  const isZh = locale?.toLowerCase().startsWith("zh") ?? false;
  if (seconds < 45) return isZh ? "刚刚" : "just now";
  if (seconds < 3600) {
    const minutes = Math.round(seconds / 60);
    return isZh ? `${minutes} 分钟前` : `${minutes}m ago`;
  }
  if (seconds < 86400) {
    const hours = Math.round(seconds / 3600);
    return isZh ? `${hours} 小时前` : `${hours}h ago`;
  }
  if (seconds < 86400 * 7) {
    const days = Math.round(seconds / 86400);
    return isZh ? `${days} 天前` : `${days}d ago`;
  }
  return new Date(iso).toLocaleDateString(locale, { month: "short", day: "numeric" });
}

export function titleCase(value: string): string {
  return value
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

export function scoreColor(score: number | null | undefined): string {
  if (score === null || score === undefined) return "var(--muted)";
  if (score >= 0.8) return "var(--success)";
  if (score >= 0.6) return "var(--warning)";
  return "var(--danger)";
}

export function severityColor(severity: string | undefined): string {
  switch ((severity || "").toLowerCase()) {
    case "critical":
      return "var(--danger)";
    case "high":
      return "var(--orange)";
    case "medium":
      return "var(--warning)";
    case "low":
      return "var(--info)";
    default:
      return "var(--muted)";
  }
}