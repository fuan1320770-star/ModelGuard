import { useState } from "react";
import type { SeriesPoint } from "../types";
import { formatNumber } from "../format";
import { usePreferences } from "../preferences";

const W = 760;
const H = 240;
const PAD = { left: 10, right: 10, top: 16, bottom: 28 };

function buildPath(points: Array<[number, number]>, close: boolean): string {
  if (points.length === 0) return "";
  let d = `M ${points[0][0]} ${points[0][1]}`;
  for (let i = 1; i < points.length; i += 1) {
    const [x, y] = points[i];
    const [px, py] = points[i - 1];
    const cx = (px + x) / 2;
    d += ` C ${cx} ${py}, ${cx} ${y}, ${x} ${y}`;
  }
  if (close) {
    d += ` L ${points[points.length - 1][0]} ${H - PAD.bottom} L ${points[0][0]} ${H - PAD.bottom} Z`;
  }
  return d;
}

function bucketLabel(iso: string, granularity: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const locale = typeof document !== "undefined" ? document.documentElement.lang || undefined : undefined;
  if (granularity === "day") {
    return date.toLocaleDateString(locale, { month: "short", day: "numeric" });
  }
  return date.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" });
}

export function TrafficChart({
  data,
  granularity,
}: {
  data: SeriesPoint[];
  granularity: string;
}) {
  const { t } = usePreferences();
  const [hover, setHover] = useState<number | null>(null);
  if (!data.length) return <div className="chart-empty">{t("No traffic yet")}</div>;

  const max = Math.max(1, ...data.map((point) => point.requests));
  const innerW = W - PAD.left - PAD.right;
  const innerH = H - PAD.top - PAD.bottom;
  const step = data.length > 1 ? innerW / (data.length - 1) : innerW;
  const x = (index: number) => PAD.left + index * step;
  const y = (value: number) => H - PAD.bottom - (value / max) * innerH;

  const requests = data.map((point, index) => [x(index), y(point.requests)] as [number, number]);
  const errors = data.map((point, index) => [x(index), y(point.errors)] as [number, number]);
  const labelEvery = Math.max(1, Math.ceil(data.length / 6));
  const hovered = hover !== null ? data[hover] : null;

  return (
    <div className="chart-wrap">
      <div className="chart-legend">
        <span className="legend-item">
          <span className="legend-swatch swatch-teal" /> {t("Requests")}
        </span>
        <span className="legend-item">
          <span className="legend-swatch swatch-amber" /> {t("Errors")}
        </span>
      </div>
      <div className="chart-canvas">
        <svg viewBox={`0 0 ${W} ${H}`} className="traffic-chart" role="img" aria-label={t("Model traffic chart")}>
          <defs>
            <linearGradient id="areaFill" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#5eead4" stopOpacity="0.28" />
              <stop offset="100%" stopColor="#5eead4" stopOpacity="0" />
            </linearGradient>
            <linearGradient id="areaFillError" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#fbbf24" stopOpacity="0.2" />
              <stop offset="100%" stopColor="#fbbf24" stopOpacity="0" />
            </linearGradient>
          </defs>

          {[0, 0.25, 0.5, 0.75, 1].map((ratio) => {
            const yy = PAD.top + innerH * ratio;
            return (
              <g key={ratio}>
                <line x1={PAD.left} x2={W - PAD.right} y1={yy} y2={yy} className="chart-grid" />
                <text x={W - PAD.right} y={yy - 5} textAnchor="end" className="chart-axis">
                  {formatNumber(Math.round(max * (1 - ratio)))}
                </text>
              </g>
            );
          })}

          <path d={buildPath(requests, true)} fill="url(#areaFill)" />
          <path d={buildPath(errors, true)} fill="url(#areaFillError)" />
          <path d={buildPath(requests, false)} className="chart-line chart-line-teal" />
          <path d={buildPath(errors, false)} className="chart-line chart-line-amber" />

          {data.map((point, index) => (
            <g key={point.t}>
              <rect
                x={x(index) - step / 2}
                y={PAD.top}
                width={Math.max(step, 4)}
                height={innerH}
                fill="transparent"
                onMouseEnter={() => setHover(index)}
                onMouseLeave={() => setHover(null)}
              />
              {hover === index && (
                <line x1={x(index)} x2={x(index)} y1={PAD.top} y2={H - PAD.bottom} className="chart-cursor" />
              )}
            </g>
          ))}

          {data.map((point, index) =>
            index % labelEvery === 0 ? (
              <text
                key={`label-${point.t}`}
                x={x(index)}
                y={H - 8}
                textAnchor={index === 0 ? "start" : index === data.length - 1 ? "end" : "middle"}
                className="chart-axis"
              >
                {bucketLabel(point.t, granularity)}
              </text>
            ) : null,
          )}

          {hover !== null && (
            <>
              <circle cx={x(hover)} cy={y(data[hover].requests)} r={4} className="chart-dot-teal" />
              <circle cx={x(hover)} cy={y(data[hover].errors)} r={3} className="chart-dot-amber" />
            </>
          )}
        </svg>

        {hovered && hover !== null && (
          <div
            className="chart-tooltip"
            style={{ left: `${(x(hover) / W) * 100}%` }}
          >
            <div className="chart-tooltip-time">{bucketLabel(hovered.t, granularity)}</div>
            <div className="chart-tooltip-row">
              <span className="legend-swatch swatch-teal" /> {t("{count} requests", { count: hovered.requests })}
            </div>
            <div className="chart-tooltip-row">
              <span className="legend-swatch swatch-amber" /> {t("{count} errors", { count: hovered.errors })}
            </div>
            <div className="chart-tooltip-muted">
              {t("{tokens} tokens", { tokens: formatNumber(hovered.tokens) })}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}