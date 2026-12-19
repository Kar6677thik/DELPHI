import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import { type LearningRunSummary, parseRunReport } from '../src/api/learning';
import { lossText, outcomeChanges } from '../src/components/LearningRuns';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

const RUNS = '/api/v1/learning/runs';
const JOB = '01930000-0000-7000-8000-00000000c0b1';

function run(overrides: Partial<LearningRunSummary> = {}): LearningRunSummary {
  return {
    id: '01930000-0000-7000-8000-0000000000a1',
    job_id: null,
    parent_kb_version_id: 1,
    base_kb_version_id: 1,
    candidate_kb_version_id: 7,
    candidate_status: 'CANDIDATE',
    subjects: 8,
    observations: 12,
    held_out: 2,
    rows_changed: 1,
    held_out_log_loss: { parent: 0.5, candidate: 0.4321 },
    created_at: '2026-11-22T10:00:00Z',
    ...overrides,
  };
}

const REPORT = {
  subjects: 8,
  observations: 12,
  held_out: 2,
  skipped: 1,
  rows_changed: 1,
  top_rows: [
    {
      source: 'CALL_STATUS',
      hypothesis: 'GENUINE',
      old_mean: [0.6, 0.3, 0.1],
      new_mean: [0.5, 0.45, 0.05],
      kl_bits: 0.0712,
      observations_added: 8,
    },
    { source: 'BROKEN' },
  ],
  selection_bias_note: 'Which subjects get labels depends on the decisions taken.',
};

const KB = {
  id: 1,
  status: 'ACTIVE',
  parent_id: null,
  change_summary: 'Seed.',
  created_by: null,
  created_at: '2026-11-08T00:00:00Z',
  activated_at: null,
  content_sha256: 'abc',
  content: {
    hypotheses: { GENUINE: { display_name: 'Genuine payment' } },
    sources: { CALL_STATUS: { outcomes: ['NOT_ON_CALL', 'ON_CALL_KNOWN', 'ON_CALL_UNKNOWN'] } },
  },
};

/** Serves the runs, one report and the KB; `decide` answers a promotion or a rejection. */
function serve(
  runs: LearningRunSummary[],
  decide: (action: string, body: unknown, url: string) => Response = () => HttpResponse.json(KB),
) {
  const sent: { action: string; body: unknown }[] = [];
  server.use(
    http.get(RUNS, () => HttpResponse.json({ items: runs, next_cursor: null })),
    http.get(`${RUNS}/:id`, ({ params }) =>
      HttpResponse.json({ ...run(), id: params.id, report: REPORT }),
    ),
    http.get('/api/v1/kb/versions/:id', () => HttpResponse.json(KB)),
    http.post('/api/v1/kb/versions/:id/:action', async ({ params, request }) => {
      const body: unknown = await request.json();
      const action = String(params.action);
      sent.push({ action: `${String(params.id)}/${action}`, body });
      return decide(action, body, request.url);
    }),
  );
  return sent;
}

describe('a run’s diff report', () => {
  it('keeps the rows it can read, and skips a malformed one', () => {
    const report = parseRunReport(REPORT);
    expect(report.rowsChanged).toBe(1);
    expect(report.topRows.map((r) => r.source)).toEqual(['CALL_STATUS']);
    expect(parseRunReport({}).topRows).toEqual([]);
  });

  it('lists a row’s outcomes, the largest change first', () => {
    const [row] = parseRunReport(REPORT).topRows;
    expect(row && outcomeChanges(row, ['A', 'B'])).toEqual([
      { outcome: 'B', text: '30.0% → 45.0%' },
      { outcome: 'A', text: '60.0% → 50.0%' },
      { outcome: 'Outcome 3', text: '10.0% → 5.0%' },
    ]);
  });

  it('says when no held-out subject was scored', () => {
    expect(lossText(run())).toBe('0.5000 → 0.4321');
    expect(lossText(run({ held_out_log_loss: { parent: null, candidate: null } }))).toBe(
      'Not scored',
    );
  });
});

