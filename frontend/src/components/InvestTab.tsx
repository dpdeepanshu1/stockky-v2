// Invest Guide: mid / long term, advisory only. Trades are done by hand elsewhere and recorded here.
import { useEffect, useState } from "react";
import { getRealTradeApiUrl } from "../realTradeApi";
import { anyToken } from "../calibrationApi";
import { Field } from "./kit";
import { Btn, Card, Msg } from "./calibration/ui";

async function call(path: string, method = "GET", body?: unknown): Promise<any> {
  const base = (getRealTradeApiUrl() || "").replace(/\/realtrade$/, "") + "/invest-api";
  const r = await fetch(base + path, { method, body: body ? JSON.stringify(body) : undefined, headers: { "Content-Type": "application/json", Authorization: `Bearer ${anyToken()}` } });
  const d = await r.json().catch(() => { throw new Error("invest-service se jawab nahi mila (container / nginx check karo)"); });
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}

export default function InvestTab() {
  const [st, setSt] = useState<any>(null);
  const [plan, setPlan] = useState<any>(null);
  const [one, setOne] = useState<any>(null);
  const [top, setTop] = useState<any[]>([]);
  const [all, setAll] = useState<any[] | null>(null);
  const [taxRep, setTaxRep] = useState<any>(null);
  const [fy, setFy] = useState("");
  const [ca, setCa] = useState({ type: "SPLIT", new: "", old: "", date: "" });
  const post = (p: string, b?: unknown) => run(async () => { await call(p, "POST", b); setTaxRep(null); await load(); if (all) setAll((await call("/ledger")).reverse()); });
  const [f, setF] = useState({ budget: "10000", horizon: "mid", symbol: "", qty: "", price: "", date: "" });
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const set = (k: string) => (e: any) => setF({ ...f, [k]: e.target.value });
  const run = async (job: () => Promise<unknown>) => {
    setBusy(true); setMsg("");
    try { await job(); } catch (e: any) { setMsg(e.message); }
    setBusy(false);
  };
  const load = async () => setSt(await call("/state"));
  useEffect(() => { void run(load); }, []);
  const trade = (side: string) => run(async () => {
    await call("/trade", "POST", { ...f, side });
    setF((now) => ({ ...now, date: "" }));  // a past date must not carry over to the next trade
    setTaxRep(null); await load(); if (all) setAll((await call("/ledger")).reverse());
  });
  const fyNow = new Date().getMonth() >= 3 ? new Date().getFullYear() : new Date().getFullYear() - 1;
  const fyName = (y: number) => `${y}-${String((y + 1) % 100).padStart(2, "0")}`;
  const setC = (k: string) => (e: any) => setCa({ ...ca, [k]: e.target.value });
  const what = (t: any) => `${new Date(t.ts * 1000).toLocaleDateString("en-IN")} ${t.side} ${t.symbol} ${t.ratio ?? `${t.qty ? `${t.qty} @ ` : ""}₹${t.price}`}`;
  const edit = (s: string, k: "stop" | "target", old: number, v: string) => {
    if (Number(v) !== old) void run(async () => { await call(`/holding/${encodeURIComponent(s)}`, "PUT", { [k]: Number(v) }); await load(); });
  };
  const line = (r: any) => (
    <p key={r.symbol}><b>{r.symbol}</b> ({r.sector}) score {r.score}, {r.state}. {r.qty ? `${r.qty} share = ₹${r.amount}. ` : ""}Price ₹{r.price}, buy ₹{r.buy_low}–{r.buy_high}, target ₹{r.target1}–{r.target2}, stop ₹{r.stop}{r.similar && `. Holding ${r.similar.with} se milta: ${r.similar.corr}`}{r.note && `. ${r.note}`} <Btn small onClick={() => setF({ ...f, symbol: r.symbol, qty: String(r.qty ?? ""), price: String(r.price) })}>Form me bharo</Btn></p>
  );
  return (
    <div className="hx-page hx-flow space-y-3">
      {msg && <Msg kind="err">{msg}</Msg>}
      {st?.cash < 0 && <Msg kind="err">Cash minus me hai: kharidi record hui par budget kam joda gaya hai. Budget jodo.</Msg>}
      {st?.telegram && <Msg kind={st.telegram.ok ? "info" : "err"}>Telegram ({st.telegram.time}): {st.telegram.ok ? "pahunch gaya" : `nahi gaya - ${st.telegram.note}`}</Msg>}
      {busy && <Msg kind="info">Kaam chal raha hai. Pehla scan kuch minute le sakta hai.</Msg>}
      <Card title={`Market scan: ${st?.universe?.scanned ?? 0} / ${st?.universe?.total ?? 0} stocks`} right={<Btn small disabled={busy || st?.universe?.running} onClick={() => post("/scan")}>Scan chalao</Btn>}>
        {st?.universe?.running ? <p>Chal raha hai: {st.universe.done}/{st.universe.total}. <Btn small onClick={() => run(load)}>Refresh</Btn></p> : <p className="text-mist">{st?.universe?.at ? `Aakhri poora scan: ${new Date(st.universe.at * 1000).toLocaleString("en-IN")}` : "Poora scan abhi nahi hua: tab tak sirf core stocks dikhenge."}</p>}
        {st?.universe?.error && <p className="text-mist">{st.universe.error}</p>}
      </Card>
      <Card title={`Aaj kya karein ${st?.advice ? `(${st.advice.time})` : ""}`} right={<Btn small disabled={busy} onClick={() => run(async () => { await call("/review", "POST"); await load(); })}>Abhi review karo</Btn>}>
        {!st?.advice?.advice.length && <p className="text-mist">Abhi koi advice nahi. Pehle plan banao, kharido, phir yahan record karo.</p>}
        {st?.advice?.advice.map((a: any) => <p key={a.symbol}><b>{a.action} {a.symbol}</b>: {a.why} {a.pnl != null && `(P&L ₹${a.pnl})`}</p>)}
        {st?.advice?.pairs?.map((p: any) => <Msg key={p.a + p.b} kind="warn">{p.a} aur {p.b} ek jaise chalte hain ({p.corr}): dono ek saath gir sakte hain.</Msg>)}
      </Card>
      <Card title={`Cash ₹${st?.cash ?? 0}, booked profit ₹${st?.realized ?? 0}`}>
        <p className="text-mist">Budget niche likho aur jodo. Kharidne par cash ghatega, bechne par badhega.</p>
        <div className="flex gap-2"><Btn disabled={busy} onClick={() => post("/cash", { amount: Number(f.budget) })}>Budget jodo (₹{f.budget})</Btn><Btn disabled={busy} onClick={() => post("/undo")}>Aakhri entry undo</Btn></div>
        <div className="flex gap-2"><Btn disabled={busy} onClick={() => post("/money", { type: "WITHDRAW", amount: Number(f.budget) })}>Paisa nikala (₹{f.budget})</Btn><Btn disabled={busy} onClick={() => post("/money", { type: "DIVIDEND", amount: Number(f.budget), symbol: f.symbol })}>Dividend mila (₹{f.budget})</Btn></div>
        <p>Dividend ₹{st?.dividends ?? 0}, net booked (charges ke baad) ₹{st?.net ?? 0}</p>
        {st?.advice?.deploy?.map(line)}
        {st?.advice?.deploy_note && <p className="text-mist">{st.advice.deploy_note}</p>}
      </Card>
      <Card title="Budget se portfolio">
        <div className="grid grid-cols-2 gap-2">
          <Field label="Budget (₹)" value={f.budget} onChange={set("budget")} />
          <Field label="Horizon" as="select" value={f.horizon} onChange={set("horizon")}><option value="mid">Mid term</option><option value="long">Long term</option></Field>
        </div>
        <Btn primary disabled={busy} onClick={() => run(async () => setPlan(await call(`/plan?budget=${Number(f.budget) || 0}&horizon=${f.horizon}`)))}>Suggest karo</Btn>
        {plan && <>{plan.positions.map(line)}<p>Cash bacha: ₹{plan.cash_left}</p>
          {plan.note && <p className="text-mist">{plan.note}</p>}
          {plan.skipped?.map((x: any) => <p key={x.symbol} className="text-mist">{x.symbol} chhoda: {x.with} (holding ya upar ka pick) ke saath chalta hai ({x.corr})</p>)}</>}
      </Card>
      <Card title="Stock search aur trade record">
        <div className="grid grid-cols-3 gap-2">
          <Field label="NSE symbol" value={f.symbol} onChange={set("symbol")} />
          <Field label="Quantity" value={f.qty} onChange={set("qty")} />
          <Field label="Price (₹)" value={f.price} onChange={set("price")} />
        </div>
        <Field label="Trade date YYYY-MM-DD (khali = aaj). Purana trade ho to zaroor bharo, tax isi se banta hai" value={f.date} onChange={set("date")} />
        <div className="flex gap-2">
          <Btn disabled={busy} onClick={() => run(async () => setOne(await call(`/analyze/${encodeURIComponent(f.symbol)}?horizon=${f.horizon}`)))}>Analyse</Btn>
          <Btn disabled={busy || !f.symbol} onClick={() => post(`/watch/${encodeURIComponent(f.symbol)}`)}>Watch / hatao</Btn>
          <Btn disabled={busy} onClick={() => trade("BUY")}>Maine kharida</Btn>
          <Btn disabled={busy} onClick={() => trade("SELL")}>Maine becha</Btn>
        </div>
        {one && line(one)}
        {st?.watch?.length > 0 && <p>Watchlist: {st.watch.join(", ")}</p>}
      </Card>
      <Card title="Tax ka andaza">
        <p className="text-mist">Sirf andaza hai, ITR ya CA ki jagah nahi. Slab % Settings me badlo.</p>
        <Field label="Financial year" as="select" value={fy || String(fyNow)} onChange={(e: any) => { setFy(e.target.value); setTaxRep(null); }}>
          {Array.from({ length: fyNow - 2024 }, (_, i) => fyNow - i).map((y) => <option key={y} value={y}>{fyName(y)}</option>)}
        </Field>
        <Btn disabled={busy} onClick={() => run(async () => setTaxRep(await call(`/tax?fy=${fy || fyNow}`)))}>Hisaab dikhao</Btn>
        {taxRep && <>
          <p><b>FY {taxRep.fy}: andazan tax ₹{taxRep.total_tax}</b> (capital gains ₹{taxRep.gains_tax}, dividend ₹{taxRep.dividend_tax}; 4% cess samet, slab {taxRep.slab_pct}%)</p>
          <p>Shares: short term ₹{taxRep.gains.st_eq}, long term ₹{taxRep.gains.lt_eq}</p>
          <p>Gold / overseas ETF: short term ₹{taxRep.gains.st_other}, long term ₹{taxRep.gains.lt_other}. Debt ETF ₹{taxRep.gains.debt}. Dividend ₹{taxRep.dividends}</p>
          <p>₹1.25 lakh ki long term chhoot me bacha: ₹{taxRep.exemption_left} (doosre demat / mutual fund ka gain yahan nahi gina)</p>
          {(taxRep.carry_short > 0 || taxRep.carry_long > 0) && <p>Aage le jaane layak loss: short ₹{taxRep.carry_short}, long ₹{taxRep.carry_long} (return time par bharne par hi)</p>}
          {taxRep.intraday !== 0 && <Msg kind="info">Same day kharid-bikri ₹{taxRep.intraday} tax me nahi jodi (intraday business income hoti hai). Ye alag din ke trade the to history me date theek karo.</Msg>}
          {taxRep.skipped.length > 0 && <Msg kind="err">History adhoori hone se ye tax me shamil nahi: {taxRep.skipped.join(", ")}</Msg>}
          {taxRep.notes.map((n: string) => <p key={n} className="text-mist">{n}</p>)}
          {taxRep.rows.map((r: any, i: number) => <p key={i}>{r.symbol} {r.qty}: {r.bought} se {r.sold}, {r.term} term, ₹{r.pnl}</p>)}
        </>}
      </Card>
      <Card title="Split / bonus">
        <p className="text-mist">Symbol upar wale box se liya jayega. Split: 1 purane ke 5 naye bane to naye 5, purane 1. Bonus 1:2 (har 2 par 1 free) to naye 1, purane 2. Ex-date ke baad bhi kharida tha to date zaroor bharo. Record ke baad stop aur target check kar lo.</p>
        <div className="grid grid-cols-2 gap-2">
          <Field label="Type" as="select" value={ca.type} onChange={setC("type")}><option value="SPLIT">Split</option><option value="BONUS">Bonus</option></Field>
          <Field label="Ex-date YYYY-MM-DD (khali = abhi ki poori holding)" value={ca.date} onChange={setC("date")} />
          <Field label="Naye" value={ca.new} onChange={setC("new")} />
          <Field label="Purane" value={ca.old} onChange={setC("old")} />
        </div>
        <Btn disabled={busy || !f.symbol} onClick={() => { if (window.confirm(`${f.symbol.toUpperCase()} ${ca.type} ${ca.new}:${ca.old} record karein?`)) void post("/corporate", { ...ca, symbol: f.symbol }); }}>Record karo</Btn>
      </Card>
      <Card title="Top ranked stocks" right={<Btn small disabled={busy} onClick={() => run(async () => setTop(await call(`/ideas?horizon=${f.horizon}`)))}>Dikhao</Btn>}>
        {top.map(line)}
      </Card>
      <Card title={`Trade history (charges lagbhag ₹${st?.fees ?? 0})`}>
        {(all ?? st?.ledger)?.map((t: any) => (
          <p key={`${t.ts}${t.symbol}${t.side}`}>{what(t)} <Btn small disabled={busy} onClick={() => {
            const date = window.prompt(`Sahi date (YYYY-MM-DD): ${what(t)}`);
            if (date) void post("/ledger/date", { ts: t.ts, symbol: t.symbol, side: t.side, date });
          }}>Date</Btn> <Btn small disabled={busy} onClick={() => { if (window.confirm(`Delete karein? ${what(t)}`)) void post("/ledger/delete", { ts: t.ts, symbol: t.symbol, side: t.side }); }}>Delete</Btn></p>
        ))}
        <Btn small disabled={busy} onClick={() => run(async () => setAll(all ? null : (await call("/ledger")).reverse()))}>{all ? "Sirf aakhri 30" : "Sab entries dikhao"}</Btn>
        <Btn small onClick={() => run(async () => {
          const rows: any[] = await call("/ledger");
          const a = document.createElement("a");
          a.href = URL.createObjectURL(new Blob([["date,type,symbol,qty,price,ratio", ...rows.map((t) => `${new Date(t.ts * 1000).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" })},${t.side},${t.symbol},${t.qty},${t.price},${t.ratio ?? ""}`)].join("\n")], { type: "text/csv" }));
          a.download = "invest-ledger.csv"; a.click();
        })}>CSV download</Btn>
      </Card>
      <Card title="Settings (badal kar bahar click karo)">
        {st?.settings && ([["max_stock_pct", "Ek stock max %"], ["max_sector_pct", "Ek sector max %"], ["weak_deploy_pct", "Kamzor market me budget %"], ["sell_score", "Is score se neeche kamzor"], ["slab_pct", "Aapka income tax slab %"], ["max_corr_pct", "Correlation limit % (100 = band)"], ["slots", "Scan ke samay"]] as const).map(([k, label]) => (
          <Field key={`${k}${st.settings[k]}`} label={label} defaultValue={st.settings[k]} onBlur={(e: any) => {
            const v = k === "slots" ? e.target.value : Number(e.target.value);
            if (v !== st.settings[k]) void run(async () => { await call("/settings", "PUT", { [k]: v }); await load(); });
          }} />
        ))}
      </Card>
      <Card title="Meri holdings (stop aur target badal sakte ho)">
        {Object.entries<any>(st?.holdings || {}).map(([s, h]) => (
          <div key={s} className="grid grid-cols-3 gap-2">
            <p><b>{s}</b><br />{h.qty} @ ₹{h.avg} ({h.horizon})</p>
            <Field label="Stop" key={`s${h.stop}`} defaultValue={h.stop} onBlur={(e: any) => edit(s, "stop", h.stop, e.target.value)} />
            <Field label="Target" key={`t${h.target}`} defaultValue={h.target} onBlur={(e: any) => edit(s, "target", h.target, e.target.value)} />
          </div>
        ))}
      </Card>
    </div>
  );
}
