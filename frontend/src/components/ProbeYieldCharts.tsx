import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

import { type ProbeYield, useProbeYield } from '../api/learning';
import { keyText } from '../lib/format';
import { ProblemAlert } from './ProblemAlert';

/** Each source's daily yield and its drift alerts (docs/12 §5, docs/18 §2 `/learning`, #520). */

const DAY_MS = 86_400_000;
// The app's tokens (src/index.css), as in EvaluationCharts.
const ACCENT = '#4a8ad6';
const WARNING = '#d9a441';
const SURFACE = '#131217';
const INK_SOFT = '#bdbdc0';
const MUTED = '#8a8c92';
const LINE = '#222224';
const RAISED = '#212023';
const AXIS = { fill: MUTED, fontSize: 12 };
const DIAMOND = 5;

// The days are UTC calendar days (docs/12 §5), so they are named in UTC, not IST.
const DAY = new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short', timeZone: 'UTC' });

function dayText(day: string): string {
  return DAY.format(new Date(`${day}T00:00:00Z`));
}

function bits(value: number): string {
  return `${value.toFixed(3)} bits`;
}

export interface YieldPoint {
  day: string;
  /** The day's mean yield, or null for a day without completed runs. */
  bits: number | null;
  runs: number;
  degraded: boolean;
}

export interface SourceYield {
  source: string;
  /** Every day of the window, in order. */
  points: YieldPoint[];
  alerts: ProbeYield['alerts'];
  degradedToday: boolean;
}

/** The window's days from the first to today, as `YYYY-MM-DD`. */
function daysOf(data: ProbeYield): string[] {
  const first = Date.parse(`${data.first_day}T00:00:00Z`);
  const last = Date.parse(`${data.today}T00:00:00Z`);
  const days: string[] = [];
  for (let at = first; at <= last; at += DAY_MS) days.push(new Date(at).toISOString().slice(0, 10));
  return days;
}

/** One series per source: degraded today first, then with an earlier alert, then by name. */
export function sourceYields(data: ProbeYield): SourceYield[] {
  const days = daysOf(data);
  const keys = new Set([...data.days, ...data.alerts].map((r) => r.source_key));
  const order = (s: SourceYield) => (s.degradedToday ? 0 : s.alerts.length > 0 ? 1 : 2);
  return [...keys]
    .map((source): SourceYield => {
      const rows = new Map(
        data.days.filter((r) => r.source_key === source).map((r) => [r.day, r] as const),
      );
      const alerts = data.alerts.filter((a) => a.source_key === source);
      const degraded = new Set(alerts.map((a) => a.day));
      return {
        source,
        points: days.map((day) => {
          const row = rows.get(day);
          return {
            day,
            bits: row?.mean_info_yield_bits ?? null,
            runs: row?.n ?? 0,
            degraded: degraded.has(day),
          };
        }),
        alerts,
        degradedToday: degraded.has(data.today),
      };
    })
    .sort((a, b) => order(a) - order(b) || a.source.localeCompare(b.source));
}

/** What a source's alerts say: how many days, and the last one's two means. */
export function alertText(s: SourceYield): string {
  const last = s.alerts.at(-1);
  if (!last) return 'No alert.';
  const days = s.alerts.length === 1 ? '1 day' : `${String(s.alerts.length)} days`;
  const when = s.degradedToday ? 'today' : `last on ${dayText(last.day)}`;
  return `Degraded on ${days}, ${when}: ${bits(last.recent_mean)} against a baseline of ${bits(last.baseline_mean)}.`;
}

function summary(s: SourceYield): string {
  const known = s.points.filter((p) => p.bits !== null);
  const first = known[0];
  const last = known.at(-1);
  if (!first || !last) return `${keyText(s.source)}: no completed runs. ${alertText(s)}`;
  return `${keyText(s.source)}: ${bits(first.bits ?? 0)} on ${dayText(first.day)}, ${bits(last.bits ?? 0)} on ${dayText(last.day)}. ${alertText(s)}`;
}

interface MarkProps {
  cx?: number | null;
  cy?: number | null;
}

/** A small point for each day with runs, so a lone day between gaps shows. */
function DayMark({ cx, cy }: MarkProps) {
  if (cx == null || cy == null) return null;
  return <circle cx={cx} cy={cy} r={1.5} fill={ACCENT} />;
}

/** Where a degraded day's mark goes: on its yield, or on the axis for a day without runs. */
function alertAt(point: YieldPoint): number | null {
  return point.degraded ? (point.bits ?? 0) : null;
}