describe('the learning runs (docs/18 §2, docs/12 §2, #520)', () => {
  it('lists the runs and opens one’s report, for a viewer who cannot act', async () => {
    setMockSession('viewer');
    const nothing = run({
      id: '01930000-0000-7000-8000-0000000000a2',
      candidate_kb_version_id: null,
      candidate_status: null,
      rows_changed: 0,
    });
    serve([run(), nothing]);
    const { user } = renderApp('/learning');
    const table = within(await screen.findByRole('table', { name: 'Learning runs, newest first' }));
    const [, first, second] = table.getAllByRole('row');
    expect(first).toHaveTextContent('0.5000 → 0.4321');
    expect(first).toHaveTextContent('KB version 7 (candidate)');
    expect(second).toHaveTextContent('None: nothing new to learn');
    expect(screen.queryByRole('button', { name: /Run learning|Promote|Reject/ })).toBeNull();

    await user.click(within(first as HTMLElement).getByRole('button', { name: /^Report of/ }));
    const rows = within(await screen.findByRole('table', { name: /The rows that changed/ }));
    expect(
      await rows.findByRole('row', { name: /Call status Genuine payment On call known: 30.0%/ }),
    ).toBeVisible();
    expect(screen.getByText(/12 observations from 8 labelled subjects/)).toBeVisible();
    expect(screen.getByText(/Which subjects get labels/)).toBeVisible();
  });

  it('says when there is no run, and when the list cannot be read', async () => {
    setMockSession('viewer');
    renderApp('/learning');
    expect(await screen.findByText('No learning run yet.')).toBeVisible();
  });

  it('shows why the runs could not load', async () => {
    setMockSession('viewer');
    server.use(
      http.get(RUNS, ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such route.', request.url),
      ),
    );
    renderApp('/learning');
    expect(await screen.findByText('Could not load the learning runs')).toBeVisible();
  });

  it('starts a run, follows its job and reads the runs again', async () => {
    setMockSession('fde');
    const runs: LearningRunSummary[] = [];
    const job = (status: string) => ({
      id: JOB,
      type: 'RUN_LEARNING',
      status,
      progress: 0,
      result: null,
      error: null,
      attempts: 1,
      created_at: '2026-11-22T10:00:00Z',
      finished_at: null,
    });
    const keys: (string | null)[] = [];
    serve(runs);
    server.use(
      http.post(RUNS, ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        if (keys.length === 1) return HttpResponse.error(); // an answer lost on the way
        return HttpResponse.json(job('QUEUED'), { status: 202 });
      }),
      http.get('/api/v1/jobs/:id', () => {
        // Someone else's run, newer than this one.
        runs.push(
          run({
            id: '01930000-0000-7000-8000-0000000000a3',
            job_id: null,
            candidate_kb_version_id: 8,
            created_at: '2026-11-22T12:00:00Z',
          }),
          run({ job_id: JOB, created_at: '2026-11-22T10:00:00Z' }),
        );
        return HttpResponse.json(job('SUCCEEDED'));
      }),
    );
    const { user } = renderApp('/learning');
    const start = await screen.findByRole('button', { name: 'Run learning' });
    await user.click(start);
    expect(await screen.findByText('Could not start the run')).toBeVisible();
    await user.click(start);
    expect(
      await screen.findByText(/The run ended\. It is the one of 22 Nov 2026/),
    ).toHaveTextContent(
      '3:30 pm', // IST, and not the newest run's
    );
    expect(await screen.findByRole('link', { name: 'KB version 7' })).toBeVisible();
    expect(keys).toHaveLength(2);
    expect(keys[1]).toBe(keys[0]); // the same run, asked for again
  });

  it('says so when the run that ended is not in the list', async () => {
    setMockSession('fde');
    serve([run({ job_id: null })]); // a demo reset keeps the job and deletes its run
    const ended = {
      id: JOB,
      type: 'RUN_LEARNING',
      status: 'SUCCEEDED',
      progress: 1,
      result: null,
      error: null,
      attempts: 1,
      created_at: '2026-11-22T10:00:00Z',
      finished_at: '2026-11-22T10:01:00Z',
    };
    server.use(
      http.post(RUNS, () => HttpResponse.json(ended, { status: 202 })),
      http.get('/api/v1/jobs/:id', () => HttpResponse.json(ended)),
    );
    const { user } = renderApp('/learning');
    await user.click(await screen.findByRole('button', { name: 'Run learning' }));
    expect(await screen.findByText(/it is not among the runs below/)).toBeVisible();
  });

  it('promotes a candidate, with a reason when the guard asks for one', async () => {
    setMockSession('fde');
    const runs = [run()];
    const sent = serve(runs, (_action, body, url) => {
      if ((body as { override_reason: string | null }).override_reason === null) {
        return problem(409, 'Conflict', 'LEARNING_GUARD', 'It is 0.03 nats worse.', url);
      }
      runs[0] = run({ candidate_status: 'ACTIVE' });
      return HttpResponse.json(KB);
    });
    const { user } = renderApp('/learning');
    await user.click(await screen.findByRole('button', { name: 'Promote version 7' }));
    expect(screen.getByRole('group', { name: 'Confirm' })).toHaveTextContent(
      'version 7 decides every later session',
    );
    expect(sent).toEqual([]);
    await user.click(screen.getByRole('button', { name: 'Yes, promote it' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('It is 0.03 nats worse.');
    const confirm = screen.getByRole('button', { name: 'Yes, promote it' });
    expect(confirm).toBeDisabled(); // now it needs a reason
    await user.type(screen.getByLabelText('Why promote it anyway?'), 'Two labels are disputed.');
    await user.click(confirm);
    expect(await screen.findByText(/\(active\)/)).toBeVisible();
    expect(sent).toEqual([
      { action: '7/promote', body: { override_reason: null } },
      { action: '7/promote', body: { override_reason: 'Two labels are disputed.' } },
    ]);
    expect(screen.queryByRole('button', { name: 'Promote version 7' })).toBeNull();
  });

  it('rejects a candidate, and keeps a refusal on screen after the re-read', async () => {
    setMockSession('fde');
    const runs = [run()];
    const sent = serve(runs, (_action, _body, url) => {
      runs[0] = run({ candidate_status: 'REJECTED' }); // someone else rejected it first
      return problem(409, 'Conflict', 'INVALID_STATE_TRANSITION', 'It is REJECTED.', url);
    });
    const { user } = renderApp('/learning');
    await user.click(await screen.findByRole('button', { name: 'Reject version 7' }));
    expect(screen.getByRole('group', { name: 'Confirm' })).toHaveTextContent(
      'A newer candidate that was built on it keeps what it learnt.', // docs/12 §2: runs accumulate
    );
    await user.click(screen.getByRole('button', { name: 'Yes, reject it' }));
    expect(await screen.findByText(/\(rejected\)/)).toBeVisible();
    expect(await screen.findByRole('alert')).toHaveTextContent('It is REJECTED.');
    expect(sent).toEqual([{ action: '7/reject', body: {} }]);
    expect(screen.queryByRole('button', { name: 'Reject version 7' })).toBeNull();
  });
});
