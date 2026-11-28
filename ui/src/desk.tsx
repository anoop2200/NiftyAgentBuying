import { ColumnDef } from "@tanstack/react-table";
import { money, num, usePoll } from "./api";
import { CandleChart, Card, Meter, Table } from "./components";
import { PageActions, Tip } from "./shell";
import { LivePanel } from "./live";
import { BookCard } from "./book";

const cls = (n: number | null | undefined) => (n == null ? "" : n > 0 ? "ok" : n < 0 ? "bad" : "");
const hhmm = (t: number | string) => {
  const d = typeof t === "number" ? new Date(t * 1000) : new Date(t);
  return Number.isNaN(d.getTime()) ? String(t) : d.toTimeString().slice(0, 5);
};

function Tile({ label, value, sub, tone, tip }: { label: string; value: React.ReactNode; sub?: React.ReactNode; tone?: string; tip: string }) {
  return (
    <div className={"tile " + (tone ?? "")}>
      <div className="tile-lbl">{label}<Tip text={tip} /></div>
      <div className="tile-val">{value}</div>
      {sub != null && <div className="tile-sub">{sub}</div>}
    </div>
  );
}

const REGIME_TONE: Record<string, string> = { "QUIET-TREND": "ok", CHOP: "warn", "FAST-MOVE": "bad" };

function MarketStrip({ s }: { s: any }) {
  return (
    <div className="tiles">
      <Tile label="NIFTY" value={num(s.spot, 1)} tone={cls(s.chg)}
        sub={s.chg != null ? <span className={cls(s.chg)}>{s.chg > 0 ? "+" : ""}{num(s.chg, 1)} ({num(s.chg_pct, 2)}%)</span> : "prev close unknown"}
        tip="Index spot from the live feed, change against the previous session's close." />
      <Tile label="Regime (rules)" value={s.rule_regime ?? "–"} sub={s.rule_confidence != null ? `confidence ${num(s.rule_confidence)}` : "needs history"}
        tip={"The rule-based regime the risk engine uses. " + (s.rule_why ?? []).join(" · ")} />
      <Tile label="Regime (learned)" value={s.learned_regime ?? "–"} tone={REGIME_TONE[s.learned_regime] ?? ""}
        sub={s.learned_conf != null ? `prob ${num(s.learned_conf)}` : "model not loaded"}
        tip="The HMM learned from 15-minute bars (quiet trend / chop / fast move). History: strategies earn in QUIET-TREND and lose in FAST-MOVE." />
      <Tile label="ATM straddle" value={num(s.straddle, 1)} sub={s.implied_move_pct != null ? `implied move ±${num(s.implied_move_pct, 2)}%` : `ATM ${s.atm ?? "–"}`}
        tip="ATM call + put premium: the market's priced move to expiry. Implied move = straddle / spot." />
      <Tile label="ATM IV" value={s.atm_iv != null ? `${num(s.atm_iv, 1)}%` : "–"} sub={s.vix != null ? `India VIX ${num(s.vix, 2)}` : "VIX not subscribed"}
        tip="Average implied volatility of the ATM call and put from the option-chain snapshot. High IV makes bought options expensive." />
      <Tile label="PCR (OI)" value={num(s.pcr, 2)} tone={s.pcr == null ? "" : s.pcr > 1.3 ? "ok" : s.pcr < 0.7 ? "bad" : ""}
        sub="put OI / call OI" tip="Put/call open-interest ratio across the chain. Very high = heavy put writing (support); very low = heavy call writing (resistance)." />
      <Tile label="OI walls" value={s.call_wall ? <>{s.put_wall} – {s.call_wall}</> : "–"} sub={s.max_pain ? `max pain ${s.max_pain}` : "needs chain snapshot"}
        tip="Put wall = strike below spot with the most put OI (support); call wall = strike above with the most call OI (resistance). Max pain = expiry price where option buyers lose most." />
      <Tile label="Expiry" value={s.expiry ? s.expiry.slice(5) : "–"} sub={s.dte != null ? `${s.dte} day${s.dte === 1 ? "" : "s"} to expiry` : ""}
        tone={s.dte != null && s.dte <= 1 ? "warn" : ""} tip="Weekly expiry the platform trades. Signals near expiry (0-1 days) have done better in the history; premiums decay fastest there." />
    </div>
  );
}

