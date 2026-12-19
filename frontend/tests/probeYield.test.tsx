import { cleanup, screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { cloneElement, type ReactElement } from 'react';
import { describe, expect, it, vi } from 'vitest';

import type { ProbeYield } from '../src/api/learning';
import { alertText, sourceYields } from '../src/components/ProbeYieldCharts';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

// jsdom has no layout: give each chart a size, so that it draws.
vi.mock('recharts', async (original) => ({
  ...(await original<typeof import('recharts')>()),
  ResponsiveContainer: ({
    children,
  }: {
    children: ReactElement<{ width: number; height: number }>;
  }) => cloneElement(children, { width: 400, height: 160 }),
}));

const PATH = '/api/v1/learning/probe-yield';

function row(source_key: string, day: string, mean_info_yield_bits: number, n = 12) {
  return { source_key, day, n, mean_info_yield_bits };
}

function alert(source_key: string, day: string) {
  return {
    alert: 'PROBE_YIELD_DEGRADED',
    source_key,
    day,
    recent_mean: 0.1,
    baseline_mean: 0.25,
    recent_count: 60,
  };
}

/** Three days: CALL_STATUS degraded today, OTP degraded earlier, CRM_CALL never. */
const DATA: ProbeYield = {
  as_of: '2026-11-22T10:00:00Z',
  first_day: '2026-11-20',
  today: '2026-11-22',
  days: [
    row('CRM_CALL', '2026-11-20', 0.3),
    row('OTP', '2026-11-20', 0.2),
    row('CALL_STATUS', '2026-11-20', 0.2),
    row('CALL_STATUS', '2026-11-22', 0.05),
  ],
  alerts: [
    alert('CALL_STATUS', '2026-11-21'),
    alert('CALL_STATUS', '2026-11-22'),
    alert('OTP', '2026-11-20'),
  ],
};

describe('the probe yield series (docs/12 §5)', () => {
  it('gives each source every day, with a gap for a day without runs', () => {
    const [first] = sourceYields(DATA);
    expect(first?.points).toEqual([
      { day: '2026-11-20', bits: 0.2, runs: 12, degraded: false },
      { day: '2026-11-21', bits: null, runs: 0, degraded: true },
      { day: '2026-11-22', bits: 0.05, runs: 12, degraded: true },
    ]);
  });

  it('puts the sources degraded today first, then those with an earlier alert', () => {
    expect(sourceYields(DATA).map((s) => s.source)).toEqual(['CALL_STATUS', 'OTP', 'CRM_CALL']);
  });

  it('says how long a source was degraded, and by how much', () => {
    expect(sourceYields(DATA).map(alertText)).toEqual([
      'Degraded on 2 days, today: 0.100 bits against a baseline of 0.250 bits.',
      'Degraded on 1 day, last on 20 Nov: 0.100 bits against a baseline of 0.250 bits.',
      'No alert.',
    ]);
  });
});

describe('the probe yield charts (docs/18 §2, #520)', () => {
  it('draws one chart per source, with its alerts and its figures in words', async () => {
    setMockSession('viewer');
    server.use(http.get(PATH, () => HttpResponse.json(DATA)));
    const { user } = renderApp('/learning');
    const figure = within(await screen.findByRole('figure', { name: 'Call status' }));
    expect(
      figure.getByRole('img', {
        name: /0\.200 bits on 20 Nov, 0\.050 bits on 22 Nov\. Degraded on 2 days, today/,
      }),
    ).toBeInTheDocument();
    expect(screen.getAllByRole('figure')).toHaveLength(3);
    // One diamond per degraded day, the one without runs (21 Nov) included.
    const chart = figure.getByRole('img');
    expect(chart.querySelectorAll('polygon')).toHaveLength(2);
    expect(chart.querySelectorAll('circle')).toHaveLength(2);
    await user.click(figure.getByText('Show the figures'));
    const table = within(figure.getByRole('table', { name: 'Call status: daily yield' }));
    expect(table.getByRole('row', { name: /21 Nov 0 — Degraded/ })).toBeInTheDocument();
    expect(table.getByRole('row', { name: /22 Nov 12 0\.050 bits Degraded/ })).toBeInTheDocument();
    const calm = within(screen.getByRole('figure', { name: 'CRM call' }));
    await user.click(calm.getByText('Show the figures'));
    expect(calm.getAllByRole('row')).toHaveLength(4); // the header, and every day of the window
    expect(calm.getByRole('row', { name: /21 Nov 0 —/ })).toBeInTheDocument();
  });

  it('says when there is no yield yet, and when it cannot be read', async () => {
    setMockSession('viewer');
    renderApp('/learning');
    expect(await screen.findByText(/No yield yet/)).toBeVisible();
    cleanup();
    server.use(
      http.get(PATH, ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such route.', request.url),
      ),
    );
    renderApp('/learning');
    expect(await screen.findByText('Could not load the probe yields')).toBeVisible();
  });
});
