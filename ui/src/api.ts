import { useCallback, useEffect, useState } from "react";

let token = "";
try { token = sessionStorage.getItem("oba_token") ?? ""; } catch { /* storage may be blocked */ }

export const hasToken = () => !!token;
export function setToken(t: string) {
  token = t;
  try { t ? sessionStorage.setItem("oba_token", t) : sessionStorage.removeItem("oba_token"); } catch { /* ignore */ }
}

export class ApiError extends Error {
  constructor(public status: number, msg: string) { super(msg); }
}

export async function api<T = any>(path: string, method = "GET", body?: unknown): Promise<T> {
  const r = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (r.status === 401 && path !== "/login") { setToken(""); window.dispatchEvent(new Event("oba-logout")); }
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail ?? msg; } catch { /* non-JSON error */ }
    throw new ApiError(r.status, msg);
  }
  return r.json();
}

/** Poll an endpoint (real-time by short polling; push/websocket is a later upgrade). */
export function usePoll<T>(path: string, ms = 3000) {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState<string>("");
  const load = useCallback(async () => {
    try { setData(await api<T>(path)); setErr(""); } catch (e: any) { setErr(e.message); }
  }, [path]);
  useEffect(() => { load(); const id = setInterval(load, ms); return () => clearInterval(id); }, [load, ms]);
  return { data, err, reload: load };
}

export const money = (n: number | null | undefined) =>
  n == null ? "–" : (n < 0 ? "-" : "") + "₹" + Math.abs(n).toLocaleString("en-IN", { maximumFractionDigits: 0 });
export const num = (n: number | null | undefined, d = 2) => (n == null || Number.isNaN(n) ? "–" : n.toFixed(d));
