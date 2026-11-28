import { useState } from "react";
import { ColumnDef } from "@tanstack/react-table";
import { api, num, usePoll } from "./api";
import { Card, Meter, Stat, Table } from "./components";
import { BookResearchCard } from "./book";

const statusCls = (s: string) => (s === "done" ? "ok" : s === "failed" ? "bad" : s === "running" ? "warn" : "muted");
/** The server stores UTC timestamps; show them in the viewer's local time. */
const when = (iso: unknown) => {
  const d = new Date(String(iso));
  return Number.isNaN(d.getTime()) ? String(iso ?? "") : d.toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
};

function GeneratePanel({ blocks, onDone }: { blocks: string[]; onDone: () => void }) {
  const [goal, setGoal] = useState("find continuation setups on premium charts");
  const [picked, setPicked] = useState<string[]>([]);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [count, setCount] = useState(5);
  const [mode, setMode] = useState("sweep");
  const [model, setModel] = useState("programmatic");
  const [seed, setSeed] = useState(1);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const submit = async () => {
    try {
      const r = await api("/lab/generate", "POST", { goal, blocks: picked, window_from: from, window_to: to, count, mode, model, seed });
      setMsg({ ok: r.queued, text: r.queued ? `Queued job #${r.job}. The Lab worker picks it up, or press “Run queued jobs now”.` : r.note });
      onDone();
    } catch (e: any) { setMsg({ ok: false, text: e.message }); }
  };
  const runNow = async () => {
    setMsg({ ok: true, text: "Running queued jobs (up to 30 s)…" });
    try { const r = await api("/lab/run", "POST"); setMsg({ ok: true, text: `Ran ${r.results.length} job(s): ${r.results.map((x: any) => `${x.kind ?? "job"} ${x.status}`).join(", ") || "nothing queued"}` }); }
    catch (e: any) { setMsg({ ok: false, text: e.message }); }
    onDone();
  };
  return (
    <Card title="Generate panel (manual trigger, any time including off-hours)">
      <p className="muted">Writes declarative specs from approved blocks only, each with a stated hypothesis. Candidates start in PAPER; only you can promote them.</p>
      <label className="field"><span>Goal / hypothesis</span><input value={goal} onChange={(e) => setGoal(e.target.value)} /></label>
      <div className="chips"><span className="muted">Allowed building blocks:</span>
        {blocks.map((b) => <label key={b} className="chk"><input type="checkbox" checked={picked.includes(b)}
          onChange={(e) => setPicked(e.target.checked ? [...picked, b] : picked.filter((x) => x !== b))} />{b}</label>)}
        {!picked.length && <span className="muted">(none ticked = all approved blocks)</span>}</div>
      <div className="fgrid">
        <label className="field"><span>Data window from</span><input type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
        <label className="field"><span>to</span><input type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
        <label className="field"><span>Number of candidates (1–20)</span><input type="number" min={1} max={20} value={count} onChange={(e) => setCount(+e.target.value)} /></label>
        <label className="field"><span>Method</span><select value={mode} onChange={(e) => { setMode(e.target.value); setModel(e.target.value === "llm" ? "local (Ollama)" : "programmatic"); }}>
          <option value="sweep">Programmatic sweep (fast)</option><option value="llm">Local LLM hypotheses (needs lab.llm_enabled)</option></select></label>
        <label className="field"><span>Model</span><input value={model} onChange={(e) => setModel(e.target.value)} /></label>
        <label className="field"><span>Seed (recorded)</span><input type="number" value={seed} onChange={(e) => setSeed(+e.target.value)} /></label>
      </div>
      <button onClick={submit}>Queue generation</button> <button className="secondary" onClick={runNow}>Run queued jobs now (≤30 s)</button>
      {msg && <p className={msg.ok ? "ok" : "bad"}>{msg.text}</p>}
    </Card>
  );
}

