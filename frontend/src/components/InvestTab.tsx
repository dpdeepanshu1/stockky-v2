// Invest Guide: mid / long term, advisory only. Trades are done by hand elsewhere and recorded here.
// The page shows what the service is doing (live pipeline), why each stock is suggested, and works in English or Hinglish.
import { useEffect, useRef, useState } from "react";
import { getRealTradeApiUrl } from "../realTradeApi";
import { anyToken } from "../calibrationApi";
import { Chip, Field, Stat, Stats, Tabs } from "./kit";
import { Btn, Card, Msg } from "./calibration/ui";
import ActivityPanel from "./invest/ActivityPanel";
import PickCard, { Reasons } from "./invest/PickCard";
import { makeT, type TextKey } from "./invest/investText";
import { failureKind, needsReload, pollDelay, rupees, type Activity, type Lang } from "./invest/investView";

type TabId = "today" | "plan" | "stocks" | "money" | "records" | "settings";
const LANG_KEY = "invest_lang";
const SETTINGS: [string, TextKey][] = [["max_stock_pct", "s_max_stock_pct"], ["max_sector_pct", "s_max_sector_pct"], ["weak_deploy_pct", "s_weak_deploy_pct"], ["sell_score", "s_sell_score"], ["slab_pct", "s_slab_pct"], ["max_corr_pct", "s_max_corr_pct"], ["sector_rules", "s_sector_rules"], ["slots", "s_slots"]];
const ACTION_TONE: Record<string, "ok" | "bad" | "warn" | "neutral"> = { SELL: "bad", "BOOK HALF": "ok", WEAK: "warn", SWITCH: "warn", CHECK: "warn", "NO PRICE": "warn", "HOLD / ADD": "ok", "WATCHLIST BUY": "ok", HOLD: "neutral" };
const ACTION_MARK = { ok: "✓", bad: "✕", warn: "⚠", neutral: "•" } as const;

/** A failed call. `status` 0 = the browser could not reach the server; `detail` is the service's own message when it sent one. */
class ApiError extends Error {
  constructor(public status: number, public detail = "") { super(detail || `HTTP ${status}`); }
}

async function call(path: string, method = "GET", body?: unknown): Promise<any> {
  const base = (getRealTradeApiUrl() || "").replace(/\/realtrade$/, "") + "/invest-api";
  const r = await fetch(base + path, { method, body: body ? JSON.stringify(body) : undefined, headers: { "Content-Type": "application/json", Authorization: `Bearer ${anyToken()}` } }).catch(() => { throw new ApiError(0); });
  const d = await r.json().catch(() => null);
  if (d == null) throw new ApiError(r.status);  // not JSON: an nginx error page, a missing route or a dead container
  if (!r.ok) throw new ApiError(r.status, typeof d.detail === "string" ? d.detail : r.statusText);
  return d;
}

function savedLang(): Lang | null {
  try { const v = localStorage.getItem(LANG_KEY); return v === "en" || v === "hi" ? v : null; } catch { return null; }
}

