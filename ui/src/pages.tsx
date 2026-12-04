import { useMemo, useState } from "react";
import { ColumnDef } from "@tanstack/react-table";
import { api, money, num, usePoll } from "./api";
import { BarChart, CandleChart, Card, EquityChart, Meter, Stat, Table } from "./components";
import { Tip } from "./shell";

const pnlCls = (n: number) => (n > 0 ? "ok" : n < 0 ? "bad" : "");

/* ------------------------------------------------------------------ Home */
export function Home() {
  const { data: h, err } = usePoll<any>("/home");
  const { data: r } = usePoll<any>("/risk");
  const { data: p } = usePoll<any[]>("/paper");
  if (err && !h) return <p className="bad">{err}</p>;
  if (!h) return <p className="muted">Loading…</p>;
  const dayPnl = (p ?? []).reduce((a, x) => a + x.day_pnl, 0);
  return (
    <div className="grid">
      <Card title="Safe to shut down" tone={h.safe_to_shut_down ? "ok" : "bad"}>
        {h.safe_to_shut_down ? <b>✔ Safe to shut down</b> : <><b>Not yet — outstanding:</b><ul>{h.outstanding.map((o: string) => <li key={o}>{o}</li>)}</ul></>}
        {h.warning && <p className="warn">⚠ {h.warning}</p>}
      </Card>
      <Card title="Trading status" tone={h.live_allowed ? "ok" : "warn"}>
        <Stat label="Mode" value={h.mode} />
        <Stat label="Handover" value={h.handover} />
        <Stat label="Live allowed" value={h.live_allowed ? "yes" : "no"} tone={h.live_allowed ? "ok" : "warn"} />
        {!h.live_allowed && <p className="muted">Because: {h.live_blocked_because}</p>}
        <Stat label="Kill" value={h.kill.hard ? "HARD STOP" : h.kill.soft ? "soft stop" : "off"} tone={h.kill.soft ? "bad" : "ok"} />
      </Card>
      <Card title="Today (paper, all strategies)">
        <Stat label="P&L" value={<span className={pnlCls(dayPnl)}>{money(dayPnl)}</span>} />
        {r && <>
          <Meter label="Daily loss" used={r.usage.daily_loss_pct} limit={r.limits.daily_loss_pct} />
          <Meter label="Open planned risk" used={r.usage.open_risk_pct} limit={r.limits.aggregate_open_risk_pct} />
          <Meter label="Premium deployed" used={r.usage.premium_pct} limit={r.limits.premium_deployed_pct} />
          <Meter label="Concurrent positions" used={r.usage.concurrent} limit={r.limits.max_concurrent} unit="" />
        </>}
      </Card>
      <Card title="Open positions">
        <Table data={(p ?? []).filter((x) => x.position).map((x) => ({ s: x.name, ...x.position }))}
          columns={[{ header: "Strategy", accessorKey: "s" }, { header: "Contract", accessorKey: "contract" },
            { header: "Qty", accessorKey: "qty" }, { header: "Entry", accessorKey: "entry", cell: (c) => num(c.getValue<number>()) },
            { header: "Stop", accessorKey: "stop", cell: (c) => num(c.getValue<number>()) },
            { header: "Target", accessorKey: "target", cell: (c) => num(c.getValue<number>()) },
            { header: "Mark", accessorKey: "mark", cell: (c) => num(c.getValue<number>()) }] as ColumnDef<any, any>[]}
          empty="Flat" />
      </Card>
      <Card title="Run Sheet">
        <ul className="runsheet">{h.runsheet.map((s: any) => (
          <li key={s.id} className={"st-" + s.status}><span>{s.id}</span><span>{s.status}{s.note ? ` — ${s.note}` : ""}</span></li>))}</ul>
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------------ Market */
export function Market() {
  const { data: m } = usePoll<any>("/market", 5000);
  if (!m) return <p className="muted">Loading…</p>;
  if (!m.regime) return <Card title="Regime"><p className="muted">{m.note}</p></Card>;
  return (
    <div className="grid">
      <Card title={`Regime: ${m.regime}`} tone={m.unknown ? "warn" : undefined}>
        <Stat label="Spot" value={num(m.spot)} /><Stat label="Confidence" value={num(m.confidence)} />
        <Stat label="Stability" value={num(m.stability)} /><Stat label="Data quality" value={num(m.data_quality)} />
        {m.unknown && <p className="warn">Unknown / low-confidence regime: the risk engine will veto single-lot entries.</p>}
        <p className="muted">{(m.why ?? []).join(" · ")}</p>
      </Card>
      <Card title="Dimensions (direction / strength)">
        <Table data={Object.entries(m.dims).map(([k, d]: any) => ({ k, ...d }))}
          columns={[{ header: "Dim", accessorKey: "k" }, { header: "State", accessorKey: "state" },
            { header: "Direction", accessorKey: "direction", cell: (c) => num(c.getValue<number | null>()) },
            { header: "Strength", accessorKey: "strength", cell: (c) => num(c.getValue<number>(), 0) },
            { header: "Quality", accessorKey: "quality", cell: (c) => num(c.getValue<number>()) }] as ColumnDef<any, any>[]} />
      </Card>
      <Card title="Index (3-minute)"><CandleChart bars={m.bars} /></Card>
    </div>
  );
}

/* ------------------------------------------------------------------ Option chain */
export function Chain() {
  const { data: c } = usePoll<any>("/chain", 3000);
  if (!c) return <p className="muted">Loading…</p>;
  const cell = (side: "CE" | "PE") => (x: any) => { const q = x.row.original[side]; return q ? <span className={q.held ? "held" : ""}>{num(q.bid)} / {num(q.ask)}</span> : "–"; };
  return (
    <Card title={`Option chain — spot ${num(c.spot)}${c.straddle ? ` · ATM straddle ${num(c.straddle)}` : ""}`}>
      <Table data={c.rows}
        columns={[
          { header: "CE OI", id: "coi", cell: (x: any) => x.row.original.CE?.oi ?? "–" },
          { header: "CE IV", id: "civ", cell: (x: any) => num(x.row.original.CE?.iv, 1) },
          { header: "CE Δ", id: "cd", cell: (x: any) => num(x.row.original.CE?.delta, 2) },
          { header: "CE bid/ask", id: "ce", cell: cell("CE") },
          { header: "CE LTP", id: "cel", cell: (x: any) => num(x.row.original.CE?.ltp) },
          { header: "Strike", accessorKey: "strike", cell: (x: any) => <b className={x.row.original.atm ? "atm" : x.row.original.grid ? "grid" : ""}>{x.getValue()}</b> },
          { header: "PE LTP", id: "pel", cell: (x: any) => num(x.row.original.PE?.ltp) },
          { header: "PE bid/ask", id: "pe", cell: cell("PE") },
          { header: "PE Δ", id: "pd", cell: (x: any) => num(x.row.original.PE?.delta, 2) },
          { header: "PE IV", id: "piv", cell: (x: any) => num(x.row.original.PE?.iv, 1) },
          { header: "PE OI", id: "poi", cell: (x: any) => x.row.original.PE?.oi ?? "–" }] as ColumnDef<any, any>[]} />
      <p className="muted">{c.note}{c.pcr != null ? ` · PCR ${c.pcr}` : ""}{c.snapshot_ts ? ` · snapshot ${c.snapshot_ts}` : ""}. ATM highlighted; 100-grid strikes bold; strikes with positions marked.</p>
    </Card>
  );
}

/* ------------------------------------------------------------------ Strategies + Paper Desk */
export function Strategies() {
  const { data: s } = usePoll<any>("/strategies", 5000);
  if (!s) return <p className="muted">Loading…</p>;
  return (
    <Card title={`Strategy registry — ${s.trials} trials ever tried`}>
      <Table data={Object.entries(s.modes).map(([v, m]) => ({ version: v, mode: m, probation: s.probation[v]?.trades ?? "" }))}
        columns={[{ header: "Version", accessorKey: "version" }, { header: "Mode", accessorKey: "mode" },
          { header: "Probation trades (of 30)", accessorKey: "probation" }] as ColumnDef<any, any>[]} />
    </Card>
  );
}

export function PaperDesk() {
  const { data: p } = usePoll<any[]>("/paper", 3000);
  if (!p) return <p className="muted">Loading…</p>;
  return (
    <div className="grid">{p.map((x) => (
      <Card key={x.version} title={`${x.name} · ${x.version}`}>
        <Stat label="State" value={x.state} tone={x.state === "not_warm" ? "warn" : undefined} />
        <Stat label="Day P&L" value={<span className={pnlCls(x.day_pnl)}>{money(x.day_pnl)}</span>} />
        <Stat label="Virtual equity" value={money(x.equity)} />
        <details><summary>Instances ({Object.values(x.instances).filter(Boolean).length}/{Object.keys(x.instances).length} warm)</summary>
          <ul>{Object.entries(x.instances).map(([k, w]) => <li key={k}>{k}: {w ? "warm" : "NOT WARM"}</li>)}</ul></details>
        <h4>Today's paper trades</h4>
        <Table data={x.trades} columns={[{ header: "Contract", accessorKey: "contract" },
          { header: "Net", accessorKey: "net", cell: (c) => money(c.getValue<number>()) },
          { header: "R", accessorKey: "r", cell: (c) => num(c.getValue<number>()) },
          { header: "Exit", accessorKey: "reason" }] as ColumnDef<any, any>[]} empty="No trades yet" />
        <h4>Decisions & skipped signals</h4>
        <Table data={[...x.decisions, ...x.missed.map((m: any) => ({ ...m, outcome: "MISSED", reasons: [m.reason] }))]}
          columns={[{ header: "Signal", accessorKey: "signal" }, { header: "Outcome", accessorKey: "outcome" },
            { header: "Reasons", id: "r", cell: (c: any) => (c.row.original.reasons ?? []).join(", ") }] as ColumnDef<any, any>[]} empty="None" />
      </Card>))}
    </div>
  );
}

/* ------------------------------------------------------------------ Approvals */
export function Approvals() {
  const { data: a, reload } = usePoll<Record<string, string>>("/approvals", 4000);
  const act = async (v: string, action: string) => { await api(`/approvals/${v}/${action}`, "POST"); reload(); };
  return (
    <Card title="Promotion proposals (owner approval required)">
      {a && Object.keys(a).length ? Object.keys(a).map((v) => (
        <div key={v} className="row"><b>{v}</b>
          <span><button onClick={() => act(v, "approve")}>Approve → probation</button>{" "}
            <button className="secondary" onClick={() => act(v, "reject")}>Reject</button>{" "}
            <button className="secondary" onClick={() => act(v, "keep_paper")}>Keep in paper</button></span></div>))
        : <p className="muted">No pending proposals.</p>}
      <p className="muted">Handover control and the evidence/adequacy panel per proposal arrive with live wiring.</p>
    </Card>
  );
}

/* ------------------------------------------------------------------ Reports */
export function Reports() {
  const { data: r } = usePoll<any>("/reports/daily", 10000);
  if (!r) return <p className="muted">Loading…</p>;
  const sect = (title: string, x: any) => (
    <Card title={title}>
      <Stat label="Trades" value={x.total.trades} /><Stat label="Gross" value={money(x.total.gross)} />
      <Stat label="Costs" value={money(x.total.costs)} /><Stat label="Net" value={<span className={pnlCls(x.total.net)}>{money(x.total.net)}</span>} />
      <Stat label="Win rate" value={(x.total.win_rate * 100).toFixed(0) + "%"} />
      <Table data={Object.entries(x.by_strategy).map(([k, v]: any) => ({ k, ...v }))}
        columns={[{ header: "Strategy", accessorKey: "k" }, { header: "Trades", accessorKey: "trades" },
          { header: "Net", accessorKey: "net", cell: (c) => money(c.getValue<number>()) }] as ColumnDef<any, any>[]} empty="No strategies traded" />
    </Card>);
  return (
    <div className="grid">
      {sect("Live plane", r.live)}{sect("Paper plane", r.paper)}
      <Card title="Capital usage (paper portfolio)">
        {Object.entries(r.capital.paper).map(([k, c]: any) => (<div key={k}>
          <Stat label="Peak premium" value={`${money(c.peak_premium)} (${num(c.peak_premium_pct, 0)}% of equity)`} />
          <Stat label="Peak positions" value={c.peak_positions} /><Stat label="Peak open risk" value={money(c.peak_open_risk)} />
          <Stat label="Time in market" value={num(c.time_in_market_pct, 0) + "%"} /></div>))}
      </Card>
      <Card title="Combined portfolio under the Gate (paper trades replayed through the aggregate limits)">
        {r.combined_gate ? <>
          <Stat label="Paper trades / admitted / skipped" value={`${r.combined_gate.trades} / ${r.combined_gate.admitted} / ${r.combined_gate.skipped}`} />
          <Stat label="Net, all paper trades" value={money(r.combined_gate.net_all_paper)} />
          <Stat label="Net under the Gate" value={<span className={pnlCls(r.combined_gate.net_under_gate)}>{money(r.combined_gate.net_under_gate)}</span>} />
          <Stat label="Cost of the limits" value={money(r.combined_gate.cost_of_limits)} />
          <Stat label="Peak deployed" value={`${money(r.combined_gate.peak_deployed)} (${num(r.combined_gate.peak_deployed_pct, 0)}% of equity)`} />
          <p className="muted">Skipped by: {Object.entries(r.combined_gate.skipped_by_reason).map(([k, v]) => `${k} ×${v}`).join(", ") || "nothing"} · {r.combined_gate.assumptions.join("; ")}</p>
        </> : <p className="muted">No paper trades today.</p>}
        {r.context?.gated_plane && <p className="muted">Gated plane (simulated, shared account): equity {money(r.context.gated_plane.equity)}, {r.context.gated_plane.trades} trade(s), net {money(r.context.gated_plane.net)}</p>}
      </Card>
      <Card title="Skipped signals (cost of the limits)">
        <Table data={Object.entries(r.skipped).map(([reason, n]) => ({ reason, n }))}
          columns={[{ header: "Reason", accessorKey: "reason" }, { header: "Count", accessorKey: "n" }] as ColumnDef<any, any>[]} empty="None" />
      </Card>
      <Card title="Context"><pre>{JSON.stringify(r.context, null, 1)}</pre></Card>
    </div>
  );
}

/* ------------------------------------------------------------------ Risk */
export function Risk() {
  const { data: r } = usePoll<any>("/risk", 3000);
  if (!r) return <p className="muted">Loading…</p>;
  return (
    <div className="grid">
      <Card title="Limits and usage">
        <Meter label="Daily loss" used={r.usage.daily_loss_pct} limit={r.limits.daily_loss_pct} />
        <Meter label="Open planned risk" used={r.usage.open_risk_pct} limit={r.limits.aggregate_open_risk_pct} />
        <Meter label="Premium deployed" used={r.usage.premium_pct} limit={r.limits.premium_deployed_pct} />
        <Meter label="Concurrent" used={r.usage.concurrent} limit={r.limits.max_concurrent} unit="" />
        <p className="muted">Per-trade ceiling {r.limits.per_trade_pct}% · weekly {r.limits.weekly_loss_pct}% · drawdown pause {r.limits.drawdown_pause_pct}%</p>
      </Card>
      <Card title="Rejections / skipped (recent)"><Table data={[...r.skipped].reverse()}
        columns={[{ header: "Strategy", accessorKey: "strategy" }, { header: "Plane", accessorKey: "plane" }, { header: "Reason", accessorKey: "reason" }] as ColumnDef<any, any>[]} empty="None" /></Card>
    </div>
  );
}

/* ------------------------------------------------------------------ Settings */
const HELP: Record<string, string> = {
  "risk.per_trade_pct": "Most of the sizing equity one trade may lose at its stop. Lowering applies now; raising waits for the next session.",
  "risk.daily_loss_pct": "Entries stop for the day once the day's loss reaches this share of equity.",
  "risk.weekly_loss_pct": "Entries stop for the week at this loss.",
  "risk.drawdown_pause_pct": "Trading pauses when equity falls this far from its peak.",
  "risk.aggregate_open_risk_pct": "Combined stop-loss risk of all open positions.",
  "risk.premium_deployed_pct": "Share of equity that may sit in option premium at once.",
  "risk.max_concurrent": "Most positions open at the same time.",
  "capital.equity": "The money the platform sizes against. It is lowered automatically to the broker's available balance; raising it is your call.",
  "calendar.holidays": "Exchange holidays, YYYY-MM-DD, comma-separated. Past ones fill in automatically from Dhan history; add next year's NSE list yourself.",
  "instrument.freeze_qty": "NSE order freeze quantity for NIFTY. Orders above it are split.",
  "instrument.freeze_qty_confirmed": "Set true after checking the latest NSE circular.",
  "dhan.access_token": "Paste it on the Live desk instead: it is validated there first.",
  "window.entry_start": "No new entries before this time.", "window.entry_end": "No new entries after this time.",
  "window.flat_by": "All positions closed by this time; must be before the broker's auto square-off.",
  "lab.auto_generate": "Let the Lab start new paper trials of generated strategies by itself.",
  "telegram.enabled": "Send trade and health alerts to Telegram (off until you turn it on).",
  "telegram.daily_report": "Send the 15:30 daily P&L report (all paper books, by strategy) to Telegram. Works on its own, even with alerts off.",
  "lab.paper_strategies": "Off = only the Strategy Book (U1, PB, Q1-Q8, N1-N8) paper-trades; the Lab's strategies and the sample strategy stay idle. Takes effect at the next start.",
  "book.enabled": "Paper-trade the Strategy Book (U1, PB, Q1-Q8) and the parallel set (N1-N8) in the live session.",
};

export function Settings() {
  const { data: s, reload } = usePoll<Record<string, any>>("/settings", 10000);
  const [msg, setMsg] = useState("");
  const [q, setQ] = useState("");
  const [edit, setEdit] = useState<Record<string, string>>({});
  if (!s) return <p className="muted">Loading…</p>;
  const save = async (k: string) => {
    let v: any = edit[k];
    try { v = JSON.parse(v); } catch { /* plain string */ }
    try {
      const r = await api(`/settings/${k}`, "PUT", { value: v });
      setMsg(`${k}: ${r.result === "queued" ? "loosening queued for the next session" : "applied"}`); setEdit({ ...edit, [k]: "" }); reload();
    } catch (e: any) { setMsg(`${k}: ${e.message}`); }
  };
  const groups: Record<string, [string, any][]> = {};
  Object.entries(s).filter(([k]) => !q || k.includes(q.toLowerCase())).forEach(([k, v]) => { (groups[k.split(".")[0]] ??= []).push([k, v]); });
  return (
    <Card title="Settings">
      <p className="muted small">Secrets are masked. Tightening a risk limit applies at once; loosening one waits for the next session.</p>
      <input placeholder="Filter settings…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Filter settings" />
      {msg && <p className="ok">{msg}</p>}
      {Object.entries(groups).map(([g, rows]) => (
        <details key={g} open={!!q || g === "risk" || g === "capital"}>
          <summary>{g} ({rows.length})</summary>
          <div className="tablewrap"><table><tbody>{rows.map(([k, v]) => (
            <tr key={k}><td>{k}{HELP[k] && <Tip text={HELP[k]} />}</td><td className="mono">{JSON.stringify(v)}</td>
              <td className="nowrap"><input value={edit[k] ?? ""} placeholder="new value" onChange={(e) => setEdit({ ...edit, [k]: e.target.value })} />{" "}
                <button className="sm" onClick={() => save(k)} disabled={!edit[k]}>Save</button></td></tr>))}</tbody></table></div>
        </details>))}
    </Card>
  );
}

/* ------------------------------------------------------------------ System */
export function System() {
  const { data: s } = usePoll<any>("/system", 5000);
  if (!s) return <p className="muted">Loading…</p>;
  return (
    <div className="grid">
      <Card title="Health" tone={s.audit_ok && s.feed.ok ? "ok" : "warn"}>
        <Stat label="Audit chain" value={s.audit_ok ? "intact" : `BROKEN at #${s.audit_first_bad}`} tone={s.audit_ok ? "ok" : "bad"} />
        <Stat label="Feed" value={s.feed.ok ? "healthy" : "unhealthy"} tone={s.feed.ok ? "ok" : "warn"} />
        <Stat label="Feed connections (max 2 used)" value={s.feed.connections} />
        <Stat label="Ticks / quarantined" value={`${s.ticks} / ${s.bad_ticks}`} />
      </Card>
      <Card title="Audit log (recent)"><Table data={[...s.audit_recent].reverse()}
        columns={[{ header: "#", accessorKey: "seq" }, { header: "Kind", accessorKey: "kind" }, { header: "Actor", accessorKey: "actor" },
          { header: "Payload", id: "p", cell: (c: any) => JSON.stringify(c.row.original.payload).slice(0, 90) }] as ColumnDef<any, any>[]} /></Card>
      {s.backfill && <Card title="Backfill"><pre>{JSON.stringify(s.backfill, null, 1)}</pre></Card>}
    </div>
  );
}

/* ------------------------------------------------------------------ consolidated pages (desk redesign) */
export function MarketPage() {
  return <div className="stack"><Market /><Chain /></div>;
}

export function StrategiesPage() {
  return <div className="stack"><Approvals /><Strategies /></div>;
}

export function SystemPage() {
  const { data: h } = usePoll<any>("/home", 5000);
  return (
    <div className="stack">
      {h && <div className="grid">
        <Card title="Safe to shut down" tone={h.safe_to_shut_down && !h.research?.length ? "ok" : "warn"}>
          {h.research?.length ? <p className="warn">Research running: {h.research.map((j: any) => j.kind).join(", ")}</p> : null}
          {h.safe_to_shut_down ? <b>Run sheet complete</b> : <><b>Outstanding:</b><ul>{h.outstanding.map((o: string) => <li key={o}>{o}</li>)}</ul></>}
        </Card>
        <Card title="Run sheet">
          <ul className="runsheet">{h.runsheet.map((s: any) => (
            <li key={s.id} className={"st-" + s.status}><span>{s.id}</span><span>{s.status}{s.note ? ` — ${s.note}` : ""}</span></li>))}</ul>
        </Card>
      </div>}
      <System />
    </div>
  );
}
