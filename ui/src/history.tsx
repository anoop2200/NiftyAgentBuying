import { useEffect, useMemo, useState } from "react";
import { ColumnDef } from "@tanstack/react-table";
import { api, money, num, usePoll } from "./api";
import { BarChart, Card, EquityChart, ScatterChart, Stat, Table } from "./components";
import { Dossier } from "./dossier";

type Filters = Record<string, string>;
const EXIT_REASONS = ["STOP", "TARGET", "SIGNAL_FLIP", "TIME_STOP", "FORCED_EXIT", "KILL"];

const todayISO = () => new Date().toISOString().slice(0, 10);
const daysAgo = (n: number) => new Date(Date.now() - n * 86400000).toISOString().slice(0, 10);
const monthStart = () => todayISO().slice(0, 8) + "01";

function qs(f: Filters, extra: Record<string, string> = {}) {
  const p = new URLSearchParams();
  Object.entries({ ...f, ...extra }).forEach(([k, v]) => v !== "" && v != null && p.set(k, v));
  const s = p.toString();
  return s ? "?" + s : "";
}

/* ---- column catalogue; selection + named views persist in localStorage (per-viewer convenience only) */
type Col = { key: string; label: string; fmt?: (v: any, r: any) => any };
const COLS: Col[] = [
  { key: "plane", label: "Plane" }, { key: "strategy", label: "Strategy" }, { key: "version", label: "Version" },
  { key: "leg", label: "Leg" }, { key: "contract", label: "Contract" }, { key: "moneyness", label: "Money" },
  { key: "entry_ts", label: "Entry time", fmt: (v) => String(v ?? "").slice(11, 19) }, { key: "exit_ts", label: "Exit time", fmt: (v) => String(v ?? "").slice(11, 19) },
  { key: "entry_px", label: "Entry px", fmt: (v) => num(v) }, { key: "exit_px", label: "Exit px", fmt: (v) => num(v) }, { key: "qty", label: "Qty" },
  { key: "gross", label: "Gross", fmt: (v) => money(v) }, { key: "costs", label: "Costs", fmt: (v) => money(v) },
  { key: "net", label: "Net", fmt: (v) => <span className={v > 0 ? "ok" : v < 0 ? "bad" : ""}>{money(v)}</span> },
  { key: "r", label: "R", fmt: (v) => num(v) }, { key: "planned_risk", label: "Planned risk", fmt: (v) => money(v) },
  { key: "realized_risk", label: "Realized risk", fmt: (v) => money(v) }, { key: "stop_initial", label: "Init stop", fmt: (v) => num(v) },
  { key: "stop_final", label: "Final stop", fmt: (v) => num(v) }, { key: "reason", label: "Exit" },
  { key: "hold_min", label: "Hold (m)", fmt: (v) => num(v, 1) }, { key: "mae", label: "MAE", fmt: (v) => num(v) },
  { key: "mfe", label: "MFE", fmt: (v) => num(v) }, { key: "entry_slip", label: "Entry slip", fmt: (v) => num(v) },
  { key: "exit_slip", label: "Exit slip", fmt: (v) => num(v) }, { key: "regime", label: "Regime" },
  { key: "dte", label: "DTE" }, { key: "anomalies", label: "Flags", fmt: (v) => (v?.length ? <span className="bad">{v.join(",")}</span> : "") },
];
const DEFAULT_COLS = ["plane", "strategy", "leg", "contract", "entry_ts", "net", "r", "reason", "hold_min", "regime", "anomalies"];
const safeGet = (k: string) => { try { return localStorage.getItem(k); } catch { return null; } };
const safeSet = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* storage blocked */ } };

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return <label className="field"><span>{label}</span>{children}</label>;
}

