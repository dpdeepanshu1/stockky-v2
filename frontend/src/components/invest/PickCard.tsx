// Invest Guide: one suggested stock with its price levels and the reasons behind it (good points first, cautions marked).
import type { ReactNode } from "react";
import { Chip } from "../kit";
import { makeT } from "./investText";
import { reasonCounts, reasonLines, rupees, toneMark, type Lang, type Reason } from "./investView";

export function Reasons({ lang, reasons, open = true, max }: { lang: Lang; reasons?: Reason[]; open?: boolean; max?: number }) {
  const t = makeT(lang);
  const lines = reasonLines(reasons, lang, max);
  const n = reasonCounts(reasons);
  if (!lines.length) return null;
  return (
    <details className="tr-iv-why" open={open}>
      <summary>{t("why_title")} <span className="tr-iv-why-n">{t("why_counts", { good: n.good, warn: n.warn })}</span></summary>
      <ul className="tr-iv-reasons">
        {lines.map((x, i) => <li key={i} className={`tr-iv-reason ${x.tone}`}><span aria-hidden="true">{toneMark(x.tone)}</span> {x.text}</li>)}
      </ul>
    </details>
  );
}

export default function PickCard({ lang, r, open = true, actions }: { lang: Lang; r: any; open?: boolean; actions?: ReactNode }) {
  const t = makeT(lang);
  const buy = r.state === "BUY";
  return (
    <article className="tr-iv-pick">
      <header className="tr-iv-pick-head">
        <b className="tr-iv-sym">{r.symbol}</b>
        <span className="tr-iv-sector">{r.sector}</span>
        <Chip as="span" tone={r.score >= 70 ? "ok" : r.score >= 50 ? "neutral" : "warn"} symbol={r.score >= 70 ? "✓" : r.score >= 50 ? "•" : "⚠"}>{t("score")} {r.score}</Chip>
        {r.allocation ? <Chip as="span" tone="neutral" symbol="•">{t("state_alloc")}</Chip>
          : <Chip as="span" tone={buy ? "ok" : "warn"} symbol={buy ? "✓" : "○"}>{buy ? t("state_buy") : t("state_wait")}</Chip>}
      </header>
      <p className="tr-iv-levels">
        {t("price")} {rupees(r.price)}
        {!r.allocation && <> · {t("buy_range")} {rupees(r.buy_low)}–{rupees(r.buy_high)} · {t("target")} {rupees(r.target1)}–{rupees(r.target2)} · {t("stop")} {rupees(r.stop)}</>}
      </p>
      {r.qty ? <p className="tr-iv-qty"><b>{t("buy_n", { qty: r.qty })} = {rupees(r.amount)}</b></p> : null}
      {r.similar && <p className="tr-iv-note">{t("similar", { other: r.similar.with, corr: r.similar.corr })}</p>}
      {(lang === "en" ? r.note_en || r.note : r.note) && <p className="tr-iv-note">{lang === "en" ? r.note_en || r.note : r.note}</p>}
      <Reasons lang={lang} reasons={r.reasons} open={open} />
      {actions && <div className="tr-iv-actions">{actions}</div>}
    </article>
  );
}
