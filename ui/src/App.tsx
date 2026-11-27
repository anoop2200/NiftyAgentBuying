import { useEffect, useState } from "react";
import { api, hasToken, setToken, usePoll } from "./api";
import { MarketPage, Reports, Risk, Settings, StrategiesPage, SystemPage } from "./pages";
import Lab from "./lab";
import History from "./history";
import { LiveDeskPage, PaperDeskPage } from "./desk";
import { ActionsProvider, Badge, Bell, NeedsYou, PageActions, Tip } from "./shell";

type Desk = "paper" | "live";
const PAGES: [string, string, () => JSX.Element, string][] = [
  ["desk", "Desk", () => <></>, "Positions, signals, strategies and risk for the selected desk."],
  ["market", "Market & Chain", MarketPage, "Regime detail and the full option chain with IV, OI and Greeks."],
  ["trades", "Trades", History, "Every trade with its dossier: filter, group, compare."],
  ["strategies", "Strategies", StrategiesPage, "Registry and promotion proposals that need your approval."],
  ["research", "Research", Lab, "Lab jobs, backtests, drift, the take/skip model and the regime allocator."],
  ["risk", "Risk", Risk, "Limits, usage and every rejected or skipped signal."],
  ["reports", "Reports", Reports, "Daily report and performance charts."],
  ["settings", "Settings", Settings, "Limits, capital, holidays, integrations."],
  ["system", "System", SystemPage, "Run sheet, safe-to-shut-down, feed health and the audit log."],
];

const load = (k: string, d: string) => { try { return localStorage.getItem(k) ?? d; } catch { return d; } };
const save = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* storage may be blocked */ } };

function Login({ onOk }: { onOk: () => void }) {
  const [pin, setPin] = useState("");
  const [err, setErr] = useState("");
  const go = async (e: React.FormEvent) => {
    e.preventDefault();
    try { const r = await api("/login", "POST", { pin }); setToken(r.token); onOk(); } catch (x: any) { setErr(x.message); }
  };
  return (
    <form className="login" onSubmit={go}>
      <h1>Options Control Room</h1>
      <input type="password" autoFocus value={pin} onChange={(e) => setPin(e.target.value)} placeholder="PIN" aria-label="PIN" />
      <button type="submit">Sign in</button>
      {err && <p className="bad">{err}</p>}
    </form>
  );
}

/** Two-step kill switch, present on every page (8.7). */
function Kill({ state }: { state: { soft: boolean; hard: boolean } | undefined }) {
  const [step, setStep] = useState<null | { kind: string; code: string }>(null);
  const [msg, setMsg] = useState("");
  const arm = async (kind: string) => { const r = await api("/kill/arm", "POST", { kind }); setStep({ kind, code: r.code }); };
  const confirm = async () => {
    try { await api("/kill/confirm", "POST", { code: step!.code }); setMsg(`${step!.kind} stop active`); } catch (e: any) { setMsg(e.message); }
    setStep(null);
  };
  return (
    <div className="kill">
      {step ? <>
        <span>Confirm {step.kind.toUpperCase()} stop?</span>
        <button className="danger sm" onClick={confirm}>Yes, {step.kind === "hard" ? "flatten & stop" : "stop new entries"}</button>
        <button className="ghost sm" onClick={() => setStep(null)}>Cancel</button></>
        : <>
          <button className="ghost sm" onClick={() => arm("soft")} title="Stop new entries; open positions keep their stops">Soft stop</button>
          <button className="danger sm" onClick={() => arm("hard")} title="Flatten everything and stop">KILL</button></>}
      {(state?.hard || state?.soft) && <b className="killed">{state?.hard ? "HARD STOP" : "SOFT STOP"}</b>}
      {msg && <span className="small"> {msg}</span>}
    </div>
  );
}

