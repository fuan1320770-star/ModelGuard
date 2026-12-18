import { scoreColor } from "../format";

export function ScoreBar({
  value,
  max = 1,
  label,
  height = 6,
}: {
  value: number;
  max?: number;
  label?: string;
  height?: number;
}) {
  const ratio = max > 0 ? Math.max(0, Math.min(1, value / max)) : 0;
  const color = scoreColor(ratio);
  return (
    <div className="score-bar-wrap">
      <div className="score-bar-track" style={{ height }}>
        <span className="score-bar-fill" style={{ width: `${ratio * 100}%`, background: color }} />
      </div>
      {label !== undefined && (
        <span className="score-bar-label mono" style={{ color }}>
          {label}
        </span>
      )}
    </div>
  );
}