function Positions({ rows }: { rows: any[] }) {
  return (
    <Table data={rows} empty="Flat: no open positions" columns={[
      { header: "Strategy", accessorKey: "strategy" }, { header: "Contract", accessorKey: "contract" }, { header: "Qty", accessorKey: "qty" },
      { header: "Entry", accessorKey: "entry", cell: (c) => num(c.getValue()) },
      { header: "Mark", accessorKey: "mark", cell: (c) => num(c.getValue()) },
      { header: "Stop → Target", id: "rng", cell: (c: any) => {
        const r = c.row.original; const span = r.target - r.stop;
        const pct = r.mark != null && span > 0 ? Math.max(0, Math.min(100, ((r.mark - r.stop) / span) * 100)) : null;
        return <div className="sttg"><span>{num(r.stop)}</span><div className="track"><div className={"fill " + (pct != null && pct < 25 ? "bad" : "ok")} style={{ width: (pct ?? 0) + "%" }} /></div><span>{num(r.target)}</span></div>;
      } },
      { header: "Unrealised", accessorKey: "upnl", cell: (c) => <span className={cls(c.getValue())}>{money(c.getValue())}</span> },
      { header: "Risk left", accessorKey: "risk_left", cell: (c) => money(c.getValue()) },
    ] as ColumnDef<any, any>[]} />
  );
}

function Strategies({ rows }: { rows: any[] }) {
  return (
    <Table data={rows} empty="No strategies loaded" columns={[
      { header: "Strategy", accessorKey: "name" }, { header: "Mode", accessorKey: "mode" },
      { header: "State", accessorKey: "state", cell: (c) => <span className={c.getValue() === "warming" ? "warn" : c.getValue() === "in_position" ? "ok" : ""}>{c.getValue()}</span> },
      { header: "Day P&L", accessorKey: "day_pnl", cell: (c) => <span className={cls(c.getValue())}>{money(c.getValue())}</span> },
      { header: "Trades", id: "t", cell: (c: any) => `${c.row.original.trades} (${c.row.original.wins} won)` },
      { header: "R today", accessorKey: "r_today", cell: (c) => <span className={cls(c.getValue())}>{num(c.getValue())}</span> },
      { header: () => <>Edge<Tip text="From the nightly drift check: FALLING = recent results clearly below the reference period; WATCH = slipping; stable = no change." /></>,
        accessorKey: "edge", cell: (c) => <span className={c.getValue() === "FALLING" ? "bad" : c.getValue() === "WATCH" ? "warn" : ""}>{c.getValue() ?? "–"}</span> },
      { header: () => <>Regime fit<Tip text="Allocator weight for this strategy in the current learned regime (1 = full size, 0 = history says skip). Shown for information; it does not size trades." /></>,
        accessorKey: "regime_weight", cell: (c) => { const w = c.getValue<number | null>(); return w == null ? "–" : <span className={w >= 0.8 ? "ok" : w === 0 ? "bad" : "warn"}>{num(w)}</span>; } },
    ] as ColumnDef<any, any>[]} />
  );
}

function Signals({ rows, filter }: { rows: any[]; filter: any }) {
  return (
    <Table data={rows} empty="No signals yet today" columns={[
      { header: "Time", accessorKey: "ts", cell: (c) => hhmm(c.getValue()) },
      { header: "Strategy", accessorKey: "strategy" },
      { header: "Contract", id: "k", cell: (c: any) => String(c.row.original.signal_id).split(":")[1] ?? "" },
      { header: "Decision", accessorKey: "outcome", cell: (c) => <span className={c.getValue() === "SUBMITTED" ? "ok" : "muted"}>{c.getValue()}</span> },
      { header: () => <>Model<Tip text={"Take/skip model: probability the signal reaches its target; TAKE when above the base rate. " +
        (filter?.active ? "The filter is ON on this desk: SKIP signals are not traded (logged as ML_SKIP)." : "Recorded only on this desk: it does not skip trades here.")} /></>,
        id: "m", cell: (c: any) => { const r = c.row.original; return r.p_win == null ? "–" : <span className={r.model_take ? "ok" : "bad"}>{r.model_take ? "TAKE" : "SKIP"} {num(r.p_win)}</span>; } },
      { header: "Regime", accessorKey: "hmm_state", cell: (c) => c.getValue() ?? "–" },
      { header: "Why", id: "w", cell: (c: any) => (c.row.original.reasons || []).join(", ") },
    ] as ColumnDef<any, any>[]} />
  );
}

