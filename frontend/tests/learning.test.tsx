import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import type { OpeEstimate, OpeView, TraceAnalytics } from '../src/api/learning';
import { heatmapGrid } from '../src/routes/LearningPage';
import { MOCK_TRACE_ANALYTICS, problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

const STALLED = '01930000-0000-7000-8000-00000000ca5e';

/** docs/09 §5's figures for a window with two cases worked (as the api's worked example). */
const BUSY: TraceAnalytics = {
  ...MOCK_TRACE_ANALYTICS,
  agreement: { requests: 5, top_ranked: 3, rate: 0.6 },
  heatmap_positions: 3,
  order_heatmap: [
    { source_key: 'LINKED_COMPLAINTS', position: 1, requests: 1 },
    { source_key: 'CRM_CONTACT_HISTORY', position: 1, requests: 1 },
    { source_key: 'CRM_CONTACT_HISTORY', position: 2, requests: 2 },
    { source_key: 'CRM_CONTACT_HISTORY', position: 3, requests: 1 },
  ],
  stalls: {
    stall_minutes: 10,
    cases: 2,
    stalled: 1,
    share: 0.5,
    longest: [{ case_id: STALLED, longest_gap_minutes: 11 }],
  },
  time_to_disposition: [{ case_type: 'PAYMENT_HOLD', disposed: 2, median_minutes: 14.5 }],
  uncertainty: {
    records: 5,
    entropy_reduced_bits: 1.234567,
    evidence_minutes: 27,
    bits_per_minute: 0.045725,
  },
};

describe('the order heatmap grid', () => {
  it('puts each source on a row, most requested first, with a column per position', () => {
    const grid = heatmapGrid(BUSY.order_heatmap, 3);
    expect(grid.positions).toEqual([1, 2, 3]);
    expect(grid.pooled).toBe(true);
    expect(grid.rows).toEqual([
      { source: 'CRM_CONTACT_HISTORY', total: 4, counts: [1, 2, 1] },
      { source: 'LINKED_COMPLAINTS', total: 1, counts: [1, 0, 0] },
    ]);
    expect(grid.max).toBe(2);
  });

  it('pools nothing when no request reached the last position', () => {
    const grid = heatmapGrid(BUSY.order_heatmap, 8);
    expect(grid.positions).toEqual([1, 2, 3]);
    expect(grid.pooled).toBe(false);
  });

  it('is empty without requests', () => {
    expect(heatmapGrid([], 8)).toEqual({ positions: [], pooled: false, rows: [], max: 0 });
  });
});

describe('the Learning page (docs/18 §2, docs/12 §6)', () => {
  it('shows the four trace analytics', async () => {
    setMockSession('viewer');
    server.use(http.get('/api/v1/learning/trace-analytics', () => HttpResponse.json(BUSY)));
    renderApp('/learning');

    // The headline figures, with what each counts.
    const agreement = await screen.findByText('Agreement with the console');
    expect(agreement.parentElement).toHaveTextContent('60.0%');
    expect(agreement.parentElement).toHaveTextContent(
      '3 of 5 evidence requests were for the source the console ranked first.',
    );
    expect(screen.getByText('Stalled cases').parentElement).toHaveTextContent(
      '50.0%1 of 2 cases waited more than 10 min between two investigator actions.',
    );
    expect(
      screen.getByText('Uncertainty reduced per investigator minute').parentElement,
    ).toHaveTextContent('0.0457 bits1.23 bits over 27.0 min of evidence work (5 requests).');

    // The heatmap: sources by position; the last column pools later requests.
    const heatmap = within(
      screen.getByRole('table', {
        name: 'Evidence requests by source and by their position in the case',
      }),
    );
    expect(heatmap.getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Source',
      '1',
      '2',
      '3+',
    ]);
    const crm = within(heatmap.getByRole('row', { name: /CRM contact history/ }));
    expect(crm.getAllByRole('cell').map((c) => c.textContent)).toEqual(['1', '2', '1']);
    expect(screen.getByText(/Column 3\+ counts every request from position 3 on/)).toBeVisible();

    // The longest stall links to its case, and the median time to disposition by type.
    expect(screen.getByRole('link', { name: `Case ${STALLED}` })).toHaveAttribute(
      'href',
      `/cases/${STALLED}`,
    );
    expect(screen.getByRole('cell', { name: '11.0 min' })).toBeInTheDocument();
    const disposition = within(
      screen.getByRole('table', { name: 'Median time to disposition by case type' }),
    );
    const hold = within(disposition.getByRole('row', { name: /Payment hold/ }));
    expect(hold.getAllByRole('cell').map((c) => c.textContent)).toEqual(['2', '14.5 min']);
  });

  it('names each stalled case by its whole id', async () => {
    // UUIDv7: cases opened within ~65 s share their first eight characters.
    const first = '01930000-0000-7000-8000-00000000ca5e';
    const second = '01930000-0001-7000-8000-0000000b0a75';
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/learning/trace-analytics', () =>
        HttpResponse.json({
          ...BUSY,
          stalls: {
            ...BUSY.stalls,
            stalled: 2,
            share: 1,
            longest: [
              { case_id: first, longest_gap_minutes: 30 },
              { case_id: second, longest_gap_minutes: 11 },
            ],
          },
        }),
      ),
    );
    renderApp('/learning');
    const links = await screen.findAllByRole('link', { name: /^Case 01930000/ });
    expect(links.map((l) => l.textContent)).toEqual([`Case ${first}`, `Case ${second}`]);
    expect(links.map((l) => l.getAttribute('href'))).toEqual([
      `/cases/${first}`,
      `/cases/${second}`,
    ]);
  });

  it('asks for the window chosen', async () => {
    setMockSession('viewer');
    const asked: string[] = [];
    server.use(
      http.get('/api/v1/learning/trace-analytics', ({ request }) => {
        const days = new URL(request.url).searchParams.get('days') ?? '';
        asked.push(days);
        return HttpResponse.json({ ...BUSY, window_days: Number(days) });
      }),
    );
    const { user } = renderApp('/learning');
    await screen.findByText('Agreement with the console');
    expect(asked).toEqual(['30']);
    await user.selectOptions(screen.getByRole('combobox', { name: 'Window' }), 'Last 7 days');
    await screen.findByText('Agreement with the console');
    expect(asked).toEqual(['30', '7']);
  });

  it('says what is missing when cases were worked without evidence', async () => {
    setMockSession('viewer');
    const quiet: TraceAnalytics = {
      ...MOCK_TRACE_ANALYTICS,
      stalls: { stall_minutes: 10, cases: 1, stalled: 0, share: 0, longest: [] },
      time_to_disposition: [{ case_type: 'ACCOUNT_REVIEW', disposed: 1, median_minutes: 4 }],
    };
    server.use(http.get('/api/v1/learning/trace-analytics', () => HttpResponse.json(quiet)));
    renderApp('/learning');
    const agreement = await screen.findByText('Agreement with the console');
    expect(agreement.parentElement).toHaveTextContent('n/aNo evidence was requested.');
    expect(
      screen.getByText('Uncertainty reduced per investigator minute').parentElement,
    ).toHaveTextContent('n/aNo evidence was requested.');
    expect(screen.getByText('Stalled cases').parentElement).toHaveTextContent(
      '0.0%0 of 1 case waited',
    );
    expect(screen.queryByRole('table', { name: /by their position/ })).not.toBeInTheDocument();
    expect(
      screen.getByText('No case waited more than 10 min between investigator actions.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('row', { name: /Account review/ })).toHaveTextContent('4.0 min');
  });

  it('says when no investigator worked a case', async () => {
    setMockSession('viewer');
    renderApp('/learning');
    expect(
      await screen.findByText('No investigator worked a case in the last 30 days.'),
    ).toBeInTheDocument();
    expect(screen.queryByText('Agreement with the console')).not.toBeInTheDocument();
  });

  it('shows why the analytics could not load', async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/learning/trace-analytics', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such route.', request.url),
      ),
    );
    renderApp('/learning');
    expect(await screen.findByText('Could not load the trace analytics')).toBeInTheDocument();
  });
});

