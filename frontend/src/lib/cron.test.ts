import { describe, expect, it } from "vitest";
import { describeCron, fmtUtcRun, nextCronRuns, validateCron } from "./cron";
import { describeSchedule } from "./format";

describe("validateCron — parity with the backend's croniter.is_valid", () => {
  // Every row below was checked against croniter in the backend venv: the
  // client must accept everything croniter accepts (no stricter).
  it.each([
    "0 6 * * *", "*/15 * * * *", "0-59/15 * * * *", "0/15 * * * *", "1,2,3 * * * *",
    "0 0 * * 7", "0 6 * * mon", "0 6 * jan *", "0 6 * * MON-FRI", "0 0 * * sun,sat",
    "5-1 * * * *", "*/61 * * * *", "0 */24 * * *", "00 06 * * *", " 0 6 * * * ",
    "0  6 * * *", "0 0 30 2 *", "0 0 L * *", "0 0 * * 5#2", "0 6 ? * *", "0 6 1W * *",
    "0 6 * * * *", "0 6 * * * * 2026", "@daily", "@hourly", "@midnight", "@weekly",
  ])("accepts %j", (expr) => {
    expect(validateCron(expr)).toBeNull();
  });

  it.each([
    ["", /Enter a cron expression/],
    ["0 6 * *", /Expected 5 fields.*got 4/],
    ["0 6 * * * * * *", /got 8/],
    ["61 * * * *", /minutes: 61 is out of range/],
    ["0 24 * * *", /hours: 24 is out of range/],
    ["0 0 0 * *", /day of month: 0 is out of range/],
    ["0 0 32 * *", /day of month: 32/],
    ["0 0 * 13 *", /month: 13/],
    ["0 0 * * 8", /day of week: 8/],
    ["*/0 * * * *", /step must be at least 1/],
    ["a * * * *", /minutes: "a" is not a number/],
    ["-1 * * * *", /not a valid range/],
    ["1, 2 * * * *", /empty list item|Expected 5 fields/],
    ["@reboot", /Unknown shortcut/],
  ])("rejects %j", (expr, msg) => {
    expect(validateCron(expr)).toMatch(msg);
  });
});

describe("describeCron", () => {
  it.each([
    ["0 * * * *", "Every hour at :00"],
    ["0 6 * * *", "At 06:00 UTC every day"],
    ["0 6 * * 1", "At 06:00 UTC on Monday"],
    ["30 8 * * 1-5", "At 08:30 UTC on weekdays"],
    ["*/15 * * * *", "Every 15 minutes"],
    ["0 */6 * * *", "Every 6 hours at :00 UTC"],
    ["0 6 1 * *", "At 06:00 UTC on day 1 of every month"],
    ["@daily", "At 00:00 UTC every day"],
  ])("%j → %j", (expr, want) => {
    expect(describeCron(expr)).toBe(want);
  });

  it.each(["0 0 L * *", "0 6 * * * *", "*/7 * * * *", "0 6 1 1 *", "5-1 * * * *", "0 6 1 * 1"])(
    "exotic-but-valid %j falls back to the verbatim expression",
    (expr) => {
      expect(describeCron(expr)).toBe(`cron ${expr}`);
    },
  );

  it("describeSchedule routes cron through describeCron", () => {
    expect(describeSchedule("cron", "0 6 * * *")).toBe("At 06:00 UTC every day");
    expect(describeSchedule("cron", "0 0 L * *")).toBe("cron 0 0 L * *");
  });
});

describe("nextCronRuns (UTC)", () => {
  const from = new Date("2026-12-10T11:07:30Z"); // a Thursday

  it("computes the next daily runs", () => {
    expect(nextCronRuns("0 6 * * *", 2, from)?.map((d) => d.toISOString())).toEqual([
      "2026-12-11T06:00:00.000Z",
      "2026-12-12T06:00:00.000Z",
    ]);
  });

  it("computes weekly and step schedules", () => {
    expect(nextCronRuns("0 6 * * 1", 1, from)?.[0].toISOString()).toBe("2026-12-14T06:00:00.000Z");
    expect(nextCronRuns("*/15 * * * *", 2, from)?.map((d) => d.toISOString())).toEqual([
      "2026-12-10T11:15:00.000Z",
      "2026-12-10T11:30:00.000Z",
    ]);
  });

  it("ORs day-of-month and day-of-week when both are restricted (croniter semantics)", () => {
    // croniter('0 0 13 * 5', 2026-12-10 11:00) -> Fri 11, Sun 13, Fri 18
    expect(nextCronRuns("0 0 13 * 5", 3, from)?.map((d) => d.getUTCDate())).toEqual([11, 13, 18]);
  });

  it("returns [] for a valid expression that never fires, null for unmodelled syntax", () => {
    expect(nextCronRuns("0 0 30 2 *", 3, from)).toEqual([]);
    expect(nextCronRuns("0 0 L * *", 3, from)).toBeNull();
    expect(nextCronRuns("nope", 3, from)).toBeNull();
  });

  it("formats run times with an explicit UTC label", () => {
    expect(fmtUtcRun(new Date("2026-12-11T06:00:00Z"))).toBe("Fri 11 Dec 2026 06:00 UTC");
  });
});