function RiskCard({ r, t, f }: { r: any; t: any; f?: any }) {
  const wr = t.trades ? (t.wins / t.trades) * 100 : null;
  return (
    <Card title="Today & risk">
      <div className="kpis">
        <div><span className="lbl">P&L</span><b className={cls(t.day_pnl)}>{money(t.day_pnl)}</b></div>
        <div><span className="lbl">R</span><b className={cls(t.r)}>{num(t.r)}</b></div>
        <div><span className="lbl">Trades</span><b>{t.trades}</b></div>
        <div><span className="lbl">Win rate</span><b>{wr == null ? "–" : `${wr.toFixed(0)}%`}</b></div>
        <div><span className="lbl">Signals</span><b>{t.signals}</b></div>
        <div><span className="lbl">{f?.active ? "ML skipped" : "Model skips"}<Tip text={f?.active ? `Take/skip filter ON since ${f.since}: ${f.reason}` : "Signals the take/skip model would have skipped (recorded only, the filter is off here)."} /></span><b>{f?.active ? t.ml_skipped : t.model_skips}</b></div>
      </div>
      <Meter label="Daily loss" used={r.usage.daily_loss_pct} limit={r.limits.daily_loss_pct} />
      <Meter label="Open planned risk" used={r.usage.open_risk_pct} limit={r.limits.aggregate_open_risk_pct} />
      <Meter label="Premium deployed" used={r.usage.premium_pct} limit={r.limits.premium_deployed_pct} />
      <Meter label="Concurrent positions" used={r.usage.concurrent} limit={r.limits.max_concurrent} unit="" />
      <p className="muted small">Sizing equity {money(r.equity)}. Meters turn amber at 60% and red at 85% of a limit.</p>
    </Card>
  );
}

export function Desk({ plane }: { plane: "PAPER" | "GATED" }) {
  const { data: d, err } = usePoll<any>(`/desk?plane=${plane}`, 3000);
  if (err && !d) return <p className="bad">{err}</p>;
  if (!d) return <p className="muted">Loading…</p>;
  const s = d.strip;
  const levels = [s.call_wall && { price: s.call_wall, color: "--bad", title: "call wall" },
    s.put_wall && { price: s.put_wall, color: "--ok", title: "put wall" },
    s.max_pain && { price: s.max_pain, color: "--warn", title: "max pain" }].filter(Boolean) as any[];
  return (
    <div className="desk">
      <MarketStrip s={s} />
      <div className="desk-row">
        <Card title="NIFTY intraday">{s.bars.length ? <CandleChart bars={s.bars} levels={levels} /> : <p className="muted">No bars yet: the chart fills once the session starts.</p>}</Card>
        <RiskCard r={d.risk} t={d.totals} f={d.ml_filter} />
      </div>
      <Card title={`Open positions (${d.positions.length})`}><Positions rows={d.positions} /></Card>
      <BookCard b={d.book} />
      <div className="desk-row even">
        <Card title="Strategies today"><Strategies rows={d.strategies} /></Card>
        <Card title={`Signals today (${d.totals.signals})`}><Signals rows={d.signals} filter={d.ml_filter} /></Card>
      </div>
    </div>
  );
}

export function PaperDeskPage() {
  return <><PageActions page="desk" /><Desk plane="PAPER" /></>;
}

export function LiveDeskPage() {
  return (
    <>
      <PageActions page="live" />
      <div className="shadow-note"><b>Shadow mode.</b> Real market data and real broker checks; every order is validated and journaled but
        <b> nothing is transmitted</b>. The positions below are the gated plane: what live trading would hold.</div>
      <LivePanel />
      <Desk plane="GATED" />
    </>
  );
}
