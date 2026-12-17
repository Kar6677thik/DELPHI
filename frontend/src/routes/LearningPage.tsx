import { lazy, type ReactNode, Suspense, useState } from 'react';
import { Link } from 'react-router';

import {
  DEFAULT_TRACE_WINDOW,
  type HeatmapCell,
  type TraceAnalytics,
  TRACE_WINDOWS,
  type TraceWindow,
  useTraceAnalytics,
} from '../api/learning';
import { LearningRuns } from '../components/LearningRuns';
import { ProblemAlert } from '../components/ProblemAlert';
import { SectionBoundary } from '../components/SectionBoundary';
import { humanise, keyText } from '../lib/format';

// Its own chunk: the rest of the page need not wait for the chart library.
const ProbeYieldCharts = lazy(() =>
  import('../components/ProbeYieldCharts').then((m) => ({ default: m.ProbeYieldCharts })),
);

const PERCENT = 100;
// The heatmap's one hue (the accent, --color-accent), stronger for more requests. The strongest
// cell stays dark enough for white figures (≥ 4.5:1 on the surface).
const HEAT_RGB = '74 138 214';
const HEAT_MIN_ALPHA = 0.1;
const HEAT_ALPHA_RANGE = 0.6;

// Stored in UTC, shown in IST (docs/README), whatever the browser's zone.
const WHEN = new Intl.DateTimeFormat('en-IN', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'Asia/Kolkata',
});

function share(value: number | null): string {
  return value === null ? 'n/a' : `${(value * PERCENT).toFixed(1)}%`;
}

function minutes(value: number): string {
  return `${value.toFixed(1)} min`;
}

/** "1 case", "2 cases". */
function counted(n: number, noun: string): string {
  return `${String(n)} ${noun}${n === 1 ? '' : 's'}`;
}

function bits(value: number): string {
  return Number(value.toPrecision(3)).toString();
}

export interface HeatmapRow {
  source: string;
  total: number;
  /** Requests at positions 1…positions.length; the last pools later ones when `pooled`. */
  counts: number[];
}

export interface HeatmapGrid {
  positions: number[];
  /** True when the last column holds every request from that position on. */
  pooled: boolean;
  rows: HeatmapRow[];
  max: number;
}

/** The heatmap's cells as a grid: a row per source (most requested first), a column per
 * position up to the furthest one requested. */
export function heatmapGrid(cells: readonly HeatmapCell[], heatmapPositions: number): HeatmapGrid {
  const last = Math.max(0, ...cells.map((c) => c.position));
  const positions = Array.from({ length: last }, (_, i) => i + 1);
  const bySource = new Map<string, number[]>();
  for (const c of cells) {
    const counts = bySource.get(c.source_key) ?? positions.map(() => 0);
    counts[c.position - 1] = (counts[c.position - 1] ?? 0) + c.requests;
    bySource.set(c.source_key, counts);
  }
  const rows = [...bySource]
    .map(([source, counts]) => ({ source, counts, total: counts.reduce((a, b) => a + b, 0) }))
    .sort((a, b) => b.total - a.total || a.source.localeCompare(b.source));
  return {
    positions,
    pooled: last > 0 && last >= heatmapPositions,
    rows,
    max: Math.max(0, ...rows.flatMap((r) => r.counts)),
  };
}

function Figure({ term, value, children }: { term: string; value: string; children: string }) {
  return (
    <div className="rounded-md bg-surface px-6 py-5">
      <dt className="text-[12px] text-muted">{term}</dt>
      <dd className="figure mt-2 text-[32px] leading-none">{value}</dd>
      <dd className="mt-3 text-[13px] text-soft">{children}</dd>
    </div>
  );
}

function Headline({ data }: { data: TraceAnalytics }) {
  const { agreement, stalls, uncertainty } = data;
  return (
    <dl className="grid gap-4 md:grid-cols-3">
      <Figure term="Agreement with the console" value={share(agreement.rate)}>
        {agreement.requests === 0
          ? 'No evidence was requested.'
          : `${String(agreement.top_ranked)} of ${counted(agreement.requests, 'evidence request')} ${agreement.requests === 1 ? 'was' : 'were'} for the source the console ranked first.`}
      </Figure>
      <Figure term="Stalled cases" value={share(stalls.share)}>
        {stalls.cases === 0
          ? 'No case was worked.'
          : `${String(stalls.stalled)} of ${counted(stalls.cases, 'case')} waited more than ${String(stalls.stall_minutes)} min between two investigator actions.`}
      </Figure>
      <Figure
        term="Uncertainty reduced per investigator minute"
        value={
          uncertainty.bits_per_minute === null ? 'n/a' : `${bits(uncertainty.bits_per_minute)} bits`
        }
      >
        {uncertainty.records === 0
          ? 'No evidence was requested.'
          : `${bits(uncertainty.entropy_reduced_bits)} bits over ${minutes(uncertainty.evidence_minutes)} of evidence work (${counted(uncertainty.records, 'request')}).`}
      </Figure>
    </dl>
  );
}

