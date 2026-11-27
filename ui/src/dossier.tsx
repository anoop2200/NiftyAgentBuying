import { useEffect, useMemo, useState } from "react";
import { ColumnDef } from "@tanstack/react-table";
import { api, money, num } from "./api";
import { Card, LineChart, Marker, Stat, Table } from "./components";

const cv = (n: string) => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || "#888";

/** Trade dossier: the replayable chain behind one trade (11.4, 13.3). */
export function Dossier({ id, onClose }: { id: string; onClose: () => void }) {
  const [d, setD] = useState<any>(null);
  const [err, setErr] = useState("");
  const [step, setStep] = useState(0);
  const [notes, setNotes] = useState("");
  const [tags, setTags] = useState("");
  const [saved, setSaved] = useState("");

  useEffect(() => {
    api(`/trades/${id}`).then((x) => { setD(x); setNotes(x.notes ?? ""); setTags((x.tags ?? []).join(", ")); setStep(Math.max(0, (x.path?.length ?? 1) - 1)); })
      .catch((e) => setErr(e.message));
  }, [id]);

  const path: [string, number, number][] = d?.path ?? [];
  const premiumLines = useMemo(() => !d ? [] : [
    { data: path.map(([t, bid]) => ({ t, v: bid })), color: cv("--accent"), label: "bid" },
    { data: path.map(([t, , stop]) => ({ t, v: stop })), color: cv("--bad"), label: "stop", dashed: true },
    ...(d.target ? [{ data: path.map(([t]) => ({ t, v: d.target })), color: cv("--ok"), label: "target", dashed: true }] : []),
  ], [d]);
  const markers: Marker[] = useMemo(() => !d ? [] : [
    ...(d.entry_ts ? [{ t: d.entry_ts, text: `entry ${num(d.entry_px)}`, color: cv("--ok"), pos: "belowBar" as const }] : []),
    ...(d.exit_ts ? [{ t: d.exit_ts, text: `${d.reason} ${num(d.exit_px)}`, color: cv("--bad"), pos: "aboveBar" as const }] : []),
  ], [d]);

  const save = async () => {
    await api(`/trades/${id}/meta`, "PUT", { notes, tags: tags.split(",").map((s) => s.trim()).filter(Boolean) });
    setSaved("saved");
  };

  if (err) return <aside className="drawer"><button onClick={onClose}>Close</button><p className="bad">{err}</p></aside>;
  if (!d) return <aside className="drawer"><p className="muted">Loading dossier…</p></aside>;
  const cur = path[Math.min(step, path.length - 1)];
  const unreal = cur ? (cur[1] - d.entry_px) * d.qty : 0;
  const visibleOrders = (d.orders ?? []).filter((o: any) => !cur || o.ts <= cur[0] || step >= path.length - 1);
  const reg = d.regime_snapshot ?? {};

  return (
    <aside className="drawer" role="dialog" aria-label="Trade dossier">
      <div className="row"><h2>Trade {d.id} · {d.contract}</h2><button className="secondary" onClick={onClose}>Close ✕</button></div>
      {d.anomalies?.length > 0 && <p className="bad">⚠ Anomalies: {d.anomalies.join(", ")}</p>}
      <div className="grid">
        <Card title="Result">
          <Stat label="Plane / strategy" value={`${d.plane} · ${d.strategy}`} />
          <Stat label="Strategy version hash" value={d.version} />
          <Stat label="Net P&L" value={<span className={d.net > 0 ? "ok" : d.net < 0 ? "bad" : ""}>{money(d.net)}</span>} />
          <Stat label="Gross / costs" value={`${money(d.gross)} / ${money(d.costs)}`} />
          <Stat label="R multiple" value={num(d.r)} />
          <Stat label="Planned vs realized risk" value={`${money(d.planned_risk)} vs ${money(d.realized_risk)}`} tone={d.realized_risk > d.planned_risk * 1.2 ? "bad" : undefined} />
          <Stat label="Exit reason" value={d.reason} />
          <Stat label="Hold" value={num(d.hold_min, 1) + " min"} />
          <Stat label="MAE / MFE (per unit)" value={`${num(d.mae)} / ${num(d.mfe)}`} />
        </Card>
        <Card title="Signal & contract">
          <Stat label="Signal" value={d.signal_id} />
          <Stat label="Why" value={d.rationale || d.sub_type || "–"} />
          <Stat label="Leg / strike / moneyness" value={`${d.leg} ${d.strike} ${d.moneyness}`} />
          <Stat label="DTE / expiry day" value={`${d.dte ?? "–"} / ${d.expiry_day ? "yes" : "no"}`} />
          <Stat label="Qty (lot)" value={`${d.qty} (${d.lot_size})`} />
          <Stat label="Stop initial → final" value={`${num(d.stop_initial)} → ${num(d.stop_final)}`} />
        </Card>
        <Card title="Regime at entry" tone={reg.unknown ? "warn" : undefined}>
          <Stat label="Regime" value={reg.regime ?? "–"} />
          <Stat label="Confidence / quality" value={`${num(reg.conf)} / ${num(reg.dq)}`} />
          <Stat label="Feature version" value={reg.fv ?? "–"} />
          <Table data={Object.entries(reg.dims ?? {}).map(([k, v]: any) => ({ k, ...v }))}
            columns={[{ header: "Dim", accessorKey: "k" }, { header: "State", accessorKey: "state" },
              { header: "Dir", accessorKey: "d", cell: (c) => num(c.getValue<number | null>()) },
              { header: "Str", accessorKey: "s" }] as ColumnDef<any, any>[]} empty="No regime snapshot recorded" />
        </Card>
        <Card title="Risk decision">
          <Stat label="Decision" value={d.risk?.decision ?? "–"} tone={d.risk?.decision === "APPROVE" ? "ok" : "bad"} />
          <Stat label="Lots / planned risk" value={`${d.risk?.lots ?? "–"} / ${money(d.risk?.planned_risk)}`} />
          <p>Reason codes: {(d.risk?.reasons ?? []).length ? d.risk.reasons.join(", ") : "none (clean approval)"}</p>
          <details><summary>Sizing detail</summary><pre>{JSON.stringify(d.risk?.sizing ?? {}, null, 1)}</pre></details>
        </Card>
      </div>
      <Card title="Premium path with entry, exit, stop and target">
        {path.length ? <LineChart lines={premiumLines} markers={markers} /> : <p className="muted">No path samples (trade shorter than the sampling interval).</p>}
      </Card>
      <Card title="Underlying (Nifty spot) during the trade">
        {d.underlying?.length ? <LineChart lines={[{ data: d.underlying.map(([t, v]: any) => ({ t, v })), color: cv("--warn"), label: "spot" }]} height={180} />
          : <p className="muted">No underlying samples.</p>}
      </Card>
      <Card title="Step-through replay">
        {path.length ? <>
          <input type="range" min={0} max={path.length - 1} value={Math.min(step, path.length - 1)} onChange={(e) => setStep(+e.target.value)} aria-label="Replay step" style={{ width: "100%" }} />
          <div className="row"><span>{cur?.[0]?.replace("T", " ")}</span><span>bid {num(cur?.[1])}</span><span>stop {num(cur?.[2])}</span>
            <span className={unreal >= 0 ? "ok" : "bad"}>unrealized {money(unreal)}</span>
            <span><button className="secondary" onClick={() => setStep((s) => Math.max(0, s - 1))}>◀</button> <button className="secondary" onClick={() => setStep((s) => Math.min(path.length - 1, s + 1))}>▶</button></span></div>
        </> : <p className="muted">Nothing to replay.</p>}
      </Card>
      <Card title="Orders and fills (latency / slippage vs reference)">
        <Stat label="Entry slippage vs signal ask" value={`${num(d.entry_slip)} (signal ask ${num(d.entry_ref_ask)}, filled ${num(d.entry_px)})`} tone={d.entry_slip > 2 ? "bad" : undefined} />
        <Stat label="Exit slippage vs bid at exit start" value={`${num(d.exit_slip)} (bid ${num(d.exit_ref_bid)}, filled ${num(d.exit_px)})`} />
        <Table data={visibleOrders} columns={[{ header: "Time", accessorKey: "ts", cell: (c) => String(c.getValue()).slice(11) },
          { header: "Event", accessorKey: "kind" }, { header: "Tag", accessorKey: "tag" }, { header: "Order", accessorKey: "order_id" },
          { header: "Px", accessorKey: "px", cell: (c) => num(c.getValue<number>()) }, { header: "Qty", accessorKey: "qty" },
          { header: "Level / why", id: "x", cell: (c: any) => c.row.original.level ?? c.row.original.why ?? c.row.original.reason ?? "" }] as ColumnDef<any, any>[]} empty="No order events" />
      </Card>
      <Card title="Live vs paper (paired)">
        {d.paired ? <>
          <Stat label="Other plane" value={`${d.paired.other.plane} · ${d.paired.other.id}`} />
          <Stat label="P&L gap (this − other)" value={money(d.paired.net_gap)} />
          <Stat label="Entry / exit slippage gap" value={`${num(d.paired.entry_slip_gap)} / ${num(d.paired.exit_slip_gap)}`} />
        </> : <p className="muted">No matching trade on the other plane (every strategy keeps a paper twin; live pairing appears once live trades exist).</p>}
      </Card>
      <Card title="Notes and tags">
        <label>Tags (comma separated)<input value={tags} onChange={(e) => { setTags(e.target.value); setSaved(""); }} style={{ width: "100%" }} /></label>
        <label>Notes<textarea value={notes} onChange={(e) => { setNotes(e.target.value); setSaved(""); }} rows={3} style={{ width: "100%" }} /></label>
        <button onClick={save}>Save</button> <span className="ok">{saved}</span>
      </Card>
    </aside>
  );
}