describe('off-policy evaluation (docs/12 §3, FR-LRN-03, #521)', () => {
  const CONFIG = { bootstrap_resamples: 1000, min_ess: 30, min_support_coverage: 0.5 };
  const row = (policy: string, extra: Partial<OpeEstimate>): OpeEstimate => ({
    policy,
    status: 'OK',
    value: 0.678,
    ci_low: 0.5,
    ci_high: 0.81,
    ess: 40,
    n: 40,
    support_gap: 0,
    support_coverage: 1,
    ...extra,
  });
  const TABLE: OpeView = {
    learning_run_id: '01930000-0000-7000-8000-0000000000e1',
    computed_at: '2026-12-01T06:30:00Z',
    sessions: 43,
    rounds: 40,
    left_out: 2,
    rebuild_mismatch: 1,
    estimates: [
      row('logged', {}),
      row('myopic VoI greedy', { value: -0.25, ci_low: -0.4, ci_high: -0.1, ess: 36 }),
      row('OTP-first (if eligible) else greedy', {
        status: 'UNSUPPORTED',
        value: null,
        ci_low: null,
        ci_high: null,
        ess: 4,
        support_gap: 36,
        support_coverage: 0.1,
      }),
      row('uniform over E', {
        status: 'INSUFFICIENT_DATA',
        value: null,
        ci_low: null,
        ci_high: null,
        ess: 5.3,
      }),
    ],
    pending_targets: ['greedy under candidate KB'],
    config: CONFIG,
  };

  it('shows each policy, with unsupported and insufficient rows saying so', async () => {
    server.use(http.get('/api/v1/learning/ope', () => HttpResponse.json(TABLE)));
    setMockSession('viewer');
    renderApp('/learning');
    const table = await screen.findByRole('table', {
      name: 'Off-policy evaluation of the first active probe',
    });
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows.map((r) => within(r).getByRole('rowheader').textContent)).toEqual([
      'Logged policy (what ran)',
      'myopic VoI greedy',
      'OTP-first (if eligible) else greedy',
      'uniform over E',
    ]);
    expect(rows[0]).toHaveTextContent('+0.678 bits+0.500 bits to +0.810 bits40.0100%');
    expect(rows[1]).toHaveTextContent('−0.250 bits');
    expect(rows[2]).toHaveTextContent('Unsupported by logged data—4.010%');
    expect(rows[3]).toHaveTextContent('Insufficient data (ESS 5.3, needs 30)—');
    expect(screen.getByText(/from 40 labelled sessions’ first active probes/)).toHaveTextContent(
      '2 left out',
    );
    expect(screen.getByText(/1 whose rebuilt exploration set disagreed/)).toBeInTheDocument();
    expect(
      screen.getByText('Not in this table yet: greedy under candidate KB.'),
    ).toBeInTheDocument();
  });

  it('says when no learning run has built the table yet', async () => {
    setMockSession('viewer');
    renderApp('/learning');
    expect(
      await screen.findByText('No learning run has built this table yet. Each run builds it.'),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('table', { name: 'Off-policy evaluation of the first active probe' }),
    ).not.toBeInTheDocument();
  });

  it('shows the problem when the table cannot load', async () => {
    server.use(
      http.get('/api/v1/learning/ope', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such route.', request.url),
      ),
    );
    setMockSession('viewer');
    renderApp('/learning');
    expect(await screen.findByText('Could not load the off-policy evaluation')).toBeInTheDocument();
  });
});