function BacktestPanel({ l, onDone }: { l: any; onDone: () => void }) {
  const versions = Object.keys(l.specs);
  const [picked, setPicked] = useState<string[]>([]);
  const [from, setFrom] = useState(l.hist?.first ?? "");
  const [to, setTo] = useState(l.hist?.last ?? "");
  const [stress, setStress] = useState(true);
  const [spread, setSpread] = useState(0.25);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const run = async () => {
    try {
      const r = await api("/lab/backtest", "POST", { versions: picked, date_from: from, date_to: to, stress, spread_pct: spread });
      setMsg({ ok: r.queued, text: r.queued ? `Queued job #${r.job}. Runs in the Lab worker (resumable, day by day).` : "An identical job is already queued." });
      onDone();
    } catch (e: any) { setMsg({ ok: false, text: e.message }); }
  };
  const h = l.hist ?? {};
  return (
    <Card title="Historical backtest (screen only, Dhan data only)" tone={h.error ? "bad" : h.days ? undefined : "warn"}>
      {h.error ? <p className="bad">Cache problem: {h.error}</p> :
        h.days ? <p className="muted">Dhan cache: {h.days} day(s), {h.first} → {h.last}, sources {(h.sources ?? []).join(" + ")}</p>
          : <p className="warn">No cached Dhan history yet. Run <code>python -m oba hist-fetch &lt;from&gt; &lt;to&gt;</code> with your daily token.</p>}
      <p className="muted">Replays 1-minute bars as ticks through the real pipeline: conservative spread model, adverse-first intrabar order,
        entries at the next open ask, full costs. It can eliminate clear losers; a pass is <b>not</b> evidence.</p>
      <div className="chips">{versions.map((v) => <label key={v} className="chk"><input type="checkbox" checked={picked.includes(v)}
        onChange={(e) => setPicked(e.target.checked ? [...picked, v] : picked.filter((x) => x !== v))} />{l.specs[v].name} <span className="muted">{v.slice(0, 6)}</span></label>)}</div>
      <div className="fgrid">
        <label className="field"><span>From</span><input type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
        <label className="field"><span>To</span><input type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
        <label className="field"><span>Half-spread % of premium</span><input type="number" step={0.05} min={0.05} max={3} value={spread} onChange={(e) => setSpread(+e.target.value)} /></label>
        <label className="field"><span>2× spread stress run</span><input type="checkbox" checked={stress} onChange={(e) => setStress(e.target.checked)} /></label>
      </div>
      <button onClick={run} disabled={!picked.length || !h.days}>Queue backtest</button>
      {msg && <p className={msg.ok ? "ok" : "bad"}>{msg.text}</p>}
      <Table data={l.reports.filter((r: any) => r.kind === "backtest")} columns={[
        { header: "Strategy", id: "s", cell: (c: any) => l.specs[c.row.original.version]?.name ?? c.row.original.version },
        { header: "Verdict", accessorKey: "verdict", cell: (c) => <b className={c.getValue() === "FAIL" ? "bad" : c.getValue() === "PASS" ? "ok" : "warn"}>{c.getValue<string>()}</b> },
        { header: "Days", accessorKey: "n_days" }, { header: "Trades", id: "t", cell: (c: any) => c.row.original.overall?.n },
        { header: "Win %", id: "w", cell: (c: any) => num((c.row.original.overall?.win_rate ?? 0) * 100, 0) },
        { header: "E (R) [CI]", id: "e", cell: (c: any) => `${num(c.row.original.overall?.expectancy_r)} [${num(c.row.original.overall?.ci_lo)}, ${num(c.row.original.overall?.ci_hi)}]` },
        { header: "PF", id: "pf", cell: (c: any) => num(c.row.original.overall?.profit_factor) },
        { header: "Net", id: "n", cell: (c: any) => num(c.row.original.overall?.net, 0) },
        { header: "Costs", id: "co", cell: (c: any) => num(c.row.original.overall?.costs, 0) },
        { header: "E @2× spread", id: "se", cell: (c: any) => c.row.original.stress_expectancy_r == null ? "–" : num(c.row.original.stress_expectancy_r) },
        { header: "Why", accessorKey: "reason" }] as ColumnDef<any, any>[]} empty="No backtests yet" />
    </Card>
  );
}

