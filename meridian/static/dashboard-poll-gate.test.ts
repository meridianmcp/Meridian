import { describe, expect, it } from "vitest";
import { DASHBOARD_IDLE_MS, isDashboardLive } from "./dashboard-poll-gate";

const T = 1_000_000_000_000;

describe("isDashboardLive", () => {
  it("is false for a hidden tab, however recently it was used", () => {
    expect(isDashboardLive("hidden", T, T)).toBe(false);
  });

  it("is true for a visible tab used just now", () => {
    expect(isDashboardLive("visible", T, T)).toBe(true);
  });

  it("is true just inside the idle window", () => {
    expect(isDashboardLive("visible", T, T + DASHBOARD_IDLE_MS - 1)).toBe(true);
  });

  it("is false once the window has passed with nobody using the tab", () => {
    expect(isDashboardLive("visible", T, T + DASHBOARD_IDLE_MS)).toBe(false);
    expect(isDashboardLive("visible", T, T + 60 * 60 * 1000)).toBe(false);
  });

  it("honours a custom window", () => {
    expect(isDashboardLive("visible", T, T + 2000, 1000)).toBe(false);
    expect(isDashboardLive("visible", T, T + 500, 1000)).toBe(true);
  });
});
