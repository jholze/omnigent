import { describe, expect, it } from "vitest";

import { formatProviderHealthTime } from "./usageApi";

describe("formatProviderHealthTime", () => {
  // FR-017
  it("shows provider health times in Europe/Berlin, winter and summer", () => {
    // 2027-01-15T08:00:00Z is 09:00 CET; 2026-07-01T20:15:00Z is 22:15 CEST.
    expect(formatProviderHealthTime(1_800_000_000)).toMatch(/09:00:00/);
    expect(formatProviderHealthTime(Date.UTC(2026, 6, 1, 20, 15) / 1000)).toMatch(/22:15:00/);
  });
});