const REGIMES = ["QUIET-TREND", "CHOP", "FAST-MOVE"];

/** ML step 2: learned (walk-forward HMM) regimes, market drift and each strategy's edge by regime. Flags only. */
function DriftCard({ d }: { d: any }) {
  if (!d) return <Card title="Market regime & drift"><p className="muted">Not built yet: the drift job runs after each close.</p></Card>;
  if (!d.ok) return <Card title="Market regime & drift"><p className="muted">{d.note}</p></Card>;
  const rows = Object.entries(d.strategies as Record<string, any>).map(([v, s]) => ({ v, ...s }));
  const rc = (x: any) => x == null ? "–" : <span className={x.avg_r > 0 ? "ok" : x.avg_r < 0 ? "bad" : ""}>{num(x.avg_r)} R <span className="muted">n={x.n}</span></span>;
  return (
    <Card title={`Market regime & drift (recent ${d.recent[0]} → ${d.recent[1]} vs earlier)`} tone={d.flags.length ? "warn" : undefined}>
      {d.flags.length ? <ul>{d.flags.map((f: string) => <li key={f} className="warn">{f}</li>)}</ul> : <p className="ok">No drift flagged.</p>}
      <div className="muted">Time in each regime — earlier: {Object.entries(d.regime_mix?.reference ?? {}).map(([k, v]) => `${k} ${Math.round(100 * (v as number))}%`).join(" · ")}
        {" "}| recent: {Object.entries(d.regime_mix?.recent ?? {}).map(([k, v]) => `${k} ${Math.round(100 * (v as number))}%`).join(" · ")}</div>
      <Table data={rows} columns={[{ header: "Strategy", accessorKey: "name" },
        { header: "Edge", accessorKey: "edge", cell: (c) => <span className={c.getValue() === "stable" ? "ok" : c.getValue() === "n/a" ? "muted" : "warn"}>{c.getValue<string>()}</span> },
        { header: "Avg R earlier → recent", id: "r", cell: (c: any) => `${num(c.row.original.ref_avg_r)} → ${num(c.row.original.recent_avg_r)}` },
        ...REGIMES.map((g) => ({ header: g, id: g, cell: (c: any) => rc(c.row.original.by_regime?.[g]) }))] as ColumnDef<any, any>[]} empty="No labelled signals yet" />
      <p className="muted">Eligible signals from the labelled dataset (backfilled history, after spread, before brokerage). Regimes are learned walk-forward
        from 15-minute NIFTY bars. Flags never pause a strategy: that stays your decision.</p>
    </Card>
  );
}