function FilterPanel({ f, set, presets, onPreset, onSave, onDelete }: {
  f: Filters; set: (k: string, v: string) => void; presets: Record<string, Filters>;
  onPreset: (name: string) => void; onSave: (name: string) => void; onDelete: (name: string) => void;
}) {
  const [name, setName] = useState("");
  const [sel, setSel] = useState("");
  const inp = (k: string, ph = "", type = "text") => <input type={type} value={f[k] ?? ""} placeholder={ph} onChange={(e) => set(k, e.target.value)} />;
  const range = (k: string) => <span className="pair">{inp(k + "_min", "min", "number")}{inp(k + "_max", "max", "number")}</span>;
  const sel1 = (k: string, opts: string[]) => <select value={f[k] ?? ""} onChange={(e) => set(k, e.target.value)}><option value="">Any</option>{opts.map((o) => <option key={o}>{o}</option>)}</select>;
  const preset = (label: string, from: string, to = "") => <button key={label} className="secondary" onClick={() => { set("date_from", from); set("date_to", to); }}>{label}</button>;
  return (
    <Card title="Filters">
      <div className="row"><span>
        <select value={sel} onChange={(e) => { setSel(e.target.value); if (e.target.value) onPreset(e.target.value); }}>
          <option value="">Saved presets…</option>{Object.keys(presets).map((p) => <option key={p}>{p}</option>)}</select>
        {sel && <button className="secondary" onClick={() => { onDelete(sel); setSel(""); }}>Delete</button>}</span>
        <span><input value={name} onChange={(e) => setName(e.target.value)} placeholder="Preset name" /> <button disabled={!name} onClick={() => { onSave(name); setName(""); }}>Save preset</button></span></div>
      <details open><summary>Time</summary>
        <div className="chips">{preset("Today", todayISO())}{preset("This week", daysAgo(7))}{preset("This month", monthStart())}{preset("All", "")}</div>
        <div className="fgrid">
          <Field label="From">{inp("date_from", "", "date")}</Field><Field label="To">{inp("date_to", "", "date")}</Field>
          <Field label="Entry hour">{range("hour")}</Field>
          <Field label="Weekday">{sel1("weekday", ["Mon", "Tue", "Wed", "Thu", "Fri"])}</Field>
          <Field label="Expiry day">{<select value={f.expiry_day ?? ""} onChange={(e) => set("expiry_day", e.target.value)}><option value="">Any</option><option value="1">Expiry day</option><option value="0">Other days</option></select>}</Field>
        </div></details>
      <details open><summary>What</summary>
        <div className="fgrid">
          <Field label="Plane">{<select value={f.plane ?? ""} onChange={(e) => set("plane", e.target.value)}><option value="">Both</option><option value="LIVE">Live</option><option value="PAPER">Paper</option><option value="GATED">Gated (simulated, shared account)</option></select>}</Field>
          <Field label="Strategy">{inp("strategy")}</Field><Field label="Version">{inp("version")}</Field>
          <Field label="Leg">{sel1("leg", ["CE", "PE"])}</Field><Field label="Contract">{inp("contract")}</Field>
          <Field label="Moneyness">{sel1("moneyness", ["ATM", "ITM1", "ITM2"])}</Field>
          <Field label="Days to expiry">{range("dte")}</Field><Field label="Signal sub-type">{inp("sub_type")}</Field>
        </div></details>
      <details><summary>Context (regime at entry)</summary>
        <div className="fgrid">
          <Field label="Regime">{inp("regime", "e.g. RANGE,STRONG_TREND_UP")}</Field>
          <Field label="Volatility state">{inp("vol_state", "expanding,quiet…")}</Field>
          <Field label="Confidence">{range("regime_conf")}</Field><Field label="Trend strength">{range("trend_strength")}</Field>
          <Field label="Unknown flag">{<select value={f.regime_unknown ?? ""} onChange={(e) => set("regime_unknown", e.target.value)}><option value="">Any</option><option value="1">Unknown</option><option value="0">Known</option></select>}</Field>
        </div></details>
      <details><summary>Outcome</summary>
        <div className="fgrid">
          <Field label="Outcome">{sel1("outcome", ["win", "loss", "breakeven"])}</Field>
          <Field label="Exit reason (comma = any)">{inp("reason", EXIT_REASONS.slice(0, 2).join(","))}</Field>
          <Field label="Net P&L">{range("net")}</Field><Field label="Gross P&L">{range("gross")}</Field>
          <Field label="R multiple">{range("r")}</Field><Field label="Holding (min)">{range("hold_min")}</Field>
        </div></details>
      <details><summary>Risk and quality</summary>
        <div className="fgrid">
          <Field label="Stop distance (₹)">{range("stop_distance")}</Field><Field label="Stop distance (%)">{range("stop_distance_pct")}</Field>
          <Field label="Realized risk (₹)">{range("realized_risk")}</Field><Field label="Planned risk (₹)">{range("planned_risk")}</Field>
          <Field label="Entry slippage">{range("entry_slip")}</Field><Field label="Exit slippage">{range("exit_slip")}</Field>
          <Field label="Order timeouts">{range("timeouts")}</Field><Field label="MAE">{range("mae")}</Field>
          <Field label="MFE">{range("mfe")}</Field><Field label="Capital deployed">{range("deployed")}</Field>
          <Field label="Anomalies only"><input type="checkbox" checked={f.anomaly === "1"} onChange={(e) => set("anomaly", e.target.checked ? "1" : "")} /></Field>
        </div></details>
      <Field label="Search trade / order tag, order id, signal, contract">{inp("q", "e.g. OBA-Pa-9")}</Field>
      <button className="secondary" onClick={() => Object.keys(f).forEach((k) => set(k, ""))}>Clear all</button>
    </Card>
  );
}

