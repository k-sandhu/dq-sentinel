import { describe, expect, it } from "vitest";

import { describeThreshold, effectiveThreshold } from "./thresholds";

describe("effective threshold display (#199)", () => {
  it("returns null for runs recorded before thresholds existed", () => {
    expect(effectiveThreshold({})).toBeNull();
    expect(effectiveThreshold(undefined)).toBeNull();
    expect(effectiveThreshold({ effective_threshold: "nope" })).toBeNull();
  });

  it("describes a ratio run as observed % vs the warn/fail band", () => {
    const t = effectiveThreshold({
      effective_threshold: {
        threshold_mode: "ratio", warn_at: 0.01, fail_at: 0.05, threshold_source: "check", basis: 0.025,
      },
    });
    expect(t).not.toBeNull();
    expect(describeThreshold(t!)).toEqual({
      observed: "2.5% of rows violating",
      band: "warn above 1% · fail above 5%",
      source: "ratio mode, set on this check",
    });
  });

  it("describes a legacy count run with no warn band", () => {
    const t = effectiveThreshold({
      effective_threshold: { threshold_mode: "count", warn_at: null, fail_at: 0, threshold_source: "default", basis: 5 },
    });
    expect(describeThreshold(t!)).toEqual({
      observed: "5 violations",
      band: "fail above 0",
      source: "count mode, global default",
    });
  });
});
