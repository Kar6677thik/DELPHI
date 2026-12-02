import type { ReactElement } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  LabelList,
  Legend,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

import type { EvaluationView, EstimateNumber } from '../api/evaluation';

/** The docs/22 §6 charts. Each one sits next to a table holding the same figures (the results
 * table and the probe yields), so no figure is shown by colour or position alone. */

const PERCENT = 100;
const INFO_YIELD = 'info_yield_bits[';
// The app's tokens (src/index.css): one accent for a single series; the lighter sky step for
// the second of two (median and p90 are one measure, so the two share a hue).
const ACCENT = '#4a8ad6';
const ACCENT_LIGHT = '#8cb8ec';
const INK_SOFT = '#bdbdc0';
const MUTED = '#8a8c92';
const LINE = '#222224';
const RAISED = '#212023';
const AXIS = { fill: MUTED, fontSize: 12 };
const TOOLTIP = {
  contentStyle: { background: RAISED, border: `1px solid ${LINE}`, borderRadius: 6 },
  labelStyle: { color: INK_SOFT },
  itemStyle: { color: '#ffffff' },
  cursor: { fill: LINE },
};
const BAR_RADIUS: [number, number, number, number] = [4, 4, 0, 0];

type Metrics = EvaluationView['metrics'];

function finite(value: EstimateNumber | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function valueOf(metrics: Metrics, policy: string, key: string): EstimateNumber | undefined {
  return metrics[policy]?.[key]?.value;
}

export interface TradeoffPoint {
  policy: string;
  holdPct: number;
  recallPct: number;
}

/** Genuine-hold rate against fraud recall (count), one point per policy that has both. */
export function tradeoffPoints(metrics: Metrics, policies: readonly string[]): TradeoffPoint[] {
  return policies.flatMap((policy) => {
    const hold = finite(valueOf(metrics, policy, 'genuine_hold_rate'));
    const recall = finite(valueOf(metrics, policy, 'fraud_recall_count'));
    return hold === null || recall === null
      ? []
      : [{ policy, holdPct: hold * PERCENT, recallPct: recall * PERCENT }];
  });
}

export interface ResolutionBar {
  policy: string;
  median: number | null;
  p90: number | null;
  unresolved: boolean; // a quantile is ∞: some holds were never resolved
}

/** Hold resolution time per policy, summarised by its median and p90 (docs/22 §4). */
export function resolutionBars(metrics: Metrics, policies: readonly string[]): ResolutionBar[] {
  return policies.flatMap((policy) => {
    const median = valueOf(metrics, policy, 'hold_resolution_minutes_median');
    const p90 = valueOf(metrics, policy, 'hold_resolution_minutes_p90');
    if (median === undefined && p90 === undefined) return [];
    return [
      {
        policy,
        median: finite(median),
        p90: finite(p90),
        unresolved: median === 'inf' || p90 === 'inf',
      },
    ];
  });
}

export interface ShareBar {
  policy: string;
  pct: number;
}

/** Label coverage of held payments, per policy. */
export function coverageBars(metrics: Metrics, policies: readonly string[]): ShareBar[] {
  return policies.flatMap((policy) => {
    const share = finite(valueOf(metrics, policy, 'label_coverage_held'));
    return share === null ? [] : [{ policy, pct: share * PERCENT }];
  });
}

export interface YieldBar {
  probe: string;
  bits: number;
}

/** DELPHI's information yield per probe, largest first. */
export function yieldBars(metrics: Metrics): YieldBar[] {
  const delphi = metrics.DELPHI ?? {};
  return Object.entries(delphi)
    .filter(([key]) => key.startsWith(INFO_YIELD))
    .flatMap(([key, estimate]) => {
      const bits = finite(estimate.value);
      return bits === null ? [] : [{ probe: key.slice(INFO_YIELD.length, -1), bits }];
    })
    .sort((a, b) => b.bits - a.bits || a.probe.localeCompare(b.probe));
}

const percent = (v: number) => `${v.toFixed(0)}%`;
const percentTip = (v: unknown) => (typeof v === 'number' ? `${v.toFixed(1)}%` : 'n/a');
const minutesTip = (v: unknown) => (typeof v === 'number' ? `${v.toFixed(1)} min` : 'n/a');
const bitsTip = (v: unknown) => (typeof v === 'number' ? `${v.toFixed(3)} bits` : 'n/a');

function ChartFigure({
  id,
  title,
  summary,
  note,
  children,
}: {
  id: string;
  title: string;
  summary: string;
  note?: string;
  children: ReactElement;
}) {
  return (
    <figure aria-labelledby={id} className="rounded-md bg-surface px-6 py-5">
      <figcaption id={id} className="text-[14px] font-semibold text-ink">
        {title}
      </figcaption>
      <div role="img" aria-label={summary} className="mt-3 h-[260px]">
        <ResponsiveContainer width="100%" height="100%">
          {children}
        </ResponsiveContainer>
      </div>
      {note && <p className="mt-2 text-[12px] text-muted">{note}</p>}
    </figure>
  );
}

/** The four docs/22 §6 charts for one run; a chart with no data is left out. */
export function EvaluationCharts({
  run,
  policies,
}: {
  run: EvaluationView;
  policies: readonly string[];
}) {
  const points = tradeoffPoints(run.metrics, policies);
  const resolution = resolutionBars(run.metrics, policies);
  const coverage = coverageBars(run.metrics, policies);
  const yields = yieldBars(run.metrics);
  const unresolved = resolution.filter((r) => r.unresolved).map((r) => r.policy);
  if (points.length + resolution.length + coverage.length + yields.length === 0) return null;
  return (
    <section aria-labelledby="charts-title" className="space-y-3">
      <h2 id="charts-title" className="text-[16px] font-semibold">
        Charts
      </h2>
      <div className="grid gap-4 lg:grid-cols-2">
        {points.length > 0 && (
          <ChartFigure
            id="chart-tradeoff"
            title="Genuine-hold rate against fraud recall"
            summary={points
              .map(
                (p) =>
                  `${p.policy}: ${p.holdPct.toFixed(1)}% genuine held, ${p.recallPct.toFixed(1)}% fraud recalled`,
              )
              .join('; ')}
            note="Up and to the left is better: more fraud stopped, fewer genuine payments held."
          >
            <ScatterChart
              accessibilityLayer={false}
              margin={{ top: 16, right: 24, bottom: 8, left: 0 }}
            >
              <CartesianGrid stroke={LINE} />
              <XAxis
                type="number"
                dataKey="holdPct"
                name="Genuine-hold rate"
                tickFormatter={percent}
                tick={AXIS}
                stroke={LINE}
                domain={[0, 'auto']}
              />
              <YAxis
                type="number"
                dataKey="recallPct"
                name="Fraud recall"
                tickFormatter={percent}
                tick={AXIS}
                stroke={LINE}
                domain={[0, PERCENT]}
              />
              <Tooltip {...TOOLTIP} formatter={percentTip} />
              <Scatter data={points} fill={ACCENT} isAnimationActive={false}>
                <LabelList dataKey="policy" position="top" fill={INK_SOFT} fontSize={12} />
              </Scatter>
            </ScatterChart>
          </ChartFigure>
        )}
        {resolution.length > 0 && (
          <ChartFigure
            id="chart-resolution"
            title="Hold resolution time (median and p90)"
            summary={resolution
              .map(
                (r) =>
                  `${r.policy}: median ${minutesTip(r.median)}, p90 ${minutesTip(r.p90)}${r.unresolved ? ', some holds unresolved' : ''}`,
              )
              .join('; ')}
            note={
              unresolved.length > 0
                ? `No bar where the time is ∞ (holds never resolved): ${unresolved.join(', ')}.`
                : undefined
            }
          >
            <BarChart
              accessibilityLayer={false}
              data={resolution}
              barGap={2}
              margin={{ top: 8, right: 8, bottom: 0, left: 0 }}
            >
              <CartesianGrid stroke={LINE} vertical={false} />
              <XAxis dataKey="policy" tick={AXIS} stroke={LINE} />
              <YAxis tick={AXIS} stroke={LINE} unit=" min" width={64} />
              <Tooltip {...TOOLTIP} formatter={minutesTip} />
              <Legend wrapperStyle={{ color: INK_SOFT, fontSize: 12 }} />
              <Bar
                dataKey="median"
                name="Median"
                fill={ACCENT}
                radius={BAR_RADIUS}
                isAnimationActive={false}
              />
              <Bar
                dataKey="p90"
                name="p90"
                fill={ACCENT_LIGHT}
                radius={BAR_RADIUS}
                isAnimationActive={false}
              />
            </BarChart>
          </ChartFigure>
        )}
        {yields.length > 0 && (
          <ChartFigure
            id="chart-yield"
            title="Information yield per probe (DELPHI)"
            summary={yields.map((y) => `${y.probe}: ${bitsTip(y.bits)}`).join('; ')}
          >
            <BarChart
              accessibilityLayer={false}
              data={yields}
              layout="vertical"
              margin={{ top: 0, right: 16, bottom: 0, left: 0 }}
            >
              <CartesianGrid stroke={LINE} horizontal={false} />
              <XAxis type="number" tick={AXIS} stroke={LINE} unit=" bits" />
              <YAxis type="category" dataKey="probe" tick={AXIS} stroke={LINE} width={150} />
              <Tooltip {...TOOLTIP} formatter={bitsTip} />
              <Bar
                dataKey="bits"
                name="Bits"
                fill={ACCENT}
                radius={[0, 4, 4, 0]}
                isAnimationActive={false}
              />
            </BarChart>
          </ChartFigure>
        )}
        {coverage.length > 0 && (
          <ChartFigure
            id="chart-coverage"
            title="Label coverage (held, 7 days)"
            summary={coverage.map((c) => `${c.policy}: ${c.pct.toFixed(1)}%`).join('; ')}
          >
            <BarChart
              accessibilityLayer={false}
              data={coverage}
              margin={{ top: 8, right: 8, bottom: 0, left: 0 }}
            >
              <CartesianGrid stroke={LINE} vertical={false} />
              <XAxis dataKey="policy" tick={AXIS} stroke={LINE} />
              <YAxis tick={AXIS} stroke={LINE} tickFormatter={percent} domain={[0, PERCENT]} />
              <Tooltip {...TOOLTIP} formatter={percentTip} />
              <Bar
                dataKey="pct"
                name="Label coverage"
                fill={ACCENT}
                radius={BAR_RADIUS}
                isAnimationActive={false}
              />
            </BarChart>
          </ChartFigure>
        )}
      </div>
    </section>
  );
}