function SummaryBar({ s }: { s: any }) {
  return (
    <Card title="Summary (updates with the filters)">
      <div className="statrow">
        <Stat label="Trades" value={s.count} /><Stat label="Win rate" value={(s.win_rate * 100).toFixed(0) + "%"} />
        <Stat label="Net P&L" value={<span className={s.net > 0 ? "ok" : s.net < 0 ? "bad" : ""}>{money(s.net)}</span>} />
        <Stat label="Expectancy (R)" value={num(s.expectancy_r)} /><Stat label="Profit factor" value={s.profit_factor == null ? "∞" : num(s.profit_factor)} />
        <Stat label="Avg win / loss" value={`${money(s.avg_win)} / ${money(s.avg_loss)}`} /><Stat label="Drawdown" value={money(s.max_drawdown)} />
        <Stat label="Avg hold" value={num(s.avg_hold_min, 1) + " m"} /><Stat label="Total costs" value={money(s.costs)} />
        <Stat label="Avg slippage" value={num(s.avg_slippage)} />
      </div>
    </Card>
  );
}

function Charts({ rows }: { rows: any[] }) {
  const sorted = useMemo(() => [...rows].sort((a, b) => String(a.entry_ts).localeCompare(String(b.entry_ts))), [rows]);
  const equity = useMemo(() => { let e = 0; return sorted.map((r) => (e += r.net)); }, [sorted]);
  const agg = (key: (r: any) => string) => { const m: Record<string, number> = {}; rows.forEach((r) => { const k = key(r); m[k] = (m[k] ?? 0) + r.net; }); return m; };
  const byHour = agg((r) => String(r.hour)), byReason = agg((r) => r.reason), byStrat = agg((r) => r.strategy);
  const hist = useMemo(() => {
    if (!rows.length) return { labels: [] as string[], values: [] as number[] };
    const v = rows.map((r) => r.net), lo = Math.min(...v), hi = Math.max(...v), n = 8, w = (hi - lo) / n || 1;
    const bins = Array(n).fill(0);
    v.forEach((x) => { bins[Math.min(n - 1, Math.floor((x - lo) / w))]++; });
    return { labels: bins.map((_, i) => `${Math.round(lo + i * w)}`), values: bins };
  }, [rows]);
  const scatter = useMemo(() => rows.map((r) => [Math.abs(r.mae), r.mfe] as [number, number]), [rows]);
  return (
    <div className="grid">
      <Card title="Equity curve (filtered set)"><EquityChart points={equity} /></Card>
      <Card title="P&L histogram (trades per ₹ bin)"><BarChart labels={hist.labels} values={hist.values} /></Card>
      <Card title="P&L by entry hour"><BarChart labels={Object.keys(byHour)} values={Object.values(byHour)} /></Card>
      <Card title="P&L by exit reason"><BarChart labels={Object.keys(byReason)} values={Object.values(byReason)} /></Card>
      <Card title="P&L by strategy"><BarChart labels={Object.keys(byStrat)} values={Object.values(byStrat)} /></Card>
      <Card title="MAE (abs) vs MFE per unit"><ScatterChart points={scatter} xLabel="MAE" yLabel="MFE" /></Card>
    </div>
  );
}

