import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import type { EvaluationView } from '../src/api/evaluation';
import {
  coverageBars,
  EvaluationCharts,
  resolutionBars,
  tradeoffPoints,
  yieldBars,
} from '../src/components/EvaluationCharts';

type Estimate = {
  value: number | 'inf' | null;
  low: number | 'inf' | null;
  high: number | 'inf' | null;
};

function e(value: number | 'inf' | null): Estimate {
  return { value, low: value, high: value };
}

const METRICS: EvaluationView['metrics'] = {
  B1: {
    genuine_hold_rate: e(0.12),
    fraud_recall_count: e(0.3),
    hold_resolution_minutes_median: e(940.8),
    hold_resolution_minutes_p90: e('inf'),
    label_coverage_held: e(0.4),
  },
  B2: { genuine_hold_rate: e(null), fraud_recall_count: e(0.1), label_coverage_held: e(null) },
  DELPHI: {
    genuine_hold_rate: e(0.02),
    fraud_recall_count: e(0.5),
    hold_resolution_minutes_median: e(12.5),
    hold_resolution_minutes_p90: e(30),
    label_coverage_held: e(0.9),
    'info_yield_bits[PURPOSE_QUESTION]': e(0.1),
    'info_yield_bits[OTP]': e(0.4),
    'info_yield_bits[UNSEEN]': e(null),
  },
};
const POLICIES = ['B1', 'B2', 'DELPHI', 'DELPHI-myopic'];

describe('the evaluation charts (docs/22 §6)', () => {
  it('plots each policy that has both rates, as percentages', () => {
    expect(tradeoffPoints(METRICS, POLICIES)).toEqual([
      { policy: 'B1', holdPct: 12, recallPct: 30 },
      { policy: 'DELPHI', holdPct: 2, recallPct: 50 },
    ]);
  });

  it('leaves out an unresolved (∞) resolution time, and says so', () => {
    expect(resolutionBars(METRICS, POLICIES)).toEqual([
      { policy: 'B1', median: 940.8, p90: null, unresolved: true },
      { policy: 'DELPHI', median: 12.5, p90: 30, unresolved: false },
    ]);
  });

  it('shows label coverage per policy, and the probes by yield, largest first', () => {
    expect(coverageBars(METRICS, POLICIES)).toEqual([
      { policy: 'B1', pct: 40 },
      { policy: 'DELPHI', pct: 90 },
    ]);
    expect(yieldBars(METRICS)).toEqual([
      { probe: 'OTP', bits: 0.4 },
      { probe: 'PURPOSE_QUESTION', bits: 0.1 },
    ]);
  });

  it('names each chart and describes its figures in text', () => {
    const run = { metrics: METRICS } as EvaluationView;
    render(<EvaluationCharts run={run} policies={POLICIES} />);
    for (const title of [
      'Genuine-hold rate against fraud recall',
      'Hold resolution time (median and p90)',
      'Information yield per probe (DELPHI)',
      'Label coverage (held, 7 days)',
    ]) {
      expect(screen.getByRole('figure', { name: title })).toBeInTheDocument();
    }
    expect(
      screen.getByRole('img', { name: /B1: 12\.0% genuine held, 30\.0% fraud recalled/ }),
    ).toBeInTheDocument();
    expect(screen.getByText(/holds never resolved\): B1\./)).toBeInTheDocument();
  });

  it('draws nothing for a run with no chartable figures', () => {
    const { container } = render(
      <EvaluationCharts run={{ metrics: {} } as EvaluationView} policies={POLICIES} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
