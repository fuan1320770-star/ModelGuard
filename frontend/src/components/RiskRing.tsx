import { usePreferences } from "../preferences";

export function RiskRing({
  score,
  size = 128,
  label,
  caption,
}: {
  score: number;
  size?: number;
  label?: string;
  caption?: string;
}) {
  const { t } = usePreferences();
  const labelText = label ?? t("Risk score");
  const clamped = Math.max(0, Math.min(100, score));
  const stroke = Math.max(7, size * 0.075);
  const radius = (size - stroke) / 2;
  const circumference = 2 * Math.PI * radius;
  const offset = circumference * (1 - clamped / 100);
  const color = clamped >= 60 ? "#f87171" : clamped >= 30 ? "#fbbf24" : "#34d399";

  return (
    <div className="risk-ring" style={{ width: size }}>
      <div className="risk-ring-svg" style={{ width: size, height: size }}>
        <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`}>
          <circle
            cx={size / 2}
            cy={size / 2}
            r={radius}
            fill="none"
            stroke="rgba(148,163,184,0.14)"
            strokeWidth={stroke}
          />
          <circle
            cx={size / 2}
            cy={size / 2}
            r={radius}
            fill="none"
            stroke={color}
            strokeWidth={stroke}
            strokeLinecap="round"
            strokeDasharray={circumference}
            strokeDashoffset={offset}
            transform={`rotate(-90 ${size / 2} ${size / 2})`}
            style={{ transition: "stroke-dashoffset 700ms ease", filter: `drop-shadow(0 0 8px ${color}55)` }}
          />
        </svg>
        <div className="risk-ring-center">
          <span className="risk-value" style={{ color }}>
            {Math.round(clamped)}
          </span>
          <span className="risk-max">/ 100</span>
        </div>
      </div>
      <div className="risk-label">{labelText}</div>
      {caption && <div className="risk-caption">{caption}</div>}
    </div>
  );
}