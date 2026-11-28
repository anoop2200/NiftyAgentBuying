import { ReactNode, useEffect, useRef } from "react";
import { ColumnDef, flexRender, getCoreRowModel, getSortedRowModel, SortingState, useReactTable } from "@tanstack/react-table";
import { useState } from "react";
import { createChart, createSeriesMarkers, ColorType, CandlestickSeries, LineSeries, UTCTimestamp } from "lightweight-charts";
import * as echarts from "echarts";

export function Card({ title, children, tone }: { title: ReactNode; children: ReactNode; tone?: "warn" | "bad" | "ok" }) {
  return <section className={"card " + (tone ?? "")}><h3>{title}</h3>{children}</section>;
}

export function Stat({ label, value, tone }: { label: ReactNode; value: ReactNode; tone?: "ok" | "bad" | "warn" }) {
  return <div className={"stat " + (tone ?? "")}><span className="lbl">{label}</span><span className="val">{value}</span></div>;
}

export function Meter({ label, used, limit, unit = "%" }: { label: string; used: number; limit: number; unit?: string }) {
  const pct = limit ? Math.min((used / limit) * 100, 100) : 0;
  return (
    <div className="meter">
      <div className="row"><span>{label}</span><span>{unit ? used.toFixed(1) : used}{unit} / {limit}{unit}</span></div>
      <div className="track"><div className={"fill " + (pct > 85 ? "bad" : pct > 60 ? "warn" : "ok")} style={{ width: pct + "%" }} /></div>
    </div>
  );
}

export function Table<T extends object>({ data, columns, empty = "No rows", onRow }: { data: T[]; columns: ColumnDef<T, any>[]; empty?: string; onRow?: (row: T) => void }) {
  const [sorting, setSorting] = useState<SortingState>([]);
  const t = useReactTable({ data, columns, state: { sorting }, onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(), getSortedRowModel: getSortedRowModel() });
  if (!data.length) return <p className="muted">{empty}</p>;
  return (
    <div className="tablewrap">
      <table>
        <thead>{t.getHeaderGroups().map((g) => (
          <tr key={g.id}>{g.headers.map((h) => (
            <th key={h.id} onClick={h.column.getToggleSortingHandler()}>
              {flexRender(h.column.columnDef.header, h.getContext())}{{ asc: " ▲", desc: " ▼" }[h.column.getIsSorted() as string] ?? ""}
            </th>))}
          </tr>))}
        </thead>
        <tbody>{t.getRowModel().rows.map((r) => (
          <tr key={r.id} className={onRow ? "clickable" : ""} onClick={onRow ? () => onRow(r.original) : undefined}
            onKeyDown={onRow ? (e) => e.key === "Enter" && onRow(r.original) : undefined} tabIndex={onRow ? 0 : undefined}>{r.getVisibleCells().map((c) => <td key={c.id}>{flexRender(c.column.columnDef.cell, c.getContext())}</td>)}</tr>))}
        </tbody>
      </table>
    </div>
  );
}

const cssVar = (n: string) => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || "#888";

export type Level = { price: number; color: string; title: string };

export function CandleChart({ bars, levels = [] }: { bars: { t: string; o: number; h: number; l: number; c: number }[]; levels?: Level[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const chart = createChart(ref.current, { height: 280, autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: cssVar("--text-muted") },
      grid: { vertLines: { color: cssVar("--border") }, horzLines: { color: cssVar("--border") } },
      timeScale: { timeVisible: true } });
    const s = chart.addSeries(CandlestickSeries, { upColor: cssVar("--ok"), downColor: cssVar("--bad"),
      borderVisible: false, wickUpColor: cssVar("--ok"), wickDownColor: cssVar("--bad") });
    s.setData(bars.map((b) => ({ time: (Date.parse(b.t + "Z") / 1000) as UTCTimestamp, open: b.o, high: b.h, low: b.l, close: b.c })));
    levels.forEach((l) => s.createPriceLine({ price: l.price, color: l.color.startsWith("--") ? cssVar(l.color) : l.color,
      lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: l.title }));
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [bars, JSON.stringify(levels)]);
  return <div ref={ref} className="chart" />;
}

