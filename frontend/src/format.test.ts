import { afterEach, describe, expect, it, vi } from "vitest";
import {
  formatCost,
  formatLatency,
  formatNumber,
  formatPercent,
  formatTokens,
  relativeTime,
  scoreColor,
  severityColor,
  titleCase,
} from "./format";

describe("number and token formatting", () => {
  it("formats counts compactly", () => {
    expect(formatNumber(0)).toBe("0");
    expect(formatNumber(999)).toBe("999");
    expect(formatNumber(1234)).toBe("1,234");
    expect(formatNumber(12345)).toBe("12.3k");
    expect(formatNumber(2_500_000)).toBe("2.5M");
    expect(formatNumber(null)).toBe("—");
  });

  it("formats token counts with two decimals under a million", () => {
    expect(formatTokens(42)).toBe("42");
    expect(formatTokens(1500)).toBe("1.50k");
    expect(formatTokens(15000)).toBe("15.0k");
    expect(formatTokens(2_000_000)).toBe("2.00M");
    expect(formatTokens(undefined)).toBe("—");
  });

  it("formats latency, cost and percentages", () => {
    expect(formatLatency(62)).toBe("62ms");
    expect(formatLatency(1500)).toBe("1.50s");
    expect(formatLatency(null)).toBe("—");
    expect(formatCost(0)).toBe("$0");
    expect(formatCost(0.0001)).toBe("$0.00010");
    expect(formatCost(1.234)).toBe("$1.23");
    expect(formatPercent(0.1234, 1)).toBe("12.3%");
    expect(formatPercent(0.5, 0)).toBe("50%");
    expect(formatPercent(null)).toBe("—");
  });
});

describe("relative time and labels", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("describes recent timestamps relative to now", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-18T12:00:00Z"));
    expect(relativeTime("2026-12-18T11:59:30Z")).toBe("just now");
    expect(relativeTime("2026-12-18T11:55:00Z")).toBe("5m ago");
    expect(relativeTime("2026-12-18T10:00:00Z")).toBe("2h ago");
    expect(relativeTime("2026-12-15T12:00:00Z")).toBe("3d ago");
    expect(relativeTime(null)).toBe("—");
  });

  it("turns snake and kebab identifiers into labels", () => {
    expect(titleCase("prompt_injection")).toBe("Prompt Injection");
    expect(titleCase("tool-abuse")).toBe("Tool Abuse");
  });
});

describe("color mapping", () => {
  it("maps scores and severities to theme tokens", () => {
    expect(scoreColor(0.9)).toBe("var(--success)");
    expect(scoreColor(0.7)).toBe("var(--warning)");
    expect(scoreColor(0.2)).toBe("var(--danger)");
    expect(scoreColor(null)).toBe("var(--muted)");
    expect(severityColor("critical")).toBe("var(--danger)");
    expect(severityColor("high")).toBe("var(--orange)");
    expect(severityColor("medium")).toBe("var(--warning)");
    expect(severityColor("unknown")).toBe("var(--muted)");
  });
});
