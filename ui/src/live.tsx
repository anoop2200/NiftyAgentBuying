import { useState } from "react";
import { ColumnDef } from "@tanstack/react-table";
import { api, usePoll } from "./api";
import { Card, Stat, Table } from "./components";

/* Live (shadow): real market data, orders validated + journaled, NOTHING transmitted. */
export default function Live() { return <LivePanel />; }

export function LivePanel() {
  const { data: s } = usePoll<any>("/live/status", 3000);
  const [tok, setTok] = useState("");
  const [msg, setMsg] = useState("");
  if (!s) return <p className="muted">Loading…</p>;
  const f = s.feed;
  async function send() {
    try { const r = await api("/token", "POST", { token: tok }); setMsg(r.ok ? `Valid until ${r.expiry}. ${(r.warnings || []).join("; ")}` : `Rejected: ${r.error}`); setTok(""); }
    catch (e: any) { setMsg(String(e.message || e)); }
  }
  return (
    <div className="grid">
      <Card title="Mode" tone="ok">
        <Stat label="Mode" value={s.mode} tone="ok" />
        <Stat label="Orders transmitted to broker" value={s.transmits_orders ? "YES" : "never (shadow)"} tone={s.transmits_orders ? "bad" : "ok"} />
        <Stat label="Handover" value={s.handover} />
        <Stat label="Freeze qty confirmed" value={s.freeze_qty_confirmed ? "yes" : "NO - confirm on the NSE circular"} tone={s.freeze_qty_confirmed ? "ok" : "warn"} />
      </Card>
      <Card title="Market feed" tone={f && f.last_packet_age_s != null && f.last_packet_age_s < 10 ? "ok" : "warn"}>
        {f ? <>
          <Stat label="Packets / unparsed" value={`${f.packets} / ${f.unparsed}`} tone={f.unparsed > 0 ? "warn" : "ok"} />
          <Stat label="Last packet age (s)" value={f.last_packet_age_s ?? "none yet"} />
          <Stat label="Instruments subscribed" value={f.subscribed} />
          <Stat label="Reconnects" value={f.reconnects} />
          <Stat label="Timestamp fix / skew (s)" value={`${f.ts_fix_s} / ${f.ts_skew_s}`} tone={f.ts_fix_s || f.ts_skew_s ? "warn" : "ok"} />
          {f.errors?.length ? <p className="muted">{f.errors.join(", ")}</p> : null}
        </> : <p className="muted">Feed not running.</p>}
      </Card>
      <Card title="Broker books (read-only)" tone={f?.foreign_pause ? "warn" : undefined}>
        {s.books ? <>
          <Stat label="Orders / trades / positions" value={`${s.books.orders} / ${s.books.trades} / ${s.books.positions}`} />
          <Stat label="Available balance" value={s.books.available_balance ?? "unknown"} />
          {s.books.errors?.length ? <p className="muted">{s.books.errors.join("; ")}</p> : null}
        </> : <p className="muted">Not polled yet.</p>}
        {(() => {
          const open = (f?.findings || []).filter((x: any) => x.action === "pause_entries").length;
          return <Stat label="Other-system activity" tone={f?.foreign_pause ? "bad" : open ? "warn" : "ok"}
            value={f?.foreign_pause ? "OPEN position/live order: gated entries paused" : open ? "open position/live order (information only in shadow)" : "none open"} />;
        })()}
        {(f?.findings || []).map((x: any, i: number) => <p key={i} className="muted">{x.code}: {x.detail}</p>)}
      </Card>
      <Card title="Daily token">
        <Stat label="Token" value={s.token?.ok ? `valid until ${s.token.expiry}` : "not entered"} tone={s.token?.ok ? "ok" : "warn"} />
        <p className="muted small">Saved encrypted on this PC (Windows DPAPI) and reused at the next start until it expires (24 h). Paste a fresh one here before it runs out; the Needs-you bar reminds you 12 h ahead.</p>
        <input type="password" value={tok} onChange={(e) => setTok(e.target.value)} placeholder="paste Dhan access token" />
        <button onClick={send} disabled={!tok}>Validate</button> {msg && <p>{msg}</p>}
      </Card>
      <Card title={`Shadow order journal (${s.journal_count}; problems ${s.journal_problems})`} tone={s.journal_problems ? "warn" : undefined}>
        <Table data={[...s.journal_tail].reverse()} columns={[
          { header: "Op", accessorKey: "op" }, { header: "Tag", accessorKey: "tag" }, { header: "Side", accessorKey: "side" },
          { header: "Qty", accessorKey: "qty" }, { header: "Price", accessorKey: "price" },
          { header: "Would be rejected for", id: "p", cell: (c: any) => (c.row.original.problems || []).join(", ") || "-" },
        ] as ColumnDef<any, any>[]} />
      </Card>
    </div>
  );
}
