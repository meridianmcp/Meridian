// Decides whether a dashboard poll may make a request to the server.
//
// Each poll is database work. A hosted database sleeps only after 10 quiet minutes, so a
// tab that nobody is looking at must make no requests at all. A tab counts as live only
// while it is visible AND someone has used it within the idle window. A tab left open on a
// screen that nobody touches goes quiet once the window passes.

export const DASHBOARD_IDLE_MS = 5 * 60 * 1000;

export function isDashboardLive(
  visibility: string,
  lastActivityAt: number,
  now: number,
  idleMs: number = DASHBOARD_IDLE_MS,
): boolean {
  return visibility === "visible" && now - lastActivityAt < idleMs;
}