export default function History() {
  const [tab, setTab] = useState<"trades" | "skipped" | "group" | "compare">("trades");
  const [f, setF] = useState<Filters>({});
  const [open, setOpen] = useState<string | null>(null);
  const [cols, setCols] = useState<string[]>(() => { try { return JSON.parse(safeGet("oba_cols") ?? "") as string[]; } catch { return DEFAULT_COLS; } });
  const [views, setViews] = useState<Record<string, string[]>>(() => { try { return JSON.parse(safeGet("oba_views") ?? "{}"); } catch { return {}; } });
  const [presets, setPresets] = useState<Record<string, Filters>>({});
  const set = (k: string, v: string) => setF((o) => { const n = { ...o }; v === "" ? delete n[k] : (n[k] = v); return n; });

  const loadPresets = () => api("/trades/presets").then(setPresets).catch(() => setPresets({}));
  useEffect(() => { loadPresets(); }, []);
  useEffect(() => safeSet("oba_cols", JSON.stringify(cols)), [cols]);

  const { data: t } = usePoll<any>("/trades" + qs(f), 5000);
  const rows: any[] = t?.rows ?? [];
  const columns = useMemo<ColumnDef<any, any>[]>(() => COLS.filter((c) => cols.includes(c.key)).map((c) => ({
    header: c.label, accessorKey: c.key, cell: (x) => (c.fmt ? c.fmt(x.getValue(), x.row.original) : String(x.getValue() ?? "")) })), [cols]);

  return (
    <div>
      <div className="tabs">{(["trades", "skipped", "group", "compare"] as const).map((x) =>
        <button key={x} className={x === tab ? "active" : ""} onClick={() => setTab(x)}>{{ trades: "Round trips", skipped: "Skipped signals", group: "Group-by", compare: "Compare" }[x]}</button>)}</div>
      <FilterPanel f={f} set={set} presets={presets}
        onPreset={(n) => setF(presets[n] ?? {})}
        onSave={async (n) => { await api(`/trades/presets/${encodeURIComponent(n)}`, "PUT", f); loadPresets(); }}
        onDelete={async (n) => { await api(`/trades/presets/${encodeURIComponent(n)}`, "DELETE"); loadPresets(); }} />
      {tab === "trades" && <>
        {t && <SummaryBar s={t.summary} />}
        <Charts rows={rows} />
        <Card title="Round trips (click a row for the dossier)">
          <details><summary>Columns ({cols.length} of {COLS.length})</summary>
            <div className="chips">{COLS.map((c) => <label key={c.key} className="chk"><input type="checkbox" checked={cols.includes(c.key)}
              onChange={(e) => setCols(e.target.checked ? [...cols, c.key] : cols.filter((k) => k !== c.key))} />{c.label}</label>)}</div>
            <div className="row"><span><select onChange={(e) => e.target.value && setCols(views[e.target.value])} defaultValue=""><option value="">Saved views…</option>{Object.keys(views).map((v) => <option key={v}>{v}</option>)}</select></span>
              <button className="secondary" onClick={() => { const n = prompt("View name?"); if (n) { const v = { ...views, [n]: cols }; setViews(v); safeSet("oba_views", JSON.stringify(v)); } }}>Save current columns as view</button>
              <button className="secondary" onClick={() => setCols(DEFAULT_COLS)}>Reset</button></div></details>
          <Table data={rows} columns={columns} empty="No trades match the filters" onRow={(r) => setOpen(r.id)} />
        </Card>
      </>}
      {tab === "skipped" && <Skipped />}
      {tab === "group" && <Group f={f} />}
      {tab === "compare" && <Compare f={f} presets={presets} />}
      {open && <Dossier id={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function Skipped() {
  const [reason, setReason] = useState("");
  const { data } = usePoll<any>("/skipped" + (reason ? `?reason=${encodeURIComponent(reason)}` : ""), 5000);
  if (!data) return <p className="muted">Loading…</p>;
  const s = data.summary;
  return (
    <Card title="Skipped signals and what would have happened (paper twin)">
      <label>Reason contains <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="SAME_SIDE_BLOCK, IN_POSITION…" /></label>
      <Stat label="Skipped / resolved" value={`${s.count} / ${s.resolved}`} />
      <Stat label="Hypothetical net of resolved (gross, per lot)" value={<span className={s.hypothetical_net >= 0 ? "ok" : "bad"}>{money(s.hypothetical_net)}</span>} />
      <Table data={data.rows} columns={[{ header: "Time", accessorKey: "ts", cell: (c) => String(c.getValue()).slice(11, 19) },
        { header: "Strategy", accessorKey: "strategy" }, { header: "Contract", accessorKey: "contract" }, { header: "Why skipped", accessorKey: "reason" },
        { header: "Entry ask", accessorKey: "entry_ask", cell: (c) => num(c.getValue<number>()) }, { header: "Outcome", accessorKey: "outcome" },
        { header: "Hypothetical P&L", accessorKey: "hypothetical_pnl", cell: (c) => money(c.getValue<number | null>()) }] as ColumnDef<any, any>[]} empty="No skipped signals" />
    </Card>
  );
}

function Group({ f }: { f: Filters }) {
  const [by, setBy] = useState("strategy");
  const { data } = usePoll<any[]>("/trades/groupby" + qs(f, { by }), 5000);
  return (
    <Card title="Group-by (pivot of the filtered set)">
      <label>Group by <select value={by} onChange={(e) => setBy(e.target.value)}>{["strategy", "leg", "hour", "dte", "regime", "reason", "expiry_day", "moneyness", "weekday", "plane"].map((k) => <option key={k}>{k}</option>)}</select></label>
      <Table data={data ?? []} columns={[{ header: by, accessorKey: "key", cell: (c) => String(c.getValue()) }, { header: "Trades", accessorKey: "count" },
        { header: "Win %", accessorKey: "win_rate", cell: (c) => (c.getValue<number>() * 100).toFixed(0) }, { header: "Net", accessorKey: "net", cell: (c) => money(c.getValue<number>()) },
        { header: "Expectancy R", accessorKey: "expectancy_r", cell: (c) => num(c.getValue<number>()) },
        { header: "PF", accessorKey: "profit_factor", cell: (c) => (c.getValue<number | null>() == null ? "∞" : num(c.getValue<number>())) },
        { header: "Max DD", accessorKey: "max_drawdown", cell: (c) => money(c.getValue<number>()) }] as ColumnDef<any, any>[]} empty="No data" />
    </Card>
  );
}

function Compare({ f, presets }: { f: Filters; presets: Record<string, Filters> }) {
  const [a, setA] = useState("(current filters)");
  const [b, setB] = useState("");
  const pick = (n: string): Filters => (n === "(current filters)" ? f : presets[n] ?? {});
  const [res, setRes] = useState<any>(null);
  useEffect(() => {
    if (!b) { setRes(null); return; }
    api(`/trades/compare?a=${encodeURIComponent(JSON.stringify(pick(a)))}&b=${encodeURIComponent(JSON.stringify(pick(b)))}`).then(setRes);
  }, [a, b, f, presets]);
  const names = ["(current filters)", ...Object.keys(presets)];
  const keys = ["count", "net", "win_rate", "expectancy_r", "profit_factor", "avg_win", "avg_loss", "max_drawdown", "avg_hold_min", "costs", "avg_slippage"];
  return (
    <Card title="Compare two filter sets side by side">
      <div className="row"><label>A <select value={a} onChange={(e) => setA(e.target.value)}>{names.map((n) => <option key={n}>{n}</option>)}</select></label>
        <label>B <select value={b} onChange={(e) => setB(e.target.value)}><option value="">Choose…</option>{names.map((n) => <option key={n}>{n}</option>)}</select></label></div>
      <p className="muted">Save filter sets as presets first, then pick two here.</p>
      {res && <Table data={keys.map((k) => ({ metric: k, a: res.a[k], b: res.b[k], d: res.delta[k] }))}
        columns={[{ header: "Metric", accessorKey: "metric" }, { header: "A", accessorKey: "a", cell: (c) => num(c.getValue<number | null>()) },
          { header: "B", accessorKey: "b", cell: (c) => num(c.getValue<number | null>()) }, { header: "B − A", accessorKey: "d", cell: (c) => num(c.getValue<number | null>()) }] as ColumnDef<any, any>[]} />}
    </Card>
  );
}
