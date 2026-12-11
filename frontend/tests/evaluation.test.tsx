import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';

import { EVALUATION_QUERY_KEY, type EvaluationView } from '../src/api/evaluation';
import type { JobView } from '../src/api/types';
import { cell, figure } from '../src/routes/EvaluationPage';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

const RUN = '01930000-0000-7000-8000-0000000e0001';
const NEW_RUN = '01930000-0000-7000-8000-0000000e0002';
const OLD_RUN = '01930000-0000-7000-8000-0000000e0000';
const LATEST_RUN = '01930000-0000-7000-8000-0000000e0003';
const JOB = '01930000-0000-7000-8000-0000000j0001';

function estimate(value: number | 'inf' | null, low = value, high = value) {
  return { value, low, high };
}

function run(id = RUN, policies = ['B1', 'B2', 'DELPHI', 'DELPHI-myopic']): EvaluationView {
  const metrics = (recall: number) => ({
    fraud_prevented_paise: estimate(16_350_000, 0, 49_050_000),
    fraud_recall_count: estimate(recall, 0, 1),
    hold_resolution_minutes_median: estimate(940.8, 16.5, 'inf'),
    hold_resolution_minutes_p90: estimate('inf'),
    dd_pack_completeness: estimate(null),
  });
  const all: EvaluationView['metrics'] = {
    B1: metrics(0.3),
    B2: metrics(0.1),
    DELPHI: { ...metrics(0.5), 'info_yield_bits[PURPOSE_QUESTION]': estimate(0.101, 0.03, 0.17) },
    'DELPHI-myopic': metrics(0.5),
  };
  return {
    id,
    job_id: JOB,
    profile: 'test',
    dataset_seed: 1,
    policies,
    seed: 7,
    created_at: '2026-11-29T06:00:00Z',
    metrics: Object.fromEntries(Object.entries(all).filter(([p]) => policies.includes(p))),
  };
}

/** A row of `GET /evaluations`: the run without its metrics. */
function summary(r: EvaluationView) {
  return {
    id: r.id,
    job_id: r.job_id,
    profile: r.profile,
    dataset_seed: r.dataset_seed,
    policies: r.policies,
    seed: r.seed,
    created_at: r.created_at,
  };
}

function job(status: JobView['status'], result: Record<string, unknown> | null = null): JobView {
  return {
    id: JOB,
    type: 'RUN_EVALUATION',
    status,
    params: { profile: 'test' },
    result,
    error: null,
    progress: status === 'SUCCEEDED' ? 1 : 0,
    attempts: 1,
    max_attempts: 1,
    created_at: '2026-11-29T06:00:00Z',
    started_at: null,
    finished_at: null,
  } as JobView;
}

