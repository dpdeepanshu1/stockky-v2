// Invest Guide page helpers (pure, no React: tested by plain node in src/investView.test.mjs).
export type Lang = "en" | "hi";
export type Say = { en: string; hi: string };
export type Tone = "good" | "warn" | "info";
export type Reason = { tone: Tone; en: string; hi: string };
export type Stage = { key: string; label: Say; status: "wait" | "run" | "done" | "fail"; done: number; total: number; percent: number; current: string; eta_s: number | null; took_s: number | null };
export type LogEvent = { ts: number; tone: "info" | "ok" | "warn" | "err"; en: string; hi: string };
export type Activity = {
  running: boolean; job: string; label: Say | null; started: number | null; elapsed_s: number; percent: number; eta_s: number | null; finish_at: number | null;
  stages: Stage[]; error: string; ok: boolean | null; log: LogEvent[]; now: number;
  next_run: { at: string; day: string; in_s: number } | null;
  telegram: { time: string; ok: boolean; note: string } | null;
  fresh: { prices_at: number | null; stocks_ok: number | null; stocks_total: number; ranking_at: number | null; advice_at: number | null };
};

export const pick = (s: Say | string | null | undefined, lang: Lang): string => (s == null ? "" : typeof s === "string" ? s : s[lang] || s.en || s.hi || "");

/** Seconds as "45 s", "3 min 05 s" or "1 h 12 min". */
export function span(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(sec)) return "-";
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
  return `${Math.floor(s / 3600)} h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")} min`;
}

/** Time left, rounded so it does not flicker: under 10 s "a few seconds", under 2 min to 5 s, else to 15 s. */
export function etaText(sec: number | null | undefined, lang: Lang): string {
  if (sec == null || !Number.isFinite(sec)) return lang === "en" ? "working it out" : "andaza ban raha hai";
  if (sec < 10) return lang === "en" ? "a few seconds" : "kuch second";
  const step = sec < 120 ? 5 : 15;
  return `~ ${span(Math.round(sec / step) * step)}`;
}

/** "12:30" in India time from epoch seconds; "-" when unknown. */
export function clock(ts: number | null | undefined): string {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "Asia/Kolkata" });
}

/** "5 min ago" / "3 h ago" / "2 d ago"; "never" when unknown. */
export function ago(ts: number | null | undefined, now: number, lang: Lang): string {
  if (!ts) return lang === "en" ? "never" : "kabhi nahi";
  const d = Math.max(0, now - ts);
  const n = d < 90 ? 0 : d < 5400 ? Math.round(d / 60) : d < 172800 ? Math.round(d / 3600) : Math.round(d / 86400);
  const unit = d < 90 ? "" : d < 5400 ? "min" : d < 172800 ? "h" : "d";
  if (!unit) return lang === "en" ? "just now" : "abhi abhi";
  return lang === "en" ? `${n} ${unit} ago` : `${n} ${unit} pehle`;
}

export function nextRunText(n: Activity["next_run"], lang: Lang): string {
  if (!n) return lang === "en" ? "no scheduled run" : "koi tay run nahi";
  const when = n.in_s < 3600 * 20 ? (lang === "en" ? `in ${span(n.in_s)}` : `${span(n.in_s)} me`) : n.day;
  return `${n.at} IST (${when})`;
}

export type BannerKind = "run" | "ok" | "err" | "idle";
/** One line for the top of the panel: what the service is doing, or how the last run ended. */
export function banner(a: Activity | null | undefined): { kind: BannerKind; title: Say } {
  if (!a) return { kind: "idle", title: { en: "Waiting for the service", hi: "Service ka intezaar" } };
  if (a.running) return { kind: "run", title: { en: "Running now", hi: "Abhi chal raha hai" } };
  if (a.job && a.ok === false) return { kind: "err", title: { en: "Last run failed", hi: "Pichla run fail hua" } };
  if (a.job && a.error) return { kind: "err", title: { en: "Finished with a problem", hi: "Problem ke saath poora hua" } };
  if (a.job) return { kind: "ok", title: { en: "Last run finished", hi: "Pichla run poora hua" } };
  return { kind: "idle", title: { en: "Nothing running", hi: "Abhi kuch nahi chal raha" } };
}

/** Symbol of the mark that goes before a stage / log line, so a state is never colour-only. */
export const toneMark = (tone: LogEvent["tone"] | Stage["status"] | Tone): string =>
  ({ ok: "✓", done: "✓", good: "✓", err: "✕", fail: "✕", warn: "⚠", run: "◔", wait: "○", info: "•" } as Record<string, string>)[tone] || "•";

/** Milliseconds until the next poll: fast while a job runs, slow when idle, slower still on a hidden tab. */
export function pollDelay(a: Activity | null | undefined, hidden: boolean): number {
  const base = a?.running ? 1500 : 15000;
  return hidden ? Math.max(base, 30000) : base;
}

/** The page reloads its numbers when a job has just finished. */
export function needsReload(prev: Activity | null | undefined, next: Activity | null | undefined): boolean {
  return !!prev?.running && !!next && !next.running;
}

export const rupees = (n: number | null | undefined): string => (n == null || !Number.isFinite(n) ? "-" : `₹${Math.round(n).toLocaleString("en-IN")}`);

/** Why a call failed, from the HTTP status: the old single "no answer" message hid whether nginx, the container or the login was at fault. */
export function failureKind(status: number): "network" | "route" | "down" | "login" | "server" {
  if (status === 0) return "network";
  if (status === 404 || status === 405) return "route";
  if (status === 502 || status === 503 || status === 504) return "down";
  if (status === 401 || status === 403) return "login";
  return "server";
}

/** Reasons as shown on a card: good ones first, at most `max`, in the chosen language. */
export function reasonLines(rs: Reason[] | undefined, lang: Lang, max = 99): { tone: Tone; text: string }[] {
  const order: Record<Tone, number> = { good: 0, warn: 1, info: 2 };
  return [...(rs || [])].sort((a, b) => order[a.tone] - order[b.tone]).slice(0, max).map((r) => ({ tone: r.tone, text: r[lang] || r.en || r.hi }));
}

/** Count of good / warn reasons, for the one-line summary on a closed card. */
export function reasonCounts(rs: Reason[] | undefined): { good: number; warn: number } {
  const r = rs || [];
  return { good: r.filter((x) => x.tone === "good").length, warn: r.filter((x) => x.tone === "warn").length };
}