/** ML step 3: take/skip (meta-label) model, out-of-sample only. Advisory: filters nothing until you approve it. */
function MetaCard({ m, live }: { m: any; live: any }) {
  const t = "Take/skip model (meta-labeling, out-of-sample)";
  if (!m) return <Card title={t}><p className="muted">Not built yet: runs after each close.</p></Card>;
  if (!m.ok) return <Card title={t}><p className="muted">{m.note}</p></Card>;
  const per = Object.entries(m.per_strategy as Record<string, any>).map(([k, v]) => ({ k, ...v }));
  const tone = m.verdict === "USEFUL" ? "ok" : m.verdict === "NO EDGE" ? "bad" : "warn";
  return (
    <Card title={t} tone={m.verdict === "NO EDGE" ? "warn" : undefined}>
      <Stat label="Verdict (placebo p: chance a random pick does as well)" value={`${m.verdict} (p ${m.placebo_p ?? "–"})`} tone={tone} />
      <Stat label="Avg R: all eligible / taken / skipped" value={`${num(m.all_avg_r)} / ${num(m.taken_avg_r)} / ${num(m.skipped_avg_r)}`} />
      <Stat label="Gain per trade, 90% CI" value={`${num(m.gain_r)} R [${num(m.gain_ci90?.[0])}, ${num(m.gain_ci90?.[1])}]`} />
      <Stat label="Take rate / AUC" value={`${Math.round(100 * m.take_rate)}% / ${num(m.auc)}`} />
      <div className="muted">Avg R by predicted-win quintile (1 = least likely): {m.by_quintile.map((q: any) => `Q${q.q} ${num(q.avg_r)}`).join(" · ")}</div>
      <Table data={per} columns={[{ header: "Strategy", accessorKey: "k" }, { header: "Signals", accessorKey: "n" },
        { header: "Avg R all", id: "a", cell: (c: any) => num(c.row.original.all_avg_r) },
        { header: "Take rate", id: "t", cell: (c: any) => `${Math.round(100 * c.row.original.take_rate)}%` },
        { header: "Avg R taken", id: "tk", cell: (c: any) => num(c.row.original.taken_avg_r) }] as ColumnDef<any, any>[]} />
      <p className="muted">{m.signals} signals over {m.sessions} sessions ({m.from} to {m.to}); each block is scored by a model trained only on
        earlier sessions. Advisory: it filters nothing until you approve using it in paper trading.</p>
      <h4>Live shadow scores (recorded only, nothing filtered)</h4>
      {m.live?.with_outcome ? <div className="muted">Live evidence: {m.live.with_outcome} scored signals with outcomes over {m.live.sessions} session(s):
        all {num(m.live.all_avg_r)} R · model would take {m.live.taken} at {num(m.live.taken_avg_r)} R · skip {m.live.skipped} at {num(m.live.skipped_avg_r)} R
        {m.live.awaiting_outcome ? ` · ${m.live.awaiting_outcome} awaiting outcome` : ""}</div>
        : <div className="muted">No live outcomes yet{m.live?.scored ? `: ${m.live.scored} scored, outcomes arrive after the evening history save` : ""}.</div>}
      {live && <>
        <div className="muted">This session: {live.scored} scored{live.errors ? `, ${live.errors} scoring error(s)` : ""} · model {live.model?.status ?? "not loaded"}
          {live.model?.trained_to ? ` (trained to ${live.model.trained_to})` : ""}</div>
        <Table data={live.recent ?? []} columns={[{ header: "Signal time", accessorKey: "signal_ts", cell: (c) => String(c.getValue()).slice(11, 16) },
          { header: "Strategy", accessorKey: "strategy" }, { header: "Contract", accessorKey: "contract" },
          { header: "Win chance", id: "p", cell: (c: any) => `${Math.round(100 * c.row.original.p_win)}% (bar ${Math.round(100 * c.row.original.threshold)}%)` },
          { header: "Model says", id: "t", cell: (c: any) => <span className={c.row.original.take ? "ok" : "warn"}>{c.row.original.take ? "take" : "skip"}</span> },
          { header: "Regime", accessorKey: "hmm_state" },
          { header: "Allocator size", id: "aw", cell: (c: any) => c.row.original.alloc_weight == null ? "–" : c.row.original.alloc_weight === 0 ? "skip" : `${Math.round(100 * c.row.original.alloc_weight)}%` },
          { header: "Path", accessorKey: "path" }] as ColumnDef<any, any>[]} empty="No signals scored this session yet" />
      </>}
    </Card>
  );
}