export function EquityChart({ points }: { points: number[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current || !points.length) return;
    const chart = createChart(ref.current, { height: 220, autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: cssVar("--text-muted") },
      grid: { vertLines: { visible: false }, horzLines: { color: cssVar("--border") } } });
    const s = chart.addSeries(LineSeries, { color: cssVar("--accent"), lineWidth: 2 });
    s.setData(points.map((v, i) => ({ time: (1700000000 + i * 60) as UTCTimestamp, value: v })));
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [points]);
  return <div ref={ref} className="chart" />;
}

export type LinePoint = { t: string; v: number };
export type LineSpec = { data: LinePoint[]; color: string; label?: string; dashed?: boolean };
export type Marker = { t: string; text: string; color: string; pos: "aboveBar" | "belowBar" };

const ts = (iso: string) => (Date.parse(iso + "Z") / 1000) as UTCTimestamp;   // naive local time rendered as-is

/** Multi-line chart with optional markers (entry/exit) — used for premium+stop path and the underlying. */
export function LineChart({ lines, markers = [], height = 240 }: { lines: LineSpec[]; markers?: Marker[]; height?: number }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const chart = createChart(ref.current, { height, autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: cssVar("--text-muted") },
      grid: { vertLines: { visible: false }, horzLines: { color: cssVar("--border") } }, timeScale: { timeVisible: true, secondsVisible: true } });
    lines.forEach((l, i) => {
      const s = chart.addSeries(LineSeries, { color: l.color, lineWidth: 2, lineStyle: l.dashed ? 2 : 0, title: l.label ?? "" });
      const seen = new Set<number>();
      const pts = l.data.map((p) => ({ time: ts(p.t), value: p.v })).filter((p) => !seen.has(p.time) && (seen.add(p.time), true))
        .sort((a, b) => (a.time as number) - (b.time as number));
      s.setData(pts);
      if (i === 0 && markers.length) {
        const known = new Set(pts.map((p) => p.time as number));
        const nearest = (t: number) => pts.length ? pts.reduce((a, b) => Math.abs((b.time as number) - t) < Math.abs((a.time as number) - t) ? b : a).time : t;
        createSeriesMarkers(s, markers.map((m) => ({ time: (known.has(ts(m.t)) ? ts(m.t) : nearest(ts(m.t))) as UTCTimestamp,
          position: m.pos, color: m.color, shape: m.pos === "belowBar" ? "arrowUp" : "arrowDown", text: m.text })));
      }
    });
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [lines, markers, height]);
  return <div ref={ref} className="chart" style={{ height }} />;
}

export function ScatterChart({ points, xLabel, yLabel }: { points: [number, number][]; xLabel: string; yLabel: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const c = echarts.init(ref.current);
    c.setOption({ grid: { left: 52, right: 12, top: 12, bottom: 36 }, tooltip: {},
      xAxis: { type: "value", name: xLabel, nameLocation: "middle", nameGap: 22 },
      yAxis: { type: "value", name: yLabel },
      series: [{ type: "scatter", data: points, itemStyle: { color: cssVar("--accent") }, symbolSize: 7 }] });
    const ro = new ResizeObserver(() => c.resize()); ro.observe(ref.current);
    return () => { ro.disconnect(); c.dispose(); };
  }, [points, xLabel, yLabel]);
  return <div ref={ref} className="chart short" />;
}

export function BarChart({ labels, values }: { labels: string[]; values: number[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const c = echarts.init(ref.current);
    c.setOption({ grid: { left: 48, right: 8, top: 12, bottom: 28 }, xAxis: { type: "category", data: labels },
      yAxis: { type: "value" },
      series: [{ type: "bar", data: values.map((v) => ({ value: v, itemStyle: { color: v >= 0 ? cssVar("--ok") : cssVar("--bad") } })) }] });
    const ro = new ResizeObserver(() => c.resize()); ro.observe(ref.current);
    return () => { ro.disconnect(); c.dispose(); };
  }, [labels, values]);
  return <div ref={ref} className="chart short" />;
}
