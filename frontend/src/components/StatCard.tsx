import type { LucideIcon } from "lucide-react";
import { ArrowDownRight, ArrowUpRight } from "lucide-react";
import { usePreferences } from "../preferences";

export function StatCard({
  label,
  value,
  delta,
  hint,
  icon: Icon,
  accent = "teal",
  invertDelta = false,
  loading = false,
}: {
  label: string;
  value: string;
  delta?: number | null;
  hint?: string;
  icon?: LucideIcon;
  accent?: "teal" | "violet" | "amber" | "red" | "blue";
  invertDelta?: boolean;
  loading?: boolean;
}) {
  const good = delta === null || delta === undefined ? null : invertDelta ? delta <= 0 : delta >= 0;
  const { t } = usePreferences();
  return (
    <div className={`stat-card accent-${accent} ${loading ? "is-loading" : ""}`}>
      <div className="stat-head">
        <span className="stat-label">{label}</span>
        {Icon && (
          <span className="stat-icon">
            <Icon size={15} />
          </span>
        )}
      </div>
      <div className="stat-value">{loading ? "—" : value}</div>
      <div className="stat-foot">
        {delta !== null && delta !== undefined ? (
          <span className={`delta ${good ? "delta-good" : "delta-bad"}`}>
            {delta >= 0 ? <ArrowUpRight size={13} /> : <ArrowDownRight size={13} />}
            {Math.abs(delta).toFixed(1)}%
          </span>
        ) : (
          <span className="delta delta-flat">{t("no prior data")}</span>
        )}
        {hint && <span className="stat-hint">{hint}</span>}
      </div>
    </div>
  );
}