/** ML step 4: risk weight per strategy and regime (0 = skip, 1 = normal size). Paper shadow only. */
function AllocCard({ a }: { a: any }) {
  const t = "Strategy allocator by regime (out-of-sample)";
  if (!a) return <Card title={t}><p className="muted">Not built yet: runs after each close.</p></Card>;
  if (!a.ok) return <Card title={t}><p className="muted">{a.note}</p></Card>;
  const byStrat: Record<string, any> = {};
  for (const c of a.table ?? []) (byStrat[c.strategy] ??= { strategy: c.strategy })[c.regime] = c;
  const cell = (c: any) => c == null ? "–" : <span className={c.weight >= 1 ? "ok" : c.weight === 0 ? "bad" : "warn"}
    title={`n=${c.n}, avg R ${c.raw}, P(edge>0) ${c.p_pos}`}>{c.weight === 0 ? "skip" : `${Math.round(100 * c.weight)}%`}</span>;
  const st = a.stacked;
  return (
    <Card title={t} tone={a.verdict === "NO EDGE" ? "warn" : undefined}>
      <Stat label="Verdict (placebo p)" value={`${a.verdict} (p ${a.placebo_p ?? "–"})`} tone={a.verdict === "USEFUL" ? "ok" : a.verdict === "NO EDGE" ? "bad" : "warn"} />
      <Stat label="R per unit of risk: all signals / allocated" value={`${num(a.base_avg_r)} / ${num(a.alloc_r_per_risk)} (gain ${num(a.gain_per_risk_r)}, 90% CI [${num(a.gain_ci90?.[0])}, ${num(a.gain_ci90?.[1])}])`} />
      <Stat label="Total R / worst drawdown: all / allocated" value={`${num(a.base_total_r, 0)} R, DD ${num(a.base_max_dd_r, 0)} / ${num(a.alloc_total_r, 0)} R, DD ${num(a.alloc_max_dd_r, 0)} (risk used ${Math.round(100 * a.risk_used)}%)`} />
      {st && <Stat label="Stacked on take/skip: filter only / filter + allocator" value={`${num(st.meta_only.r_per_risk)} R per risk, DD ${num(st.meta_only.max_dd_r, 0)} / ${num(st.meta_plus_alloc.r_per_risk)} R per risk, DD ${num(st.meta_plus_alloc.max_dd_r, 0)}`} />}
      {a.recommendation && <p className={st?.adds_value ? "ok" : "warn"}>Recommendation: {a.recommendation}.</p>}
      <Table data={Object.values(byStrat)} columns={[{ header: "Strategy", accessorKey: "strategy" },
        ...REGIMES.map((g) => ({ header: g, id: g, cell: (c: any) => cell(c.row.original[g]) }))] as ColumnDef<any, any>[]} />
      <p className="muted">Size the strategy would get in each regime (hover for the evidence). It can only cut or skip, never size up, and it is recorded
        in paper only: no size changes until you approve.</p>
    </Card>
  );
}