function Clock() {
  const [now, setNow] = useState(new Date());
  useEffect(() => { const id = setInterval(() => setNow(new Date()), 15000); return () => clearInterval(id); }, []);
  const m = now.getHours() * 60 + now.getMinutes();
  const wk = now.getDay() > 0 && now.getDay() < 6;
  const phase = !wk ? "Weekend" : m < 555 ? "Pre-open" : m < 570 ? "Opening (no entries)" : m < 900 ? "Entries open"
    : m < 915 ? "Exits only" : m < 930 ? "Closing" : m < 960 ? "After close: research" : "Closed";
  return <span className="clock" title="Local time and session phase (entries 09:30–15:00, flat by 15:15)">{now.toTimeString().slice(0, 5)} · {phase}</span>;
}

function Shell() {
  const [page, setPage] = useState(load("oba_page", "desk"));
  const [desk, setDesk] = useState<Desk>(load("oba_desk", "paper") as Desk);
  const [open, setOpen] = useState(false);
  const { data: h } = usePoll<any>("/home", 4000);
  useEffect(() => save("oba_page", page), [page]);
  useEffect(() => save("oba_desk", desk), [desk]);
  const go = (p: string) => {
    if (p === "live" || p === "desk") { setDesk(p === "live" ? "live" : "paper"); setPage("desk"); }
    else setPage(PAGES.some((x) => x[0] === p) ? p : "desk");
    window.scrollTo(0, 0);
  };
  const realLive = h?.mode === "LIVE";
  const entry = PAGES.find((p) => p[0] === page) ?? PAGES[0];
  const Page = entry[2];
  const busy = h?.research?.length > 0;
  return (
    <ActionsProvider go={go} open={open}>
      <div className={"app desk-" + desk}>
        <header className={"topbar " + (realLive ? "real-live" : desk)}>
          <span className="brand">OBA</span>
          <div className="deskswitch" role="tablist" aria-label="Desk">
            <button role="tab" aria-selected={desk === "paper"} className={desk === "paper" ? "on" : ""} onClick={() => go("desk")}>Paper desk</button>
            <button role="tab" aria-selected={desk === "live"} className={desk === "live" ? "on" : ""} onClick={() => go("live")}>
              {realLive ? "LIVE — REAL ORDERS" : "Live desk (shadow)"}<Badge page="live" /></button>
          </div>
          <Clock />
          <span className={"shut " + (busy ? "no" : h?.safe_to_shut_down ? "yes" : "")}
            title={busy ? "After-close research is running" : h?.safe_to_shut_down ? "Nothing outstanding" : (h?.outstanding ?? []).join(", ")}>
            {busy ? "Research running — don't shut down" : h?.safe_to_shut_down ? "Safe to shut down" : "Session in progress"}
          </span>
          <span className="spacer" />
          <Bell open={open} setOpen={setOpen} />
          <Kill state={h?.kill} />
          <button className="ghost sm" onClick={() => { setToken(""); window.dispatchEvent(new Event("oba-logout")); }}>Sign out</button>
        </header>
        <NeedsYou open={open} setOpen={setOpen} />
        <nav aria-label="Pages">{PAGES.map(([id, label, , help]) => (
          <button key={id} className={id === page ? "active" : ""} onClick={() => go(id === "desk" ? desk : id)} title={help}>
            {id === "desk" ? (desk === "live" ? "Live desk" : "Paper desk") : label}<Badge page={id === "desk" ? (desk === "live" ? "live" : "desk") : id} />
          </button>))}
          <Tip text="A number on a tab means something on that page waits for you. The bell at the top lists everything in one place." />
        </nav>
        <main>
          {page === "desk" ? (desk === "live" ? <LiveDeskPage /> : <PaperDeskPage />) : <><PageActions page={page} /><Page /></>}
        </main>
      </div>
    </ActionsProvider>
  );
}

export default function App() {
  const [authed, setAuthed] = useState(hasToken());
  useEffect(() => { const f = () => setAuthed(false); window.addEventListener("oba-logout", f); return () => window.removeEventListener("oba-logout", f); }, []);
  if (!authed) return <Login onOk={() => setAuthed(true)} />;
  return <Shell />;
}
