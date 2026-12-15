// Invest Guide: live pipeline (price scan -> deep analysis -> advice) with progress, time left and what runs in the background.
import { StatusPill } from "../kit";
import type { PillState } from "../kit";
import { Btn, Card } from "../calibration/ui";
import { ago, banner, clock, etaText, nextRunText, pick, span, toneMark, type Activity, type Lang, type Stage } from "./investView";
import { makeT } from "./investText";

const PILL: Record<string, PillState> = { run: "live", ok: "armed", err: "offline", idle: "closed" };

function Bar({ percent, label }: { percent: number; label: string }) {
  const p = Math.max(0, Math.min(100, Math.round(percent)));
  return <progress className="tr-iv-bar" max={100} value={p} aria-label={`${label} ${p}%`}>{p}%</progress>;
}

function StageRow({ lang, s }: { lang: Lang; s: Stage }) {
  const t = makeT(lang);
  const note = s.status === "run" ? `${t("left")} ${etaText(s.eta_s, lang)}` : s.status === "done" ? `${t("took")} ${span(s.took_s)}` : s.status === "wait" ? `${t("about")} ${etaText(s.eta_s, lang)}` : t("stage_failed");
  return (
    <li className={`tr-iv-stage ${s.status}`}>
      <div className="tr-iv-stage-top">
        <span className="tr-iv-mark" aria-hidden="true">{toneMark(s.status)}</span>
        <b>{pick(s.label, lang)}</b>
        <span className="tr-iv-count">{s.done} / {s.total}</span>
      </div>
      <Bar percent={s.percent} label={pick(s.label, lang)} />
      <div className="tr-iv-stage-note">
        <span>{note}</span>
        {s.status === "run" && s.current && <span className="tr-iv-current">{t("now_on")} {s.current}</span>}
      </div>
    </li>
  );
}

export default function ActivityPanel({ lang, a, problem, busy, onScan, onReview }: { lang: Lang; a: Activity | null; problem: string; busy: boolean; onScan: () => void; onReview: () => void }) {
  const t = makeT(lang);
  const b = banner(a);
  const running = !!a?.running;
  const now = a?.now ?? Date.now() / 1000;
  const f = a?.fresh;
  const log = [...(a?.log || [])].reverse().slice(0, 8);
  return (
    <Card
      title={<span className="tr-iv-title">{t("pipe_title")} <StatusPill state={PILL[b.kind]}>{pick(b.title, lang)}</StatusPill></span>}
      right={<span className="tr-iv-buttons"><Btn small disabled={busy || running || !!problem} onClick={onReview}>{t("review_btn")}</Btn><Btn small primary disabled={busy || running || !!problem} onClick={onScan} title={t("scan_hint")}>{t("scan_btn")}</Btn></span>}
    >
      {problem && <p className="tr-iv-problem" role="alert"><span aria-hidden="true">✕</span> {problem}</p>}
      {a?.job ? (
        <>
          <p className="tr-iv-job"><b>{pick(a.label, lang)}</b> · {t("elapsed")} {span(a.elapsed_s)}{running && <> · {t("time_left")} <b>{etaText(a.eta_s, lang)}</b>{a.finish_at ? ` · ${t("done_by")} ${clock(a.finish_at)}` : ""}</>}</p>
          <Bar percent={a.percent} label={t("overall")} />
          <p className="tr-iv-overall">{t("overall")}: {a.percent}%</p>
          <ol className="tr-iv-stages">{a.stages.map((s) => <StageRow key={s.key} lang={lang} s={s} />)}</ol>
          {a.error && <p className="tr-iv-problem" role="alert"><span aria-hidden="true">✕</span> {a.error}</p>}
        </>
      ) : !problem && <p className="tr-iv-idle">{t("idle_text")}</p>}
      <h4 className="tr-iv-sub">{t("background")}</h4>
      <ul className="tr-iv-facts">
        <li><span>{t("next_run")}</span><b>{nextRunText(a?.next_run ?? null, lang)}</b></li>
        <li><span>{t("prices_at")}</span><b>{ago(f?.prices_at, now, lang)}{f?.stocks_ok != null ? ` · ${f.stocks_ok}/${f.stocks_total}` : ""}</b></li>
        <li><span>{t("ranking_at")}</span><b>{ago(f?.ranking_at, now, lang)}</b></li>
        <li><span>{t("advice_at")}</span><b>{ago(f?.advice_at, now, lang)}</b></li>
        <li><span>{t("telegram")}</span><b>{a?.telegram ? `${a.telegram.time}: ${a.telegram.ok ? t("tg_ok") : `${t("tg_fail")} ${a.telegram.note}`}` : "-"}</b></li>
      </ul>
      {log.length > 0 && (
        <>
          <h4 className="tr-iv-sub">{t("log_title")}</h4>
          <ul className="tr-iv-log">
            {log.map((e, i) => <li key={`${e.ts}${i}`} className={e.tone}><span className="tr-iv-time">{clock(e.ts)}</span> <span aria-hidden="true">{toneMark(e.tone)}</span> {e[lang] || e.en}</li>)}
          </ul>
        </>
      )}
    </Card>
  );
}