export default function Lab() {
  const { data: l, reload } = usePoll<any>("/lab", 4000);
  if (!l) return <p className="muted">Loading…</p>;
  const ev = l.evidence as Record<string, any>;
  // generated candidates are not in the registry until the next session loads them: list every known spec
  const versions = Array.from(new Set([...Object.keys(l.specs), ...Object.keys(l.modes)]));
  const evRows = versions.map((v) => ({ v, name: l.specs[v]?.name ?? "", origin: l.specs[v]?.origin ?? "",
    mode: l.modes[v] ?? "PAPER (starts next session)", ...(ev[v] ?? {}) }));
  const cancel = async (id: number) => { await api(`/lab/jobs/${id}/cancel`, "POST"); reload(); };
  return (
    <div className="grid">
      <Card title="Pipeline" tone={l.history_days < 30 ? "warn" : undefined}>
        <Stat label="Trial ledger (all ever tried)" value={l.trials} />
        <Stat label="Active paper candidates (cap 15)" value={l.active_paper} />
        <Stat label="History available" value={`${l.history_days} day(s)`} tone={l.history_days < 30 ? "warn" : "ok"} />
        <Stat label="Auto-generate" value={l.auto_generate ? "on" : "off (setting lab.auto_generate)"} />
        {l.history_note && <p className="warn">{l.history_note}: findings are marked low-confidence.</p>}
      </Card>
      <DriftCard d={l.drift} />
      <MetaCard m={l.meta} live={l.ml_live} />
      <AllocCard a={l.alloc} />
      <BookResearchCard r={l.book} />
      <GeneratePanel blocks={l.blocks} onDone={reload} />
      <BacktestPanel l={l} onDone={reload} />
      <Card title={`Evidence progress (gate: ${l.need.trades} trades and ${l.need.days} days, trial-adjusted)`}>
        {evRows.filter((r) => r.trades !== undefined).map((r) => (
          <div key={r.v} style={{ marginBottom: 14 }}>
            <div className="row"><b>{r.name || r.v} <span className="muted">{r.v} · {r.origin} · {r.mode}</span></b>
              <span className={r.passed ? "ok" : "muted"}>{r.passed ? "✔ gate passed" : "gate not passed"}{r.low_confidence ? " · low confidence" : ""}</span></div>
            <Meter label="Trades" used={r.trades} limit={l.need.trades} unit="" />
            <Meter label="Days" used={r.days} limit={l.need.days} unit="" />
            <div className="muted">E = {num(r.expectancy_r)} R, adj. CI [{num(r.ci_lo)}, {num(r.ci_hi)}] · net {num(r.net, 0)} {r.failures?.length ? " · " + r.failures.slice(0, 3).join(" · ") : ""}</div>
          </div>))}
        {!evRows.some((r) => r.trades !== undefined) && <p className="muted">No evidence yet: the evaluate job runs after each close-out.</p>}
      </Card>
      <Card title="Job queue (resumable; runs in the low-priority lab-worker)">
        <Table data={l.jobs} columns={[{ header: "#", accessorKey: "id" }, { header: "Kind", accessorKey: "kind" },
          { header: "Status", accessorKey: "status", cell: (c) => <span className={statusCls(c.getValue<string>())}>{c.getValue<string>()}</span> },
          { header: "Created", accessorKey: "created", cell: (c) => when(c.getValue()) },
          { header: "Result / error", id: "r", cell: (c: any) => JSON.stringify(c.row.original.result ?? c.row.original.error ?? "").slice(0, 80) },
          { header: "", id: "x", cell: (c: any) => ["queued", "running"].includes(c.row.original.status) ?
            <button className="secondary" onClick={() => cancel(c.row.original.id)}>Cancel</button> : "" }] as ColumnDef<any, any>[]} empty="No jobs yet" />
      </Card>
      <Card title="Generator runs (seed, data window and model are recorded)">
        <Table data={l.runs} columns={[{ header: "When", accessorKey: "ts", cell: (c) => when(c.getValue()) },
          { header: "Goal", accessorKey: "goal" }, { header: "Blocks", id: "b", cell: (c: any) => (c.row.original.blocks ?? []).join(",") },
          { header: "Produced", id: "p", cell: (c: any) => c.row.original.produced?.length ?? 0 }, { header: "Rejected", id: "rj", cell: (c: any) => c.row.original.rejected?.length ?? 0 },
          { header: "Seed", accessorKey: "seed" }, { header: "History (d)", accessorKey: "history_days" },
          { header: "Confidence", id: "lc", cell: (c: any) => (c.row.original.low_confidence ? <span className="warn">low</span> : "ok") },
          { header: "Window hash", accessorKey: "window_hash" }] as ColumnDef<any, any>[]} empty="No generator runs yet" />
      </Card>
      <Card title="Candidate pipeline">
        <Table data={evRows} columns={[{ header: "Name", accessorKey: "name" }, { header: "Version", accessorKey: "v" }, { header: "Origin", accessorKey: "origin" },
          { header: "Mode", accessorKey: "mode" }, { header: "Hypothesis", id: "h", cell: (c: any) => l.specs[c.row.original.v]?.hypothesis ?? "" }] as ColumnDef<any, any>[]} empty="No strategies" />
      </Card>
      <Card title="Post-mortems (read-only analyst)">
        <Table data={l.reports.filter((r: any) => r.kind === "postmortem")} columns={[{ header: "Version", accessorKey: "version" }, { header: "When", accessorKey: "ts", cell: (c) => when(c.getValue()) },
          { header: "Trades", id: "t", cell: (c: any) => c.row.original.facts?.trades }, { header: "Net", id: "n", cell: (c: any) => num(c.row.original.facts?.net, 0) },
          { header: "Worst regime", id: "w", cell: (c: any) => c.row.original.facts?.worst_regime ?? "" },
          { header: "Narrative", id: "nr", cell: (c: any) => c.row.original.narrative ? "labelled LLM text" : "numbers only" }] as ColumnDef<any, any>[]} empty="None yet: written after a demotion or elimination" />
      </Card>
    </div>
  );
}
