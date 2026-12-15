// Run: node --experimental-strip-types src/investView.test.mjs
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { span, etaText, ago, clock, nextRunText, banner, toneMark, pollDelay, needsReload, failureKind, reasonLines, reasonCounts, rupees, pick } from "./components/invest/investView.ts";
import { makeT, RAW_TEXT, TEXT_KEYS } from "./components/invest/investText.ts";
let n = 0; const test = (name, f) => { f(); n++; console.log("ok -", name); };
const rd = (f) => readFileSync(new URL(f, import.meta.url), "utf8");

test("span reads as seconds, minutes or hours", () => {
  assert.equal(span(45), "45 s"); assert.equal(span(185), "3 min 05 s"); assert.equal(span(4320), "1 h 12 min");
  assert.equal(span(null), "-"); assert.equal(span(Number.NaN), "-"); assert.equal(span(-4), "0 s");
});
test("time left is rounded so it does not flicker, and is never invented", () => {
  assert.equal(etaText(3, "en"), "a few seconds"); assert.equal(etaText(3, "hi"), "kuch second");
  assert.equal(etaText(83, "en"), "~ 1 min 25 s"); assert.equal(etaText(86, "en"), "~ 1 min 25 s");
  assert.equal(etaText(400, "en"), "~ 6 min 45 s");
  assert.equal(etaText(null, "en"), "working it out"); assert.equal(etaText(undefined, "hi"), "andaza ban raha hai");
});
test("ago and clock handle unknown, recent and old times in both languages", () => {
  assert.equal(ago(null, 1000, "en"), "never"); assert.equal(ago(null, 1000, "hi"), "kabhi nahi");
  assert.equal(ago(990, 1000, "en"), "just now"); assert.equal(ago(1000 - 600, 1000, "en"), "10 min ago");
  assert.equal(ago(1000 - 7200, 1000, "hi"), "2 h pehle"); assert.equal(ago(1000 - 3 * 86400, 1000, "en"), "3 d ago");
  assert.equal(clock(null), "-"); assert.match(clock(1_800_000_000), /^\d\d:\d\d$/);
});
test("next run text", () => {
  assert.equal(nextRunText(null, "en"), "no scheduled run");
  assert.equal(nextRunText({ at: "09:25", day: "2026-12-15", in_s: 600 }, "en"), "09:25 IST (in 10 min 00 s)");
  assert.equal(nextRunText({ at: "09:25", day: "2026-12-21", in_s: 400000 }, "hi"), "09:25 IST (2026-12-21)");
});
test("the banner says what the service is doing or how the last run ended", () => {
  assert.equal(banner(null).kind, "idle");
  const base = { running: false, job: "", ok: null, error: "" };
  assert.equal(banner(base).kind, "idle");
  assert.equal(banner({ ...base, running: true, job: "scan" }).kind, "run");
  assert.equal(banner({ ...base, job: "scan", ok: true }).kind, "ok");
  assert.equal(banner({ ...base, job: "scan", ok: false, error: "x" }).kind, "err");
  assert.equal(banner({ ...base, job: "scan", ok: true, error: "only 3 stocks" }).kind, "err");
});
test("every state has its own mark, not only a colour", () => {
  const marks = ["ok", "err", "warn", "run", "wait", "info"].map(toneMark);
  assert.equal(new Set(marks).size, marks.length);
  assert.equal(toneMark("done"), toneMark("ok")); assert.equal(toneMark("fail"), toneMark("err")); assert.equal(toneMark("nonsense"), "•");
});
test("polling is fast while a job runs, slow when idle, slower on a hidden tab", () => {
  assert.equal(pollDelay({ running: true }, false), 1500); assert.equal(pollDelay({ running: false }, false), 15000);
  assert.equal(pollDelay(null, false), 15000); assert.equal(pollDelay({ running: true }, true), 30000);
});
test("the page reloads its numbers only when a running job has just finished", () => {
  assert.equal(needsReload({ running: true }, { running: false }), true);
  assert.equal(needsReload({ running: true }, { running: true }), false);
  assert.equal(needsReload({ running: false }, { running: false }), false);
  assert.equal(needsReload(null, { running: false }), false);
});
test("a failed call is told apart by its HTTP status", () => {
  assert.equal(failureKind(0), "network"); assert.equal(failureKind(404), "route"); assert.equal(failureKind(405), "route");
  for (const c of [502, 503, 504]) assert.equal(failureKind(c), "down");
  assert.equal(failureKind(401), "login"); assert.equal(failureKind(403), "login"); assert.equal(failureKind(500), "server");
});
test("reasons: good first, capped, in the chosen language, counted", () => {
  const rs = [{ tone: "info", en: "i", hi: "i-hi" }, { tone: "warn", en: "w", hi: "w-hi" }, { tone: "good", en: "g", hi: "g-hi" }, { tone: "good", en: "g2", hi: "g2-hi" }];
  assert.deepEqual(reasonLines(rs, "en").map((x) => x.text), ["g", "g2", "w", "i"]);
  assert.deepEqual(reasonLines(rs, "hi", 2).map((x) => x.text), ["g-hi", "g2-hi"]);
  assert.deepEqual(reasonCounts(rs), { good: 2, warn: 1 }); assert.deepEqual(reasonLines(undefined, "en"), []); assert.deepEqual(reasonCounts(undefined), { good: 0, warn: 0 });
});
test("rupees and pick", () => {
  assert.equal(rupees(1234567.4), "₹12,34,567"); assert.equal(rupees(null), "-"); assert.equal(rupees(Number.NaN), "-");
  assert.equal(pick({ en: "a", hi: "b" }, "hi"), "b"); assert.equal(pick({ en: "a", hi: "" }, "hi"), "a"); assert.equal(pick(null, "en"), "");
});
test("every page text exists in both languages with the same placeholders", () => {
  assert.ok(TEXT_KEYS.length > 100);
  for (const k of TEXT_KEYS) {
    const [en, hi] = RAW_TEXT[k];
    assert.ok(en.trim() && hi.trim(), k);
    assert.deepEqual([...en.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort(), [...hi.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort(), k);
  }
});
test("makeT fills placeholders and leaves unknown ones visible", () => {
  assert.equal(makeT("en")("buy_n", { qty: 3 }), "Buy 3 share(s)"); assert.equal(makeT("hi")("buy_n", { qty: 3 }), "3 share kharido");
  assert.equal(makeT("en")("buy_n"), "Buy {qty} share(s)");
});
test("every text key used by the page files exists", () => {
  const src = ["InvestTab.tsx", "invest/ActivityPanel.tsx", "invest/PickCard.tsx"].map((f) => rd(`./components/${f}`)).join("\n");
  const used = new Set([...src.matchAll(/\bt\(\s*"([a-z0-9_]+)"/g)].map((m) => m[1]));
  for (const m of src.matchAll(/\["[a-z]+", "((?:tab|s)_[a-z_]+)"\]/g)) used.add(m[1]);
  for (const k of ["err_network", "err_route", "err_down", "err_login", "err_server"]) used.add(k);
  assert.ok(used.size > 80);
  for (const k of used) assert.ok(TEXT_KEYS.includes(k), `missing text: ${k}`);
});
test("every tr-iv class the page uses is styled, and the styles follow the trading.css rules", () => {
  const css = rd("./styles/trading.css").replace(/\/\*[\s\S]*?\*\//g, "");
  const src = ["InvestTab.tsx", "invest/ActivityPanel.tsx", "invest/PickCard.tsx"].map((f) => rd(`./components/${f}`)).join("\n");
  const used = new Set([...src.matchAll(/tr-iv-[a-z0-9-]+/g)].map((m) => m[0]));
  assert.ok(used.size >= 25);
  for (const c of used) assert.ok(css.includes(`.${c}`), `.${c} missing from trading.css`);
  assert.ok(!/@keyframes|animation\s*:|transition\s*:/.test(css) && !/!important/.test(css) && !/backdrop-filter|linear-gradient/.test(css) && !/#[0-9a-fA-F]{3,8}\b/.test(css));
});
test("the page files use no inline styles, no browser storage but the language, and never hard-code the old single error", () => {
  const src = ["InvestTab.tsx", "invest/ActivityPanel.tsx", "invest/PickCard.tsx"].map((f) => rd(`./components/${f}`)).join("\n");
  assert.ok(!/style=\{\{/.test(src));
  assert.deepEqual([...src.matchAll(/localStorage\.(\w+)\(\s*([A-Z_"a-z]+)/g)].map((m) => m[2]).sort(), ["LANG_KEY", "LANG_KEY"]);
  assert.ok(!src.includes("jawab nahi mila"));
});
console.log(`${n} invest view tests passed`);
