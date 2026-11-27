import { createContext, ReactNode, useContext, useState } from "react";
import { api, usePoll } from "./api";

/* Action centre: one poll shared by the bell, the "Needs you" strip and the page badges. */
export type Act = { label: string; method?: string; path?: string; body?: any; confirm?: string | null; goto?: string; primary?: boolean };
export type Item = { id: string; level: "act" | "review" | "info"; page: string; title: string; detail: string; help: string; actions: Act[] };
export type Actions = { items: Item[]; count: number; by_page: Record<string, number>; handled: { ts: string; kind: string; detail: any }[] };

const Ctx = createContext<{ a: Actions | null; reload: () => void; go: (page: string) => void; stripOpen: boolean }>({ a: null, reload: () => {}, go: () => {}, stripOpen: false });
export const useActions = () => useContext(Ctx);

export function ActionsProvider({ children, go, open }: { children: ReactNode; go: (page: string) => void; open: boolean }) {
  const { data, reload } = usePoll<Actions>("/actions", 5000);
  const stripOpen = open || !!data?.items.some((i) => i.level === "act");      // the strip is forced open while anything is urgent
  return <Ctx.Provider value={{ a: data, reload, go, stripOpen }}>{children}</Ctx.Provider>;
}

/** Small "?" with a plain-language explanation on hover or keyboard focus. */
export function Tip({ text }: { text: string }) {
  return <span className="tip" tabIndex={0} role="note" aria-label={text} data-tip={text}>?</span>;
}

export function ActionButton({ a, onDone }: { a: Act; onDone?: (msg: string) => void }) {
  const { reload, go } = useActions();
  const [busy, setBusy] = useState(false);
  const run = async () => {
    if (a.goto) { go(a.goto); return; }
    if (a.confirm && !window.confirm(a.confirm)) return;
    setBusy(true);
    try { await api(a.path!, a.method ?? "POST", a.body ?? undefined); onDone?.("Done"); }
    catch (e: any) { onDone?.(String(e.message || e)); }
    setBusy(false); reload();
  };
  return <button className={a.primary === false || a.goto ? "secondary sm" : "sm"} disabled={busy} onClick={run}>{a.label}</button>;
}

const LEVEL = { act: "Do now", review: "Your decision", info: "FYI" };

function ItemRow({ it }: { it: Item }) {
  const [msg, setMsg] = useState("");
  return (
    <li className={"todo " + it.level}>
      <span className={"lvl " + it.level}>{LEVEL[it.level]}</span>
      <div className="todo-body">
        <b>{it.title}</b>{it.help && <Tip text={it.help} />}
        <div className="muted small">{it.detail}</div>
        {msg && <div className="small">{msg}</div>}
      </div>
      <div className="todo-acts">{it.actions.map((a, i) => <ActionButton key={i} a={a} onDone={setMsg} />)}</div>
    </li>
  );
}

/** The bell in the top bar: how many things wait for the owner. Click opens the strip. */
export function Bell({ open, setOpen }: { open: boolean; setOpen: (b: boolean) => void }) {
  const { a } = useActions();
  const n = a?.count ?? 0;
  const urgent = a?.items.some((i) => i.level === "act");
  return (
    <button className={"bell " + (n ? (urgent ? "urgent" : "pending") : "clear")} onClick={() => setOpen(!open)}
      aria-expanded={open} title={n ? `${n} item(s) need you` : "Nothing needs you"}>
      {n ? `● ${n} need${n === 1 ? "s" : ""} you` : "✓ All clear"}
    </button>
  );
}

/** "Needs you" strip under the top bar: every open owner action, one click each. Auto-opens when something is urgent. */
export function NeedsYou({ open, setOpen }: { open: boolean; setOpen: (b: boolean) => void }) {
  const { a } = useActions();
  const [showAuto, setShowAuto] = useState(false);
  if (!a) return null;
  const todo = a.items.filter((i) => i.level !== "info");
  const fyi = a.items.filter((i) => i.level === "info");
  const urgent = todo.some((i) => i.level === "act");
  if (!open && !urgent) {
    return fyi.length || a.handled.length ? (
      <div className="needs collapsed">
        {fyi.map((i) => <span key={i.id} className="fyi">{i.title}</span>)}
        {a.handled.length > 0 && <span className="muted">· {a.handled.length} handled automatically today</span>}
      </div>) : null;
  }
  return (
    <section className={"needs " + (urgent ? "urgent" : "")} aria-label="Needs you">
      <div className="needs-head">
        <b>{todo.length ? `Needs you (${todo.length})` : "Nothing needs you"}</b>
        <Tip text="Everything that waits for your decision. Items marked 'Do now' block or risk trading. Routine fixes the platform is allowed to make are done automatically and listed under 'handled automatically'." />
        <span className="spacer" />
        {a.handled.length > 0 && <button className="link" onClick={() => setShowAuto(!showAuto)}>{a.handled.length} handled automatically today</button>}
        {!urgent && <button className="link" onClick={() => setOpen(false)}>Hide</button>}
      </div>
      <ul className="todos">{[...todo, ...fyi].map((it) => <ItemRow key={it.id} it={it} />)}</ul>
      {showAuto && <ul className="auto">{a.handled.map((h, i) => (
        <li key={i}><span className="muted">{h.ts.slice(11, 16)}</span> {h.kind.replace(/_/g, " ")}: <code>{JSON.stringify(h.detail)}</code></li>))}</ul>}
    </section>
  );
}

/** Banner inside a page listing that page's own open items, so nothing waits unseen. */
export function PageActions({ page }: { page: string }) {
  const { a, stripOpen } = useActions();
  const mine = (a?.items ?? []).filter((i) => i.page === page && i.level !== "info");
  if (!mine.length || stripOpen) return null;                                  // already listed in the open strip above
  return <section className="needs inpage"><ul className="todos">{mine.map((it) => <ItemRow key={it.id} it={it} />)}</ul></section>;
}

export function Badge({ page }: { page: string }) {
  const { a } = useActions();
  const n = a?.by_page?.[page] ?? 0;
  return n ? <span className="badge" aria-label={`${n} waiting`}>{n}</span> : null;
}
