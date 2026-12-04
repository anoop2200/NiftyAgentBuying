import { ColumnDef } from "@tanstack/react-table";
import { money, num } from "./api";
import { Card, Stat, Table } from "./components";
import { Tip } from "./shell";

const cls = (n: number | null | undefined) => (n == null ? "" : n > 0 ? "ok" : n < 0 ? "bad" : "");
const stCls = (s: string) => (s === "in position" ? "ok" : s === "choosing option" ? "warn" : s === "watching" ? "" : "muted");

/** Paper desk: the 10 Strategy Book strategies (spec U1, PB, Q1-Q8), one trade per strategy per day, paper only. */
export function BookCard({ b }: { b: any }) {
  if (!b) return null;
  const t = b.totals;
  return (
    <Card title={<>Strategy book + parallel set: paper ({t.trades} trade{t.trades === 1 ? "" : "s"}, {t.open} open)
      <Tip text="Eighteen rule-based strategies: the Strategy Book (U1, PB, Q1-Q8) and the parallel set (N1-N8). Each reads the NIFTY index chart, buys one lot (65) of the option nearest its target premium, and exits on its own stop / trail / Supertrend flip, or at 15:15. Paper only: nothing is sent to the broker. Entries are filled at the open of the bar after the option is chosen, exactly as the backtest does, so paper and backtest results can be compared one to one." /></>}>
      <div className="kpis">
        <div><span className="lbl">Book P&L</span><b className={cls(t.pnl)}>{money(t.pnl)}</b></div>
        <div><span className="lbl">Trades</span><b>{t.trades}</b></div>
        <div><span className="lbl">Won</span><b>{t.wins}</b></div>
        <div><span className="lbl">Open</span><b>{t.open}</b></div>
      </div>
      {b.errors ? <p className="warn small">The book logged {b.errors} internal error(s): see live.log.</p> : null}
      <Table data={b.strategies} empty="Strategy book not loaded" columns={[
        { header: "Strategy", id: "n", cell: (c: any) => { const r = c.row.original; return <span>{r.name} <span className="muted">{r.sid}</span><Tip text={`${r.summary} Chart ${r.chart}, buys ${r.side === "CE" ? "a call" : "a put"} near ₹${r.target}. Exit: ${r.exit_text}`} /></span>; } },
        { header: () => <>Set<Tip text="Book = the Strategy Book (U1, PB, Q1-Q8). Parallel = the N1-N8 set: its own spec says it is for paper forward-testing only (it weakened from Jul 2025)." /></>,
          accessorKey: "set", cell: (c) => <span className={c.getValue() === "Parallel" ? "muted" : ""}>{c.getValue()}</span> },
        { header: "Status", accessorKey: "status", cell: (c) => <span className={stCls(c.getValue())}>{c.getValue()}</span> },
        { header: "Option", id: "o", cell: (c: any) => { const r = c.row.original, p = r.position || r.trade; return p ? `${p.strike} ${r.side} @ ${num(p.entry)} (${p.entry_time})` : "–"; } },
        { header: () => <>Stop<Tip text="Current stop on the option premium. ‘trailing’ once the trail has armed." /></>, id: "s",
          cell: (c: any) => { const p = c.row.original.position; return p ? <span>{num(p.stop)}{p.trailing ? <span className="ok"> trailing</span> : null}</span> : "–"; } },
        { header: "P&L", id: "p", cell: (c: any) => { const r = c.row.original; const v = r.position ? r.position.upnl : r.trade?.pnl; return v == null ? "–" : <span className={cls(v)}>{money(v)}{r.position ? " open" : ` ${r.trade.reason}`}</span>; } },
        { header: "Signals", id: "g", cell: (c: any) => (c.row.original.signals || []).map((s: any) => `${s.time} ${s.result}`).join("; ") || "–" },
      ] as ColumnDef<any, any>[]} />
    </Card>
  );
}

/** Lab: Strategy Book backtest on the Dhan history, spec validation trades and paper-vs-backtest parity. */
export function BookResearchCard({ r }: { r: any }) {
  if (!r) return (
    <Card title="Strategy book: backtest">
      <p className="muted">Not run yet. It runs after the close once the day's history is saved, or now with <code>python -m oba book-backtest</code>.</p>
    </Card>);
  const rows = Object.entries(r.stats || {}).map(([sid, s]: any) => ({ sid, ...s }));
  const val = r.validation || [];
  const okV = val.filter((v: any) => v.status === "MATCH").length, gaps = val.filter((v: any) => v.status === "DATA GAP");
  const cov = val.filter((v: any) => v.status !== "NOT COVERED" && v.status !== "DATA GAP").length;
  const par = r.parity || {};
  return (
    <Card title={<>Strategy book: backtest {r.from} … {r.to} ({r.sessions} sessions)
      <Tip text="The book and parallel strategies replayed on the cached Dhan 1-minute history with the specification's fills, exits and costs (₹85 floor). A short window: read it as a sanity check, not as proof of edge." /></>}
      tone={(r.stats?.ALL?.net ?? 0) < 0 ? "warn" : undefined}>
      <Table data={rows} columns={[
        { header: "Strategy", id: "n", cell: (c: any) => <span>{c.row.original.name} <span className="muted">{c.row.original.sid === "ALL" ? "" : c.row.original.sid}</span></span> },
        { header: "Trades", accessorKey: "trades" },
        { header: "Win rate", accessorKey: "win_rate", cell: (c) => c.getValue() == null ? "–" : `${Math.round(100 * c.getValue())}%` },
        { header: "Profit factor", accessorKey: "pf", cell: (c) => num(c.getValue()) },
        { header: "Net", accessorKey: "net", cell: (c) => <span className={cls(c.getValue())}>{money(c.getValue())}</span> },
        { header: "Worst drawdown", accessorKey: "max_dd", cell: (c) => money(c.getValue()) },
      ] as ColumnDef<any, any>[]} />
      <Stat label={<>Specification reference trades<Tip text="The specification lists one reference trade per strategy. Each one inside the cached history must be reproduced exactly: strike, times, prices, exit reason, P&L." /></>}
        value={`${okV} of ${cov} reproduced exactly${gaps.length ? `; ${gaps.length} blocked by missing option bars (${gaps.map((g: any) => g.sid).join(", ")}: signal, strike and entry match)` : ""}; ${val.length - cov - gaps.length} before the cached history`}
        tone={okV === cov ? "ok" : "bad"} />
      <Stat label={<>Paper vs backtest<Tip text="Every paper trade of a day in the history cache is compared with the backtest of that day; they should be identical." /></>}
        value={par.status === "NO PAPER TRADES" ? "no paper trades yet" : `${par.status}: ${par.checked - par.differs} of ${par.checked} identical`}
        tone={par.status === "DIFFERS" ? "bad" : par.status === "MATCH" ? "ok" : undefined} />
      {r.paper && <Stat label="Paper book so far" value={`${r.paper.trades} trades, ${money(r.paper.net)}`} />}
    </Card>
  );
}