function heat(n: number, max: number): string | undefined {
  if (n === 0 || max === 0) return undefined;
  return `rgb(${HEAT_RGB} / ${String(HEAT_MIN_ALPHA + (HEAT_ALPHA_RANGE * n) / max)})`;
}

function OrderHeatmap({ data }: { data: TraceAnalytics }) {
  const grid = heatmapGrid(data.order_heatmap, data.heatmap_positions);
  const lastLabel = (p: number) =>
    grid.pooled && p === grid.positions.length ? `${String(p)}+` : String(p);
  return (
    <section aria-labelledby="heatmap-title" className="space-y-3">
      <h3 id="heatmap-title" className="text-[16px] font-semibold">
        The order evidence is requested in
      </h3>
      <p className="text-[13px] text-muted">
        How often each source was requested at each place in its case: 1 is the case’s first
        request.
        {grid.pooled &&
          ` Column ${lastLabel(grid.positions.length)} counts every request from position ${String(grid.positions.length)} on.`}
      </p>
      {grid.rows.length === 0 ? (
        <Empty>No evidence was requested.</Empty>
      ) : (
        // Focusable, so the keyboard can scroll it on a narrow screen.
        <div
          role="region"
          aria-labelledby="heatmap-title"
          tabIndex={0}
          className="overflow-x-auto rounded-md bg-surface px-4 py-5 sm:px-8"
        >
          <table className="w-full text-left text-[14px]">
            <caption className="sr-only">
              Evidence requests by source and by their position in the case
            </caption>
            <thead className="text-[12px] text-muted">
              <tr className="border-b border-line">
                <th scope="col" className="py-2 pr-6 font-normal">
                  Source
                </th>
                {grid.positions.map((p) => (
                  <th key={p} scope="col" className="px-1 py-2 text-center font-normal">
                    {lastLabel(p)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {grid.rows.map((row) => (
                <tr key={row.source}>
                  <th scope="row" className="py-1 pr-6 font-normal whitespace-nowrap text-soft">
                    {keyText(row.source)}
                  </th>
                  {row.counts.map((n, i) => (
                    <td key={grid.positions[i]} className="p-[1px]">
                      <span
                        title={`${keyText(row.source)}, request ${lastLabel(i + 1)}: ${String(n)}`}
                        style={{ backgroundColor: heat(n, grid.max) }}
                        className={`figure block min-w-[44px] rounded-[4px] px-2 py-2 text-center ${n === 0 ? 'text-muted' : 'text-ink'}`}
                      >
                        {n}
                      </span>
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function Stalls({ data }: { data: TraceAnalytics }) {
  const longest = data.stalls.longest;
  return (
    <section aria-labelledby="stalls-title" className="space-y-3">
      <h3 id="stalls-title" className="text-[16px] font-semibold">
        The longest stalls
      </h3>
      {longest.length === 0 ? (
        <Empty>
          No case waited more than {data.stalls.stall_minutes} min between investigator actions.
        </Empty>
      ) : (
        <div className="rounded-md bg-surface px-8 py-5">
          <table className="w-full text-left text-[14px]">
            <caption className="sr-only">The cases with the longest gaps</caption>
            <thead className="text-[12px] text-muted">
              <tr className="border-b border-line">
                <th scope="col" className="py-2 pr-6 font-normal">
                  Case
                </th>
                <th scope="col" className="py-2 text-right font-normal">
                  Longest gap
                </th>
              </tr>
            </thead>
            <tbody>
              {longest.map((s) => (
                <tr key={s.case_id} className="border-b border-line last:border-0">
                  <th scope="row" className="py-3 pr-6 font-normal">
                    {/* The whole id: UUIDv7s of cases opened within ~65 s share a prefix. */}
                    <Link
                      to={`/cases/${s.case_id}`}
                      className="font-mono break-all text-soft underline decoration-control underline-offset-4 hover:text-ink"
                    >
                      Case {s.case_id}
                    </Link>
                  </th>
                  <td className="figure py-3 text-right text-ink">
                    {minutes(s.longest_gap_minutes)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function TimeToDisposition({ data }: { data: TraceAnalytics }) {
  const rows = data.time_to_disposition;
  return (
    <section aria-labelledby="disposition-title" className="space-y-3">
      <h3 id="disposition-title" className="text-[16px] font-semibold">
        Time to disposition
      </h3>
      {rows.length === 0 ? (
        <Empty>No case was disposed.</Empty>
      ) : (
        <div className="rounded-md bg-surface px-8 py-5">
          <table className="w-full text-left text-[14px]">
            <caption className="sr-only">Median time to disposition by case type</caption>
            <thead className="text-[12px] text-muted">
              <tr className="border-b border-line">
                <th scope="col" className="py-2 pr-6 font-normal">
                  Case type
                </th>
                <th scope="col" className="py-2 pr-6 text-right font-normal">
                  Disposed
                </th>
                <th scope="col" className="py-2 text-right font-normal">
                  Median
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((d) => (
                <tr key={d.case_type} className="border-b border-line last:border-0">
                  <th scope="row" className="py-3 pr-6 font-normal text-soft">
                    {humanise(d.case_type)}
                  </th>
                  <td className="figure py-3 pr-6 text-right text-ink">{d.disposed}</td>
                  <td className="figure py-3 text-right text-ink">{minutes(d.median_minutes)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
      {children}
    </p>
  );
}

function TraceSection({ days }: { days: TraceWindow }) {
  const traces = useTraceAnalytics(days);
  if (traces.isPending) {
    return <p className="text-[14px] text-muted">Loading the trace analytics…</p>;
  }
  if (traces.isError) {
    return <ProblemAlert error={traces.error} title="Could not load the trace analytics" />;
  }
  const data = traces.data;
  const idle =
    data.agreement.requests === 0 &&
    data.stalls.cases === 0 &&
    data.time_to_disposition.length === 0;
  return (
    <div className="space-y-6">
      <p className="text-[13px] text-muted">
        From {WHEN.format(new Date(data.since))} to {WHEN.format(new Date(data.as_of))} IST, over
        what investigators did in the console. The figures are refreshed at most once a minute.
      </p>
      {idle ? (
        <Empty>No investigator worked a case in the last {data.window_days} days.</Empty>
      ) : (
        <>
          <Headline data={data} />
          <OrderHeatmap data={data} />
          <div className="grid gap-6 lg:grid-cols-2">
            <Stalls data={data} />
            <TimeToDisposition data={data} />
          </div>
        </>
      )}
    </div>
  );
}

/** The Learning page (docs/18 §2 `/learning`, docs/12 §6). */
export function LearningPage() {
  const [days, setDays] = useState<TraceWindow>(DEFAULT_TRACE_WINDOW);
  return (
    <section aria-labelledby="learning-title" className="max-w-[1320px]">
      <h1 id="learning-title" className="text-[26px] font-semibold tracking-tight">
        Learning
      </h1>
      <p className="mt-1 text-[14px] text-muted">
        What the outcomes and the investigators’ work teach DELPHI.
      </p>
      <LearningRuns />
      <SectionBoundary title="Could not load the probe yield charts">
        <Suspense
          fallback={<p className="mt-10 text-[14px] text-muted">Loading the probe yields…</p>}
        >
          <ProbeYieldCharts />
        </Suspense>
      </SectionBoundary>
      <section aria-labelledby="traces-title" className="mt-10 space-y-4">
        <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
          <h2 id="traces-title" className="text-[20px] font-semibold">
            Investigator traces
          </h2>
          <label className="ml-auto flex items-center gap-2 text-[13px] text-muted">
            Window
            <select
              value={days}
              onChange={(e) => {
                setDays(Number(e.target.value) as TraceWindow);
              }}
              className="rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink"
            >
              {TRACE_WINDOWS.map((d) => (
                <option key={d} value={d}>
                  Last {d} days
                </option>
              ))}
            </select>
          </label>
        </div>
        <TraceSection days={days} />
      </section>
      <p className="mt-10 rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
        Still being built on this page: the off-policy evaluation table.
      </p>
    </section>
  );
}