export default function InvestTab() {
  const [lang, setLang] = useState<Lang>(savedLang() ?? "hi");
  const t = makeT(lang);
  const [tab, setTab] = useState<TabId>("today");
  const [st, setSt] = useState<any>(null);
  const [act, setAct] = useState<Activity | null>(null);
  const [problem, setProblem] = useState("");
  const [plan, setPlan] = useState<any>(null);
  const [one, setOne] = useState<any>(null);
  const [top, setTop] = useState<any[]>([]);
  const [topShown, setTopShown] = useState(false);
  const [all, setAll] = useState<any[] | null>(null);
  const [taxRep, setTaxRep] = useState<any>(null);
  const [fy, setFy] = useState("");
  const [ca, setCa] = useState({ type: "SPLIT", new: "", old: "", date: "" });
  const [f, setF] = useState({ budget: "10000", horizon: "mid", symbol: "", qty: "", price: "", date: "" });
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const actRef = useRef<Activity | null>(null);
  const poke = useRef<() => void>(() => {});
  const langPinned = useRef(savedLang() !== null);

  const set = (k: string) => (e: any) => setF({ ...f, [k]: e.target.value });
  const setC = (k: string) => (e: any) => setCa({ ...ca, [k]: e.target.value });
  const explain = (e: any): string => (e instanceof ApiError && !e.detail ? t(`err_${failureKind(e.status)}` as TextKey, { code: e.status }) : e.message);
  const run = async (job: () => Promise<unknown>) => {
    setBusy(true); setMsg("");
    try { await job(); } catch (e: any) { setMsg(explain(e)); }
    setBusy(false);
  };
  const load = async () => setSt(await call("/state"));
  const refreshTop = async () => { if (top.length) setTop(await call(`/ideas?horizon=${f.horizon}`)); };
  const after = async () => { setTaxRep(null); await load(); if (all) setAll((await call("/ledger")).reverse()); };
  const post = (p: string, b?: unknown) => run(async () => { await call(p, "POST", b); await after(); poke.current(); });
  const trade = (side: string) => run(async () => {
    await call("/trade", "POST", { ...f, side });
    setF((now) => ({ ...now, date: "" }));  // a past date must not carry over to the next trade
    await after();
  });
  const edit = (s: string, k: "stop" | "target", old: number, v: string) => {
    if (Number(v) !== old) void run(async () => { await call(`/holding/${encodeURIComponent(s)}`, "PUT", { [k]: Number(v) }); await load(); });
  };
  const chooseLang = (l: Lang) => {
    setLang(l); langPinned.current = true;
    try { localStorage.setItem(LANG_KEY, l); } catch { /* private mode: the choice lasts for this visit */ }
    void call("/settings", "PUT", { lang: l }).then(load, () => {});  // Telegram follows the same language
  };

  useEffect(() => { void run(load); }, []);
  useEffect(() => { if (!langPinned.current && st?.settings?.lang) setLang(st.settings.lang === "en" ? "en" : "hi"); }, [st?.settings?.lang]);
  useEffect(() => {
    let stop = false, timer = 0;
    const tick = async () => {
      let next: Activity | null = null;
      try { next = await call("/activity"); if (!stop) setProblem(""); } catch (e: any) { if (!stop) setProblem(explain(e)); }
      if (stop) return;
      if (next) {
        if (needsReload(actRef.current, next)) { void load().catch(() => {}); void refreshTop().catch(() => {}); }
        actRef.current = next; setAct(next);
      }
      timer = window.setTimeout(tick, pollDelay(next ?? actRef.current, document.hidden));
    };
    poke.current = () => { window.clearTimeout(timer); void tick(); };
    void tick();
    return () => { stop = true; window.clearTimeout(timer); };
  }, [lang]);

  const fyNow = new Date().getMonth() >= 3 ? new Date().getFullYear() : new Date().getFullYear() - 1;
  const fyName = (y: number) => `${y}-${String((y + 1) % 100).padStart(2, "0")}`;
  const what = (x: any) => `${new Date(x.ts * 1000).toLocaleDateString("en-IN")} ${x.side} ${x.symbol} ${x.ratio ?? `${x.qty ? `${x.qty} @ ` : ""}₹${x.price}`}`;
  const fill = (r: any) => <Btn small onClick={() => { setF({ ...f, symbol: r.symbol, qty: String(r.qty ?? ""), price: String(r.price) }); setTab("stocks"); }}>{t("fill_form")}</Btn>;
  const text = (a: any, en: string, hi: string) => (lang === "en" ? a[en] || a[hi] : a[hi]) || "";
  const adv = st?.advice;
  const tabs = ([["today", "tab_today"], ["plan", "tab_plan"], ["stocks", "tab_stocks"], ["money", "tab_money"], ["records", "tab_records"], ["settings", "tab_settings"]] as const)
    .map(([id, k]) => ({ id: id as TabId, label: t(k) }));

  return (
    <div className="hx-page hx-flow space-y-3">
      <div className="tr-iv-bar-top">
        <span className="tr-iv-langlabel">{t("lang_label")}</span>
        <Chip as="span" tone={lang === "en" ? "ok" : "neutral"} symbol={lang === "en" ? "✓" : ""}><button type="button" className="tr-iv-lang" aria-pressed={lang === "en"} onClick={() => chooseLang("en")}>English</button></Chip>
        <Chip as="span" tone={lang === "hi" ? "ok" : "neutral"} symbol={lang === "hi" ? "✓" : ""}><button type="button" className="tr-iv-lang" aria-pressed={lang === "hi"} onClick={() => chooseLang("hi")}>Hinglish</button></Chip>
      </div>
      {msg && <Msg kind="err">{msg}</Msg>}
      {st?.cash < 0 && <Msg kind="err">{t("cash_negative")}</Msg>}
      {busy && <Msg kind="info">{t("busy")}</Msg>}
      <ActivityPanel lang={lang} a={act} problem={problem} busy={busy} onScan={() => post("/scan")} onReview={() => run(async () => { await call("/review", "POST"); poke.current(); })} />
      <Tabs items={tabs} value={tab} onChange={setTab} label={t("tabs_label")} />

      {tab === "today" && <>
        <Stats>
          <Stat label={t("kpi_cash")} value={rupees(st?.cash ?? 0)} />
          <Stat label={t("kpi_profit")} value={rupees(st?.realized ?? 0)} sub={`${t("kpi_dividend")} ${rupees(st?.dividends ?? 0)}`} />
          <Stat label={t("kpi_net")} value={rupees(st?.net ?? 0)} sub={`${t("kpi_fees")} ${rupees(st?.fees ?? 0)}`} />
        </Stats>
        <Card title={t("today_title", { time: adv ? `(${adv.time})` : "" })}>
          {!adv?.advice?.length && <p className="text-mist">{t("no_advice")}</p>}
          {adv?.advice?.map((a: any) => {
            const tone = ACTION_TONE[a.action] || "neutral";
            return (
              <div key={a.symbol + a.action} className="tr-iv-advice">
                <p><Chip as="span" tone={tone} symbol={ACTION_MARK[tone]}>{a.action}</Chip> <b>{a.symbol}</b>: {text(a, "why_en", "why")} {a.pnl != null && <span className={a.pnl < 0 ? "text-signal-sell" : "text-signal-buy"}>({t("pnl")} {rupees(a.pnl)})</span>}</p>
                {a.reasons && <Reasons lang={lang} reasons={a.reasons} open={false} />}
              </div>
            );
          })}
          {adv?.pairs?.map((p: any) => <Msg key={p.a + p.b} kind="warn">{t("pairs_warn", { a: p.a, b: p.b, corr: p.corr })}</Msg>)}
        </Card>
        {adv?.deploy?.length > 0 && <Card title={t("deploy_title")}>
          {adv.deploy.map((r: any) => <PickCard key={r.symbol} lang={lang} r={r} open={false} actions={fill(r)} />)}
          {adv.deploy_note && <p className="text-mist">{text(adv, "deploy_note_en", "deploy_note")}</p>}
        </Card>}
        <Card title={t("ideas_title")}>
          {adv?.ideas?.length ? adv.ideas.map((r: any) => <PickCard key={r.symbol} lang={lang} r={r} open={false} actions={fill(r)} />) : <p className="text-mist">{t("ideas_none")}</p>}
        </Card>
      </>}

      {tab === "plan" && <Card title={t("plan_title")}>
        <div className="grid grid-cols-2 gap-2">
          <Field label={t("f_budget")} value={f.budget} onChange={set("budget")} />
          <Field label={t("f_horizon")} as="select" value={f.horizon} onChange={set("horizon")}><option value="short">{t("h_short")}</option><option value="mid">{t("h_mid")}</option><option value="long">{t("h_long")}</option></Field>
        </div>
        <p className="text-mist">{t(`h_hint_${f.horizon === "short" || f.horizon === "long" ? f.horizon : "mid"}` as TextKey)}</p>
        <Btn primary disabled={busy} onClick={() => run(async () => { setPlan(await call(`/plan?budget=${Number(f.budget) || 0}&horizon=${f.horizon}`)); poke.current(); })}>{t("suggest_btn")}</Btn>
        {plan && <>
          {plan.positions.map((r: any) => <PickCard key={r.symbol} lang={lang} r={r} actions={fill(r)} />)}
          <p>{t("cash_left", { amt: rupees(plan.cash_left) })}</p>
          {(lang === "en" ? plan.note_en || plan.note : plan.note) && <p className="text-mist">{lang === "en" ? plan.note_en || plan.note : plan.note}</p>}
          {plan.skipped?.map((x: any) => <p key={x.symbol} className="text-mist">{x.reason ? `${x.symbol}: ${x.reason[lang]}` : t("skipped_line", { sym: x.symbol, other: x.with, corr: x.corr })}</p>)}
        </>}
      </Card>}

      {tab === "stocks" && <>
        <Card title={t("stock_title")}>
          <div className="grid grid-cols-3 gap-2">
            <Field label={t("f_symbol")} value={f.symbol} onChange={set("symbol")} />
            <Field label={t("f_qty")} value={f.qty} onChange={set("qty")} />
            <Field label={t("f_price")} value={f.price} onChange={set("price")} />
          </div>
          <Field label={t("f_date")} value={f.date} onChange={set("date")} />
          <div className="flex flex-wrap gap-2">
            <Btn disabled={busy} onClick={() => run(async () => setOne(await call(`/analyze/${encodeURIComponent(f.symbol)}?horizon=${f.horizon}`)))}>{t("analyse")}</Btn>
            <Btn disabled={busy || !f.symbol} onClick={() => post(`/watch/${encodeURIComponent(f.symbol)}`)}>{t("watch")}</Btn>
            <Btn disabled={busy} onClick={() => trade("BUY")}>{t("bought")}</Btn>
            <Btn disabled={busy} onClick={() => trade("SELL")}>{t("sold")}</Btn>
          </div>
          {one && <PickCard lang={lang} r={{ ...one, reasons: one.reasons }} />}
          {st?.watch?.length > 0 && <p>{t("watchlist")}: {st.watch.join(", ")}</p>}
        </Card>
        <Card title={t("top_title")} right={<Btn small disabled={busy} onClick={() => run(async () => { setTop(await call(`/ideas?horizon=${f.horizon}`)); setTopShown(true); })}>{t("show_btn")}</Btn>}>
          {top.length ? top.map((r) => <PickCard key={r.symbol} lang={lang} r={r} open={false} actions={fill(r)} />) : <p className="text-mist">{t(topShown ? "top_building" : "top_none")}</p>}
        </Card>
      </>}

      {tab === "money" && <>
        <Card title={t("money_title", { cash: rupees(st?.cash ?? 0), profit: rupees(st?.realized ?? 0) })}>
          <p className="text-mist">{t("money_hint")}</p>
          <div className="flex flex-wrap gap-2">
            <Btn disabled={busy} onClick={() => post("/cash", { amount: Number(f.budget) })}>{t("add_budget", { amt: f.budget })}</Btn>
            <Btn disabled={busy} onClick={() => post("/undo")}>{t("undo_last")}</Btn>
            <Btn disabled={busy} onClick={() => post("/money", { type: "WITHDRAW", amount: Number(f.budget) })}>{t("withdrew", { amt: f.budget })}</Btn>
            <Btn disabled={busy} onClick={() => post("/money", { type: "DIVIDEND", amount: Number(f.budget), symbol: f.symbol })}>{t("dividend_got", { amt: f.budget })}</Btn>
          </div>
          <Field label={t("f_budget")} value={f.budget} onChange={set("budget")} />
          <p>{t("dividend_net", { div: rupees(st?.dividends ?? 0), net: rupees(st?.net ?? 0) })}</p>
        </Card>
        <Card title={t("tax_title")}>
          <p className="text-mist">{t("tax_hint")}</p>
          <Field label={t("fy")} as="select" value={fy || String(fyNow)} onChange={(e: any) => { setFy(e.target.value); setTaxRep(null); }}>
            {Array.from({ length: fyNow - 2024 }, (_, i) => fyNow - i).map((y) => <option key={y} value={y}>{fyName(y)}</option>)}
          </Field>
          <Btn disabled={busy} onClick={() => run(async () => setTaxRep(await call(`/tax?fy=${fy || fyNow}`)))}>{t("tax_btn")}</Btn>
          {taxRep && <>
            <p><b>{t("tax_total", { fy: taxRep.fy, total: taxRep.total_tax })}</b> {t("tax_parts", { gains: taxRep.gains_tax, div: taxRep.dividend_tax, slab: taxRep.slab_pct })}</p>
            <p>{t("tax_shares", { st: taxRep.gains.st_eq, lt: taxRep.gains.lt_eq })}</p>
            <p>{t("tax_other", { st: taxRep.gains.st_other, lt: taxRep.gains.lt_other, debt: taxRep.gains.debt, div: taxRep.dividends })}</p>
            <p>{t("tax_exempt", { left: taxRep.exemption_left })}</p>
            {(taxRep.carry_short > 0 || taxRep.carry_long > 0) && <p>{t("tax_carry", { short: taxRep.carry_short, long: taxRep.carry_long })}</p>}
            {taxRep.intraday !== 0 && <Msg kind="info">{t("tax_intraday", { amt: taxRep.intraday })}</Msg>}
            {taxRep.skipped.length > 0 && <Msg kind="err">{t("tax_skipped", { list: taxRep.skipped.join(", ") })}</Msg>}
            {taxRep.notes.map((n: string) => <p key={n} className="text-mist">{n}</p>)}
            {taxRep.rows.map((r: any, i: number) => <p key={i}>{t("tax_row", { sym: r.symbol, qty: r.qty, bought: r.bought, sold: r.sold, term: r.term, pnl: r.pnl })}</p>)}
          </>}
        </Card>
        <Card title={t("split_title")}>
          <p className="text-mist">{t("split_hint")}</p>
          <div className="grid grid-cols-2 gap-2">
            <Field label={t("c_type")} as="select" value={ca.type} onChange={setC("type")}><option value="SPLIT">{t("c_split")}</option><option value="BONUS">{t("c_bonus")}</option></Field>
            <Field label={t("c_date")} value={ca.date} onChange={setC("date")} />
            <Field label={t("c_new")} value={ca.new} onChange={setC("new")} />
            <Field label={t("c_old")} value={ca.old} onChange={setC("old")} />
          </div>
          <Field label={t("f_symbol")} value={f.symbol} onChange={set("symbol")} />
          <Btn disabled={busy || !f.symbol} onClick={() => { if (window.confirm(t("confirm_ca", { sym: f.symbol.toUpperCase(), type: ca.type, new: ca.new, old: ca.old }))) void post("/corporate", { ...ca, symbol: f.symbol }); }}>{t("record_btn")}</Btn>
        </Card>
      </>}

      {tab === "records" && <>
        <Card title={t("holdings_title")}>
          {Object.keys(st?.holdings || {}).length === 0 && <p className="text-mist">{t("no_holdings")}</p>}
          {Object.entries<any>(st?.holdings || {}).map(([s, h]) => (
            <div key={s} className="grid grid-cols-3 gap-2">
              <p><b>{s}</b><br />{h.qty} @ ₹{h.avg} ({t(`h_${h.horizon === "short" || h.horizon === "long" ? h.horizon : "mid"}` as TextKey)})</p>
              <Field label={t("stop")} key={`s${h.stop}`} defaultValue={h.stop} onBlur={(e: any) => edit(s, "stop", h.stop, e.target.value)} />
              <Field label={t("target")} key={`t${h.target}`} defaultValue={h.target} onBlur={(e: any) => edit(s, "target", h.target, e.target.value)} />
            </div>
          ))}
        </Card>
        <Card title={t("history_title", { fees: st?.fees ?? 0 })}>
          {(all ?? st?.ledger)?.map((x: any) => (
            <p key={`${x.ts}${x.symbol}${x.side}`}>{what(x)} <Btn small disabled={busy} onClick={() => {
              const date = window.prompt(t("prompt_date", { what: what(x) }));
              if (date) void post("/ledger/date", { ts: x.ts, symbol: x.symbol, side: x.side, date });
            }}>{t("date_btn")}</Btn> <Btn small disabled={busy} onClick={() => { if (window.confirm(t("confirm_del", { what: what(x) }))) void post("/ledger/delete", { ts: x.ts, symbol: x.symbol, side: x.side }); }}>{t("delete_btn")}</Btn></p>
          ))}
          <Btn small disabled={busy} onClick={() => run(async () => setAll(all ? null : (await call("/ledger")).reverse()))}>{all ? t("last30") : t("all_entries")}</Btn>
          <Btn small onClick={() => run(async () => {
            const rows: any[] = await call("/ledger");
            const a = document.createElement("a");
            a.href = URL.createObjectURL(new Blob([["date,type,symbol,qty,price,ratio", ...rows.map((x) => `${new Date(x.ts * 1000).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" })},${x.side},${x.symbol},${x.qty},${x.price},${x.ratio ?? ""}`)].join("\n")], { type: "text/csv" }));
            a.download = "invest-ledger.csv"; a.click();
          })}>{t("csv")}</Btn>
        </Card>
      </>}

      {tab === "settings" && <Card title={t("settings_title")}>
        {st?.settings && SETTINGS.map(([k, label]) => (
          <Field key={`${k}${st.settings[k]}`} label={t(label)} defaultValue={st.settings[k]} onBlur={(e: any) => {
            const v = k === "slots" ? e.target.value : Number(e.target.value);
            if (v !== st.settings[k]) void run(async () => { await call("/settings", "PUT", { [k]: v }); await load(); poke.current(); });
          }} />
        ))}
      </Card>}
    </div>
  );
}