/** A degraded day's mark. The alert rests on the days before, so the day may have no runs. */
function AlertMark({ cx, cy }: MarkProps) {
  if (cx == null || cy == null) return null;
  const corners = [
    [cx, cy - DIAMOND],
    [cx + DIAMOND, cy],
    [cx, cy + DIAMOND],
    [cx - DIAMOND, cy],
  ];
  return (
    <polygon
      points={corners.map((c) => c.join(',')).join(' ')}
      fill={WARNING}
      stroke={SURFACE}
      strokeWidth={2}
      paintOrder="stroke"
    />
  );
}

export function ProbeYieldCharts() {
  const found = useProbeYield();
  const sources = found.data ? sourceYields(found.data) : [];
  return (
    <section aria-labelledby="yield-title" className="mt-10 space-y-4">
      <div>
        <h2 id="yield-title" className="text-[20px] font-semibold">
          Probe yield
        </h2>
        <p className="mt-1 max-w-[80ch] text-[13px] text-muted">
          How much each source tells the Guardian, as its daily mean in bits. Each chart has its own
          scale. A diamond marks a day the yield was degraded against its own baseline: fraudsters
          may be coaching their victims’ answers.
        </p>
      </div>
      {found.isPending && <p className="text-[14px] text-muted">Loading the probe yields…</p>}
      {found.isError && (
        <ProblemAlert error={found.error} title="Could not load the probe yields" />
      )}
      {found.isSuccess && sources.length === 0 && (
        <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
          No yield yet. A daily job fills it from the Guardian’s completed probe runs.
        </p>
      )}
      {sources.length > 0 && (
        <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          {sources.map((s) => (
            <SourceChart key={s.source} series={s} />
          ))}
        </div>
      )}
    </section>
  );
}

function SourceChart({ series }: { series: SourceYield }) {
  const id = `yield-${series.source}`;
  const alerted = series.alerts.length > 0;
  return (
    <figure aria-labelledby={id} className="min-w-0 rounded-md bg-surface px-6 py-5">
      <figcaption id={id} className="text-[14px] font-semibold text-ink">
        {keyText(series.source)}
      </figcaption>
      <p className={`mt-1 text-[12px] ${alerted ? 'text-warning' : 'text-muted'}`}>
        {alerted && <span aria-hidden="true">◆ </span>}
        {alertText(series)}
      </p>
      <div role="img" aria-label={summary(series)} className="mt-3 h-[160px]">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart
            accessibilityLayer={false}
            data={series.points}
            margin={{ top: 8, right: 8, bottom: 0, left: 0 }}
          >
            <CartesianGrid stroke={LINE} vertical={false} />
            <XAxis
              dataKey="day"
              tickFormatter={dayText}
              tick={AXIS}
              stroke={LINE}
              minTickGap={32}
            />
            <YAxis tick={AXIS} stroke={LINE} width={40} domain={[0, 'auto']} />
            <Tooltip
              contentStyle={{ background: RAISED, border: `1px solid ${LINE}`, borderRadius: 6 }}
              labelStyle={{ color: INK_SOFT }}
              itemStyle={{ color: '#ffffff' }}
              cursor={{ stroke: MUTED }}
              labelFormatter={(day) => (typeof day === 'string' ? dayText(day) : '')}
              formatter={(value) => (typeof value === 'number' ? bits(value) : 'n/a')}
            />
            <Line
              dataKey="bits"
              name="Mean yield"
              stroke={ACCENT}
              strokeWidth={2}
              dot={<DayMark />}
              connectNulls={false}
              isAnimationActive={false}
            />
            <Line
              dataKey={alertAt}
              name="Degraded"
              stroke="none"
              dot={<AlertMark />}
              activeDot={false}
              tooltipType="none"
              isAnimationActive={false}
            />
          </LineChart>
        </ResponsiveContainer>
      </div>
      <details className="mt-3 text-[12px] text-soft">
        <summary className="cursor-pointer text-muted hover:text-ink">Show the figures</summary>
        <table className="mt-2 w-full text-left">
          <caption className="sr-only">{keyText(series.source)}: daily yield</caption>
          <thead className="text-muted">
            <tr>
              <th scope="col" className="py-1 pr-4 font-normal">
                Day (UTC)
              </th>
              <th scope="col" className="py-1 pr-4 text-right font-normal">
                Runs
              </th>
              <th scope="col" className="py-1 pr-4 text-right font-normal">
                Mean yield
              </th>
              <th scope="col" className="py-1 font-normal">
                Alert
              </th>
            </tr>
          </thead>
          <tbody>
            {series.points.map((p) => (
              <tr key={p.day}>
                <th scope="row" className="py-1 pr-4 font-normal">
                  {dayText(p.day)}
                </th>
                <td className="figure py-1 pr-4 text-right">{p.runs}</td>
                <td className="figure py-1 pr-4 text-right">
                  {p.bits === null ? '—' : bits(p.bits)}
                </td>
                <td className="py-1">{p.degraded ? 'Degraded' : ''}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}