describe('the evaluation page (docs/22 §6, docs/18 §2)', () => {
  it('shows the latest run: three policies with CIs, the ablations and the probe yields', async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/evaluations', () => HttpResponse.json({ items: [summary(run())] })),
      http.get(`/api/v1/evaluations/${RUN}`, () => HttpResponse.json(run())),
    );
    renderApp('/evaluation');
    const table = within(await screen.findByRole('table', { name: 'Results: B1, B2 and DELPHI' }));
    expect(table.getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Metric',
      'B1',
      'B2',
      'DELPHI',
    ]);
    expect(table.getByRole('row', { name: /^Fraud recall \(count\)/ })).toHaveTextContent(
      '30.0% [0.0%, 100.0%]10.0% [0.0%, 100.0%]50.0% [0.0%, 100.0%]',
    );
    expect(table.getByRole('row', { name: /^Median hold resolution time/ })).toHaveTextContent(
      '940.8 min [16.5 min, ∞]',
    );
    expect(table.getByRole('row', { name: /^Due-diligence completeness/ })).toHaveTextContent(
      'n/a',
    );
    const ablations = within(screen.getByRole('table', { name: /ablations/ }));
    expect(ablations.getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Metric',
      'DELPHI-myopic',
    ]);
    expect(screen.getByRole('row', { name: /PURPOSE_QUESTION/ })).toHaveTextContent(
      '0.101 [0.03, 0.17]',
    );
    expect(screen.getByRole('link', { name: 'Download the report (markdown)' })).toHaveAttribute(
      'href',
      `/api/v1/evaluations/${RUN}/report`,
    );
    // Running one is the admin's (docs/18 §2).
    expect(screen.queryByRole('button', { name: /Run an evaluation/ })).not.toBeInTheDocument();
  });

  it('says so when nothing has run yet', async () => {
    setMockSession('viewer');
    server.use(http.get('/api/v1/evaluations', () => HttpResponse.json({ items: [] })));
    renderApp('/evaluation');
    expect(await screen.findByText(/No evaluation has run yet/)).toBeVisible();
  });

  it('lets an admin run one and shows its results when the job finishes', async () => {
    setMockSession('admin');
    let posted: unknown = null;
    let finished = false;
    server.use(
      http.get('/api/v1/evaluations', () =>
        HttpResponse.json({ items: finished ? [summary(run(NEW_RUN))] : [] }),
      ),
      http.post('/api/v1/evaluations', async ({ request }) => {
        posted = await request.json();
        return HttpResponse.json(job('QUEUED'), { status: 202 });
      }),
      http.get(`/api/v1/jobs/${JOB}`, () => {
        finished = true;
        return HttpResponse.json(job('SUCCEEDED', { evaluation_id: NEW_RUN }));
      }),
      http.get(`/api/v1/evaluations/${NEW_RUN}`, () =>
        HttpResponse.json(run(NEW_RUN, ['B1', 'B2', 'DELPHI'])),
      ),
    );
    const { user } = renderApp('/evaluation');
    await user.click(
      await screen.findByRole('button', { name: 'Run an evaluation (test profile)' }),
    );
    expect(posted).toEqual({ profile: 'test' });
    const table = await screen.findByRole('table', { name: 'Results: B1, B2 and DELPHI' });
    expect(within(table).getAllByRole('columnheader')).toHaveLength(4);
    expect(screen.queryByRole('table', { name: /ablations/ })).not.toBeInTheDocument();
  });

  it('keeps an older run the admin picks after a run finished (#331)', async () => {
    setMockSession('admin');
    let finished = false;
    server.use(
      http.get('/api/v1/evaluations', () =>
        HttpResponse.json({
          items: finished ? [summary(run(NEW_RUN)), summary(run())] : [summary(run())],
          next_cursor: null,
        }),
      ),
      http.post('/api/v1/evaluations', () => HttpResponse.json(job('QUEUED'), { status: 202 })),
      http.get(`/api/v1/jobs/${JOB}`, () => {
        finished = true;
        return HttpResponse.json(job('SUCCEEDED', { evaluation_id: NEW_RUN }));
      }),
      http.get(`/api/v1/evaluations/${NEW_RUN}`, () =>
        HttpResponse.json(run(NEW_RUN, ['B1', 'B2', 'DELPHI'])),
      ),
      http.get(`/api/v1/evaluations/${RUN}`, () => HttpResponse.json(run())),
    );
    const { user } = renderApp('/evaluation');
    await user.click(
      await screen.findByRole('button', { name: 'Run an evaluation (test profile)' }),
    );
    const picker = await screen.findByRole('combobox', { name: 'Run' });
    await vi.waitFor(() => {
      expect(picker).toHaveValue(NEW_RUN);
    });
    await user.selectOptions(picker, RUN);
    // The older run has the ablations; it stays chosen through the re-renders that follow.
    expect(await screen.findByRole('table', { name: /ablations/ })).toBeVisible();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(picker).toHaveValue(RUN);
  });

  it('loads older runs page by page and keeps the chosen run (#342)', async () => {
    setMockSession('viewer'); // any signed-in user can choose a run
    const asked: string[] = [];
    let openedOld = false;
    server.use(
      http.get('/api/v1/evaluations', ({ request }) => {
        const params = new URL(request.url).searchParams;
        asked.push(params.toString());
        return HttpResponse.json(
          params.get('cursor') === 'older'
            ? { items: [summary(run(OLD_RUN, ['B1', 'B2', 'DELPHI']))], next_cursor: null }
            : { items: [summary(run(NEW_RUN)), summary(run())], next_cursor: 'older' },
        );
      }),
      http.get(`/api/v1/evaluations/${NEW_RUN}`, () => HttpResponse.json(run(NEW_RUN))),
      http.get(`/api/v1/evaluations/${RUN}`, () => HttpResponse.json(run())),
      http.get(`/api/v1/evaluations/${OLD_RUN}`, () => {
        openedOld = true;
        return HttpResponse.json(run(OLD_RUN, ['B1', 'B2', 'DELPHI']));
      }),
    );
    const { user } = renderApp('/evaluation');
    const picker = await screen.findByRole('combobox', { name: 'Run' });
    expect(picker).toHaveValue(NEW_RUN);
    expect(within(picker).getAllByRole('option')).toHaveLength(2);
    await user.selectOptions(picker, RUN);
    await user.click(screen.getByRole('button', { name: 'Load older runs' }));
    // The older page is appended, and the run chosen before it loaded stays chosen.
    await vi.waitFor(() => {
      expect(within(picker).getAllByRole('option')).toHaveLength(3);
    });
    expect(picker).toHaveValue(RUN);
    expect(asked[0]).toBe('limit=20');
    expect(asked).toContain('limit=20&cursor=older');
    expect(screen.queryByRole('button', { name: 'Load older runs' })).toBeNull(); // the last page
    await user.selectOptions(picker, OLD_RUN);
    await vi.waitFor(() => {
      expect(openedOld).toBe(true);
    });
    expect(picker).toHaveValue(OLD_RUN);
  });

  it('keeps the loaded runs and the choice when older runs fail, and retries (#453)', async () => {
    setMockSession('viewer');
    let failures = 1;
    server.use(
      http.get('/api/v1/evaluations', ({ request }) => {
        if (new URL(request.url).searchParams.get('cursor') !== 'older') {
          return HttpResponse.json({
            items: [summary(run(NEW_RUN)), summary(run())],
            next_cursor: 'older',
          });
        }
        if (failures-- > 0) {
          // A 4xx: the query client doesn't retry it, so the failure shows at once.
          return problem(
            422,
            'Unprocessable Content',
            'VALIDATION_FAILED',
            'Bad cursor.',
            request.url,
          );
        }
        return HttpResponse.json({
          items: [summary(run(OLD_RUN, ['B1', 'B2', 'DELPHI']))],
          next_cursor: null,
        });
      }),
      http.get(`/api/v1/evaluations/${NEW_RUN}`, () => HttpResponse.json(run(NEW_RUN))),
      http.get(`/api/v1/evaluations/${RUN}`, () => HttpResponse.json(run())),
    );
    const { user } = renderApp('/evaluation');
    const picker = await screen.findByRole('combobox', { name: 'Run' });
    await user.selectOptions(picker, RUN);
    await user.click(screen.getByRole('button', { name: 'Load older runs' }));
    expect(await screen.findByText('Could not load older runs')).toBeVisible();
    // The loaded runs, the choice and the button stay, so the page can be asked for again.
    expect(screen.getByRole('combobox', { name: 'Run' })).toHaveValue(RUN);
    expect(screen.queryByText('Could not load the evaluations')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Load older runs' }));
    await vi.waitFor(() => {
      expect(within(picker).getAllByRole('option')).toHaveLength(3);
    });
    expect(picker).toHaveValue(RUN);
    expect(screen.queryByText('Could not load older runs')).toBeNull();
  });

  it('does not load older runs over a refetch of the list (#453 review)', async () => {
    setMockSession('viewer');
    let refetched = false;
    let refetching = false;
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get('/api/v1/evaluations', async ({ request }) => {
        if (new URL(request.url).searchParams.get('cursor') === 'older') {
          return HttpResponse.json({
            items: [summary(run(OLD_RUN, ['B1', 'B2', 'DELPHI']))],
            next_cursor: null,
          });
        }
        if (!refetched) {
          return HttpResponse.json({
            items: [summary(run(NEW_RUN)), summary(run())],
            next_cursor: 'older',
          });
        }
        refetching = true;
        await held; // the refetch is still going when Load older runs is clicked
        return HttpResponse.json({
          items: [summary(run(LATEST_RUN)), summary(run(NEW_RUN)), summary(run())],
          next_cursor: 'older',
        });
      }),
      http.get('/api/v1/evaluations/:id', ({ params }) =>
        HttpResponse.json(run(String(params.id))),
      ),
    );
    const { user, queryClient } = renderApp('/evaluation');
    const picker = await screen.findByRole('combobox', { name: 'Run' });
    expect(within(picker).getAllByRole('option')).toHaveLength(2);
    // A run finishes elsewhere: the list is refetched, and a newer run is on its first page.
    refetched = true;
    void queryClient.invalidateQueries({ queryKey: EVALUATION_QUERY_KEY });
    await vi.waitFor(() => {
      expect(refetching).toBe(true);
    });
    // Clicked mid-refetch, the button must not cancel it and append to the stale first page.
    await user.click(screen.getByRole('button', { name: 'Load older runs' }));
    release();
    await vi.waitFor(() => {
      const ids = within(picker)
        .getAllByRole('option')
        .map((option) => option.getAttribute('value'));
      expect(ids).toContain(LATEST_RUN);
    });
    expect(picker).toHaveValue(LATEST_RUN);
    await user.click(screen.getByRole('button', { name: 'Load older runs' }));
    await vi.waitFor(() => {
      expect(within(picker).getAllByRole('option')).toHaveLength(4);
    });
    expect(picker).toHaveValue(LATEST_RUN);
  });

  it('says when the run’s job cannot be read, and reads it again on request (#331)', async () => {
    setMockSession('admin');
    let readable = false;
    server.use(
      http.get('/api/v1/evaluations', () =>
        HttpResponse.json({ items: readable ? [summary(run(NEW_RUN))] : [], next_cursor: null }),
      ),
      http.post('/api/v1/evaluations', () => HttpResponse.json(job('QUEUED'), { status: 202 })),
      http.get(`/api/v1/jobs/${JOB}`, ({ request }) =>
        readable
          ? HttpResponse.json(job('SUCCEEDED', { evaluation_id: NEW_RUN }))
          : problem(404, 'Not Found', 'NOT_FOUND', 'No job with this id.', request.url),
      ),
      http.get(`/api/v1/evaluations/${NEW_RUN}`, () =>
        HttpResponse.json(run(NEW_RUN, ['B1', 'B2', 'DELPHI'])),
      ),
    );
    const { user } = renderApp('/evaluation');
    await user.click(
      await screen.findByRole('button', { name: 'Run an evaluation (test profile)' }),
    );
    expect(await screen.findByText("Could not read the job's progress")).toBeVisible();
    // Its outcome is unknown, so no second run can be queued meanwhile.
    expect(screen.getByRole('button', { name: 'Running the evaluation…' })).toBeDisabled();
    readable = true;
    await user.click(screen.getByRole('button', { name: 'Check again' }));
    expect(await screen.findByRole('table', { name: 'Results: B1, B2 and DELPHI' })).toBeVisible();
    expect(screen.queryByText("Could not read the job's progress")).not.toBeInTheDocument();
  });

  it('shows why a run could not start', async () => {
    setMockSession('admin');
    server.use(
      http.get('/api/v1/evaluations', () => HttpResponse.json({ items: [] })),
      http.post('/api/v1/evaluations', ({ request }) =>
        problem(
          409,
          'Conflict',
          'JOB_ALREADY_RUNNING',
          'An evaluation is already running.',
          request.url,
        ),
      ),
    );
    const { user } = renderApp('/evaluation');
    await user.click(await screen.findByRole('button', { name: /Run an evaluation/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('An evaluation is already running.');
  });
});

describe('the evaluation figures', () => {
  it('formats each kind as the report does', () => {
    expect(figure(16_350_000, 'rupees')).toBe('₹1,63,500');
    expect(figure(0.5, 'share')).toBe('50.0%');
    expect(figure(940.84, 'minutes')).toBe('940.8 min');
    expect(figure(0.0066954, 'number')).toBe('0.0067');
    expect(figure('inf', 'minutes')).toBe('∞');
    expect(figure(null, 'share')).toBe('n/a');
  });

  it('shows the CI only when both bounds exist', () => {
    expect(cell(estimate(0.5, 0.1, 0.9), 'share')).toBe('50.0% [10.0%, 90.0%]');
    expect(cell({ value: 0.5, low: null, high: null }, 'share')).toBe('50.0%');
    expect(cell(undefined, 'share')).toBe('n/a');
  });
});
