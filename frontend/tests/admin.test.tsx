import { cleanup, screen, waitFor, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it } from 'vitest';

import { type FiledComplaint, STORY_STATE_KEY } from '../src/api/demo';
import type { Persona } from '../src/api/phone';
import type { JobView, StatusView, UserView } from '../src/api/types';
import { invalidateFor } from '../src/lib/liveQueries';
import { MOCK_STATUS, problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

/** The Admin screen (docs/18 §2 `/admin`, #231). */

const READY: StatusView = {
  ...MOCK_STATUS,
  models: {
    PRIOR: { version: 3, gate_passed: true },
    ANOMALY: { version: 2, gate_passed: true },
    MULE: { version: 2, gate_passed: false },
  },
  models_below_gate: ['MULE'],
};

function job(overrides: Partial<JobView> = {}): JobView {
  return {
    id: '01930000-0000-7000-8000-0000000000a1',
    type: 'TRAIN_SENSING',
    status: 'SUCCEEDED',
    progress: 1,
    result: null,
    error: null,
    attempts: 1,
    created_at: '2026-11-22T10:00:00Z',
    finished_at: '2026-11-22T10:01:30Z',
    ...overrides,
  };
}

const FAILED = job({
  id: '01930000-0000-7000-8000-0000000000a2',
  type: 'GENERATE_DATASET',
  status: 'FAILED',
  progress: 0.4,
  attempts: 3,
  error: 'The worker stopped mid-batch.',
  finished_at: null,
});

function user(overrides: Partial<UserView> = {}): UserView {
  return {
    id: '00000000-0000-4000-8000-000000000002',
    username: 'priya.investigator',
    display_name: 'Priya Investigator',
    role: 'INVESTIGATOR',
    disabled: false,
    created_at: '2026-11-08T09:00:00Z',
    version: 3,
    ...overrides,
  };
}

const ADA = user({
  id: '00000000-0000-4000-8000-000000000004',
  username: 'admin',
  display_name: 'Ada Admin',
  role: 'ADMIN',
  version: 1,
});

const RAVI_ID = '01930000-0000-7000-8000-00000000e001';
const COMPLAINT_ID = '01930000-0000-7000-8000-00000000cc01';
const OPERATION_ID = '01930000-0000-7000-8000-00000000c009';

/** Ravi's complaint as `GET /chase/complaints` lists it (#403). */
function complaint(overrides: Partial<FiledComplaint> = {}): FiledComplaint {
  return {
    id: COMPLAINT_ID,
    victim_customer_id: RAVI_ID,
    channel: 'NCRP_1930',
    category: 'INVESTMENT_FRAUD',
    reported_at: '2026-11-22T10:00:00Z',
    payment_ids: ['01930000-0000-7000-8000-0000000000aa'],
    operation_id: null,
    ...overrides,
  };
}

const RAVI: Persona = {
  customer_id: RAVI_ID,
  persona_key: 'RAVI',
  name: 'Ravi',
  language: 'en',
  vulnerable: false,
  accounts: [],
  payees: [],
  devices: [],
};

async function raviRow(): Promise<HTMLElement> {
  const card = await screen.findByRole('region', { name: 'Demo stories' });
  const row = within(card).getByText('S-3 Ravi').closest('li');
  if (!row) throw new Error('no S-3 row');
  return row;
}

beforeEach(() => {
  server.use(http.get('/api/v1/admin/users', () => HttpResponse.json([ADA, user()])));
  server.use(
    http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
    http.get('/api/v1/phone/personas', () => HttpResponse.json([RAVI])),
    // No complaint filed: S-3 is not staged.
    http.get('/api/v1/chase/complaints', () => HttpResponse.json([])),
  );
});

describe('/admin', () => {
  it('is for admins only', async () => {
    setMockSession('investigator');
    renderApp('/admin');
    expect(await screen.findByRole('heading', { name: 'No access' })).toBeVisible();
  });

  it('shows readiness, a model below its gate, and the jobs', async () => {
    setMockSession('admin');
    server.use(
      http.get('/api/v1/status', () => HttpResponse.json(READY)),
      http.get('/api/v1/jobs', () =>
        HttpResponse.json({ items: [FAILED, job()], next_cursor: null }),
      ),
    );
    renderApp('/admin');
    expect(await screen.findByText(/a model below its quality gate/)).toBeVisible();
    const strip = screen.getByLabelText('Readiness');
    expect(within(strip).getByText('below its gate')).toBeVisible();
    expect(within(strip).getAllByText('gate passed')).toHaveLength(2);

    const table = await screen.findByRole('table', { name: 'Jobs, newest first' });
    expect(within(table).getByText('The worker stopped mid-batch.')).toBeVisible();
    expect(within(table).getByText('1 m 30 s')).toBeVisible();
    expect(within(table).getAllByRole('button')).toHaveLength(1);
  });

  it('names the kinds a training job left on their previous model (#477)', async () => {
    setMockSession('admin');
    const partial = job({
      result: {
        artifacts: [{ kind: 'ANOMALY' }],
        skipped: ['MULE'],
        not_trained: [{ kind: 'PRIOR', reason: 'It breaks the open-mass sum.' }],
      },
    });
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [partial], next_cursor: null })),
    );
    renderApp('/admin');
    const table = await screen.findByRole('table', { name: 'Jobs, newest first' });
    expect(
      within(table).getByText(
        'Prior not trained: It breaks the open-mass sum. Its previous model stays.',
      ),
    ).toBeVisible();
    expect(
      within(table).getByText(/^Mule not trained: no trainer for this kind yet\./),
    ).toBeVisible();
  });

  it('filters the jobs and retries a failed one', async () => {
    setMockSession('admin');
    const asked: string[] = [];
    let retried = false;
    server.use(
      http.get('/api/v1/jobs', ({ request }) => {
        asked.push(new URL(request.url).search);
        return HttpResponse.json({
          items: [retried ? { ...FAILED, status: 'QUEUED', error: null } : FAILED],
          next_cursor: null,
        });
      }),
      http.post('/api/v1/jobs/:id/retry', () => {
        retried = true;
        return HttpResponse.json({ ...FAILED, status: 'QUEUED', error: null });
      }),
    );
    const { user } = renderApp('/admin');
    await user.selectOptions(await screen.findByLabelText('Status'), 'FAILED');
    expect(asked.at(-1)).toContain('status=FAILED');

    await user.click(await screen.findByRole('button', { name: 'Retry Generate dataset' }));
    const table = screen.getByRole('table', { name: 'Jobs, newest first' });
    expect(await within(table).findByText('Queued')).toBeVisible();
    expect(within(table).queryByRole('button')).not.toBeInTheDocument();
  });

  it('checks the audit chain on demand', async () => {
    setMockSession('admin');
    let checks = 0;
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.get('/api/v1/admin/audit/verify', () => {
        checks += 1;
        return HttpResponse.json(
          checks === 1
            ? { ok: true, checked: 1204, first_bad_id: null }
            : { ok: false, checked: 311, first_bad_id: 312 },
        );
      }),
    );
    const { user } = renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Audit chain' });
    expect(within(card).getByText('Not checked')).toBeVisible();
    expect(checks).toBe(0);

    await user.click(within(card).getByRole('button', { name: 'Check the chain' }));
    expect(await within(card).findByText('Intact')).toBeVisible();
    expect(within(card).getByText('1,204')).toBeVisible();

    await user.click(within(card).getByRole('button', { name: 'Check again' }));
    expect(await within(card).findByText('Broken')).toBeVisible();
    expect(within(card).getByText('#312')).toBeVisible();
  });

  it('queues a dataset with an idempotency key, and shows a refusal', async () => {
    setMockSession('admin');
    const keys: (string | null)[] = [];
    const bodies: unknown[] = [];
    server.use(
      http.get('/api/v1/status', () =>
        HttpResponse.json({ ...MOCK_STATUS, dataset_ready: false, models_ready: false }),
      ),
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.post('/api/v1/admin/datasets', async ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        bodies.push(await request.json());
        return keys.length === 1
          ? HttpResponse.json(job({ type: 'GENERATE_DATASET', status: 'QUEUED' }), { status: 202 })
          : problem(
              409,
              'Conflict',
              'JOB_ALREADY_RUNNING',
              'A dataset is already being generated.',
              request.url,
            );
      }),
    );
    const { user } = renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Set up the demo' });
    expect(await screen.findByText(/no dataset yet/)).toBeVisible();
    expect(within(card).getByRole('button', { name: 'Retrain the models' })).toBeDisabled();

    await user.selectOptions(within(card).getByLabelText('Profile'), 'eval');
    await user.click(within(card).getByRole('button', { name: 'Generate the dataset' }));
    expect(await within(card).findByText(/Queued: Generate dataset/)).toBeVisible();
    expect(bodies[0]).toEqual({ profile: 'eval' });
    expect(keys[0]).toMatch(/^[0-9a-f-]{36}$/);

    await user.click(within(card).getByRole('button', { name: 'Generate the dataset' }));
    expect(await within(card).findByText('A dataset is already being generated.')).toBeVisible();
    expect(keys[1]).not.toBe(keys[0]);
  });
});

describe('/admin demo stories', () => {
  it('plays a story on autoplay, and sends the other mode to the phone', async () => {
    setMockSession('admin');
    const sent: { body?: unknown; key?: string | null } = {};
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.post('/api/v1/admin/demo/scenarios/S2/run', async ({ request }) => {
        sent.body = await request.json();
        sent.key = request.headers.get('Idempotency-Key');
        return HttpResponse.json(job({ type: 'DEMO_STORY', status: 'QUEUED' }), { status: 202 });
      }),
    );
    const { user } = renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Demo stories' });
    const arjun = within(card).getByText('S-2 Arjun').closest('li');
    if (!arjun) throw new Error('no S-2 row');
    await waitFor(() => {
      expect(within(arjun).getByRole('button', { name: 'Autoplay' })).toBeEnabled();
    });
    await user.click(within(arjun).getByRole('button', { name: 'Autoplay' }));
    expect(await within(card).findByText(/Queued: the story plays/)).toBeVisible();
    expect(sent.body).toEqual({ mode: 'autoplay' });
    expect(sent.key).toMatch(/^[0-9a-f-]{36}$/);
    expect(within(arjun).getByRole('link', { name: 'Play on the phone' })).toHaveAttribute(
      'href',
      '/phone?story=S2',
    );
  });

  it('stages S-3, then starts the chase from its complaint and opens it', async () => {
    setMockSession('admin');
    const STORY_JOB = '01930000-0000-7000-8000-000000000053';
    const OP = '01930000-0000-7000-8000-00000000c001';
    const sent: { story?: unknown; chase?: unknown; keys: (string | null)[] } = { keys: [] };
    let polls = 0;
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      // The complaint is filed once the job has finished.
      http.get('/api/v1/chase/complaints', ({ request }) => {
        expect(new URL(request.url).searchParams.get('victim_customer_id')).toBe(RAVI_ID);
        return HttpResponse.json(polls >= 2 ? [complaint()] : []);
      }),
      http.post('/api/v1/admin/demo/scenarios/S3/run', async ({ request }) => {
        sent.story = await request.json();
        return HttpResponse.json(job({ id: STORY_JOB, type: 'DEMO_STORY', status: 'QUEUED' }), {
          status: 202,
        });
      }),
      http.get(`/api/v1/jobs/${STORY_JOB}`, () => {
        polls += 1;
        return HttpResponse.json(
          job({
            id: STORY_JOB,
            type: 'DEMO_STORY',
            status: polls < 2 ? 'RUNNING' : 'SUCCEEDED',
          }),
        );
      }),
      http.post('/api/v1/chase/operations', async ({ request }) => {
        sent.chase = await request.json();
        sent.keys.push(request.headers.get('Idempotency-Key'));
        return HttpResponse.json({ id: OP }, { status: 201 });
      }),
      http.get(`/api/v1/chase/operations/${OP}`, ({ request }) =>
        problem(404, 'Not found', 'NOT_FOUND', 'Not in this test.', request.url),
      ),
    );
    const { user } = renderApp('/admin');
    const ravi = await raviRow();
    // Nothing chases on its own (docs/10 §8): no "Start chase" before the story is staged.
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
    expect(within(ravi).queryByRole('link', { name: 'Play on the phone' })).toBeNull();
    await waitFor(() => {
      expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeEnabled();
    });
    await user.click(within(ravi).getByRole('button', { name: 'Stage the story' }));
    expect(sent.story).toEqual({ mode: 'autoplay' });
    const start = await within(ravi).findByRole(
      'button',
      { name: 'Start chase' },
      { timeout: 5_000 },
    );
    expect(within(ravi).getByText(/Ravi’s complaint is filed/)).toBeVisible();
    // Once per seed: staged, it waits for a reset.
    expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
    await user.click(start);
    expect(await screen.findByRole('heading', { name: 'Chase', level: 1 })).toBeVisible();
    expect(sent.chase).toEqual({ complaint_id: COMPLAINT_ID });
    expect(sent.keys).toHaveLength(1);
    expect(sent.keys[0]).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('reads S-3 from the bank: staged after leaving Admin, chased once started', async () => {
    setMockSession('admin');
    let chased = false;
    server.use(
      http.get('/api/v1/chase/complaints', () =>
        HttpResponse.json([complaint(chased ? { operation_id: OPERATION_ID } : {})]),
      ),
    );
    renderApp('/admin');
    let ravi = await raviRow();
    expect(await within(ravi).findByRole('button', { name: 'Start chase' })).toBeEnabled();
    expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
    cleanup();
    // Started from another tab, or before a reload: open it, never start a second one.
    chased = true;
    renderApp('/admin');
    ravi = await raviRow();
    expect(await within(ravi).findByRole('link', { name: 'Open the chase' })).toHaveAttribute(
      'href',
      `/chase/${OPERATION_ID}`,
    );
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
    expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
  });

  it('shows the refusal of a second S-3 run before a reset (#401)', async () => {
    setMockSession('admin');
    const DETAIL =
      'Story S3 runs once per seed and has run already (job 01930000-0000-7000-8000-000000000053); reset the demo to run it again.';
    server.use(
      // Staged from another tab a moment ago: this page has not seen the complaint yet.
      http.post('/api/v1/admin/demo/scenarios/S3/run', ({ request }) =>
        problem(409, 'Conflict', 'INVALID_STATE_TRANSITION', DETAIL, request.url),
      ),
    );
    const { user } = renderApp('/admin');
    const ravi = await raviRow();
    await waitFor(() => {
      expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeEnabled();
    });
    await user.click(within(ravi).getByRole('button', { name: 'Stage the story' }));
    const alert = await within(ravi).findByRole('alert');
    expect(within(alert).getByText('Could not stage the story')).toBeVisible();
    expect(within(alert).getByText(DETAIL)).toBeVisible();
    // Nothing was staged: no chase to start.
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
  });

  it('offers S-3 again once a reset has deleted its complaint', async () => {
    setMockSession('admin');
    renderApp('/admin');
    const ravi = await raviRow();
    await waitFor(() => {
      expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeEnabled();
    });
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
  });

  it('says when it cannot tell whether S-3 is staged, and tries again', async () => {
    setMockSession('admin');
    let fail = true;
    server.use(
      http.get('/api/v1/chase/complaints', ({ request }) =>
        fail
          ? problem(500, 'Internal error', 'INTERNAL', 'The database is away.', request.url)
          : HttpResponse.json([complaint()]),
      ),
    );
    const { user } = renderApp('/admin');
    const ravi = await raviRow();
    expect(
      await within(ravi).findByText('Could not read whether S-3 is staged', {}, { timeout: 5_000 }),
    ).toBeVisible();
    expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
    fail = false;
    await user.click(within(ravi).getByRole('button', { name: 'Try again' }));
    expect(await within(ravi).findByRole('button', { name: 'Start chase' })).toBeEnabled();
  });

  it('finds Ravi once the dataset is seeded, with no reload', async () => {
    setMockSession('admin');
    let seeded = false;
    server.use(
      http.get('/api/v1/status', () =>
        HttpResponse.json(seeded ? READY : { ...READY, dataset_ready: false, models_ready: false }),
      ),
      http.get('/api/v1/phone/personas', () => HttpResponse.json(seeded ? [RAVI] : [])),
      http.get('/api/v1/chase/complaints', () => HttpResponse.json([complaint()])),
    );
    const { queryClient } = renderApp('/admin');
    const ravi = await raviRow();
    await waitFor(() => {
      expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
    });
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
    // The dataset job ends: its job.updated event refreshes the status, and the personas follow.
    seeded = true;
    invalidateFor(queryClient, 'job.updated');
    expect(await within(ravi).findByRole('button', { name: 'Start chase' })).toBeEnabled();
  });

  it('opens the chase once one is started elsewhere (chase.updated)', async () => {
    setMockSession('admin');
    let chased = false;
    server.use(
      http.get('/api/v1/chase/complaints', () =>
        HttpResponse.json([complaint(chased ? { operation_id: OPERATION_ID } : {})]),
      ),
    );
    const { queryClient } = renderApp('/admin');
    const ravi = await raviRow();
    expect(await within(ravi).findByRole('button', { name: 'Start chase' })).toBeEnabled();
    chased = true;
    invalidateFor(queryClient, 'chase.updated');
    expect(await within(ravi).findByRole('link', { name: 'Open the chase' })).toHaveAttribute(
      'href',
      `/chase/${OPERATION_ID}`,
    );
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
  });

  it('shows a failed refresh, and keeps the start and its key through it (#408)', async () => {
    setMockSession('admin');
    let fail = false;
    const keys: (string | null)[] = [];
    server.use(
      http.get('/api/v1/chase/complaints', ({ request }) =>
        fail
          ? problem(500, 'Internal error', 'INTERNAL', 'The database is away.', request.url)
          : HttpResponse.json([complaint()]),
      ),
      http.post('/api/v1/chase/operations', ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        return problem(503, 'Unavailable', 'UNAVAILABLE', 'Try again.', request.url);
      }),
    );
    const { queryClient, user } = renderApp('/admin');
    const ravi = await raviRow();
    await user.click(await within(ravi).findByRole('button', { name: 'Start chase' }));
    await waitFor(() => {
      expect(keys).toHaveLength(1);
    });
    fail = true;
    await queryClient.refetchQueries({ queryKey: STORY_STATE_KEY });
    expect(await within(ravi).findByText('Could not read whether S-3 is staged')).toBeVisible();
    expect(within(ravi).queryByRole('button', { name: 'Start chase' })).toBeNull();
    fail = false;
    await user.click(within(ravi).getByRole('button', { name: 'Try again' }));
    // The recovered read mounts Start chase again, with the first request's key.
    await user.click(await within(ravi).findByRole('button', { name: 'Start chase' }));
    await waitFor(() => {
      expect(keys).toHaveLength(2);
    });
    expect(keys[1]).toBe(keys[0]);
  });

  it('shows a failed refresh even with an empty list cached (#408)', async () => {
    setMockSession('admin');
    let fail = false;
    server.use(
      http.get('/api/v1/chase/complaints', ({ request }) =>
        fail
          ? problem(500, 'Internal error', 'INTERNAL', 'The database is away.', request.url)
          : HttpResponse.json([]),
      ),
    );
    const { queryClient } = renderApp('/admin');
    const ravi = await raviRow();
    await waitFor(() => {
      expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeEnabled();
    });
    // S-3 staged meanwhile, and the refresh that would show it fails.
    fail = true;
    await queryClient.refetchQueries({ queryKey: STORY_STATE_KEY });
    expect(await within(ravi).findByText('Could not read whether S-3 is staged')).toBeVisible();
    expect(within(ravi).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
  });

  it('opens the open chase when the server refuses a second one (#408)', async () => {
    setMockSession('admin');
    let chased = false;
    server.use(
      http.get('/api/v1/chase/complaints', () =>
        HttpResponse.json([complaint(chased ? { operation_id: OPERATION_ID } : {})]),
      ),
      http.post('/api/v1/chase/operations', ({ request }) => {
        chased = true; // started from another tab meanwhile
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          `Complaint ${COMPLAINT_ID} already has an open chase (operation ${OPERATION_ID}).`,
          request.url,
        );
      }),
    );
    const { user } = renderApp('/admin');
    const ravi = await raviRow();
    await user.click(await within(ravi).findByRole('button', { name: 'Start chase' }));
    expect(await within(ravi).findByRole('link', { name: 'Open the chase' })).toHaveAttribute(
      'href',
      `/chase/${OPERATION_ID}`,
    );
  });

  it('opens the chase the refusal names, not the newest one (#448)', async () => {
    setMockSession('admin');
    // From before #442: an older chase still OPEN, and a newer one CLOSED. The list returns the
    // newest chase; the refusal names the OPEN one.
    const OPEN_ID = '01930000-0000-7000-8000-00000000c001';
    let refused = false;
    server.use(
      http.get('/api/v1/chase/complaints', () =>
        HttpResponse.json([complaint(refused ? { operation_id: OPERATION_ID } : {})]),
      ),
      http.post('/api/v1/chase/operations', ({ request }) => {
        refused = true;
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          `Complaint ${COMPLAINT_ID} already has an open chase (operation ${OPEN_ID}): close it` +
            ' before starting another.',
          request.url,
        );
      }),
    );
    const { user } = renderApp('/admin');
    const ravi = await raviRow();
    await user.click(await within(ravi).findByRole('button', { name: 'Start chase' }));
    expect(await within(ravi).findByRole('link', { name: 'Open the chase' })).toHaveAttribute(
      'href',
      `/chase/${OPEN_ID}`,
    );
  });

  it('opens the newest chase when the refusal names none (#448)', async () => {
    setMockSession('admin');
    let refused = false;
    server.use(
      http.get('/api/v1/chase/complaints', () =>
        HttpResponse.json([complaint(refused ? { operation_id: OPERATION_ID } : {})]),
      ),
      http.post('/api/v1/chase/operations', ({ request }) => {
        refused = true;
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          `Another start for complaint ${COMPLAINT_ID} is still running: try again shortly.`,
          request.url,
          { 'Retry-After': '2' },
        );
      }),
    );
    const { user } = renderApp('/admin');
    const ravi = await raviRow();
    await user.click(await within(ravi).findByRole('button', { name: 'Start chase' }));
    expect(await within(ravi).findByRole('link', { name: 'Open the chase' })).toHaveAttribute(
      'href',
      `/chase/${OPERATION_ID}`,
    );
  });

  it('shows a new complaint no error from the last one’s start (#442 review)', async () => {
    setMockSession('admin');
    const NEXT_ID = '01930000-0000-7000-8000-00000000cc02';
    let restaged = false;
    server.use(
      http.get('/api/v1/chase/complaints', () =>
        HttpResponse.json([restaged ? complaint({ id: NEXT_ID }) : complaint()]),
      ),
      http.post('/api/v1/chase/operations', ({ request }) => {
        restaged = true; // a reset and a new S-3 meanwhile
        return problem(503, 'Unavailable', 'UNAVAILABLE', 'Try again.', request.url);
      }),
    );
    const { queryClient, user } = renderApp('/admin');
    const ravi = await raviRow();
    await user.click(await within(ravi).findByRole('button', { name: 'Start chase' }));
    await queryClient.refetchQueries({ queryKey: STORY_STATE_KEY });
    await waitFor(() => {
      expect(within(ravi).queryByText('Could not start the chase')).toBeNull();
    });
    expect(within(ravi).getByRole('button', { name: 'Start chase' })).toBeEnabled();
  });

  it('runs S-4’s next step and says what it did, or why it did not (#119)', async () => {
    setMockSession('admin');
    const FIRST = '01930000-0000-7000-8000-000000000054';
    const SECOND = '01930000-0000-7000-8000-000000000055';
    const sent: unknown[] = [];
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.post('/api/v1/admin/demo/scenarios/S4/run', async ({ request }) => {
        sent.push(await request.json());
        const id = sent.length === 1 ? FIRST : SECOND;
        return HttpResponse.json(job({ id, type: 'DEMO_STORY', status: 'QUEUED' }), {
          status: 202,
        });
      }),
      http.get(`/api/v1/jobs/${FIRST}`, () =>
        HttpResponse.json(
          job({
            id: FIRST,
            type: 'DEMO_STORY',
            status: 'SUCCEEDED',
            result: { story: 'S4', step: 'VICTIMS', session_ids: Array(15).fill(FIRST) },
          }),
        ),
      ),
      http.get(`/api/v1/jobs/${SECOND}`, () =>
        HttpResponse.json(
          job({
            id: SECOND,
            type: 'DEMO_STORY',
            status: 'FAILED',
            error: 'story S4: the victims have paid since the seed',
          }),
        ),
      ),
    );
    const { user } = renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Demo stories' });
    const reveal = within(card).getByText('S-4 The reveal').closest('li');
    if (!reveal) throw new Error('no S-4 row');
    const next = within(reveal).getByRole('button', { name: 'Run the next step' });
    await waitFor(() => {
      expect(next).toBeEnabled();
    });
    await user.click(next);
    expect(
      await within(reveal).findByText(/^Victims: 15 sessions started\. .*run Scout/),
    ).toBeVisible();
    expect(sent).toEqual([{ mode: 'autoplay' }]);
    await user.click(within(reveal).getByRole('button', { name: 'Run the next step' }));
    expect(await within(reveal).findByRole('alert')).toHaveTextContent(
      'The step did not run: story S4: the victims have paid since the seed.',
    );
  });

  it('waits for the dataset and the models', async () => {
    setMockSession('admin');
    server.use(
      http.get('/api/v1/status', () =>
        HttpResponse.json({ ...MOCK_STATUS, dataset_ready: false, models_ready: false }),
      ),
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
    );
    renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Demo stories' });
    expect(within(card).getByText(/run once the dataset and the sensing models/)).toBeVisible();
    for (const button of within(card).getAllByRole('button', { name: 'Autoplay' })) {
      expect(button).toBeDisabled();
    }
    expect(within(card).getByRole('button', { name: 'Stage the story' })).toBeDisabled();
  });
});

describe('/admin demo reset', () => {
  const RESET = '01930000-0000-7000-8000-0000000000f1';

  it('asks first, then resets with an idempotency key and says what it did', async () => {
    setMockSession('admin');
    const sent: { key?: string | null; calls: number } = { calls: 0 };
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.post('/api/v1/admin/demo/reset', ({ request }) => {
        sent.calls += 1;
        sent.key = request.headers.get('Idempotency-Key');
        return HttpResponse.json(job({ id: RESET, type: 'DEMO_RESET', status: 'QUEUED' }), {
          status: 202,
        });
      }),
      http.get(`/api/v1/jobs/${RESET}`, () =>
        HttpResponse.json(
          job({
            id: RESET,
            type: 'DEMO_RESET',
            result: {
              deleted: { 'bank.payments': 12, 'delphi.guardian_sessions': 3 },
              accounts_restored: 4,
              restart_needed: true,
            },
          }),
        ),
      ),
    );
    const { user } = renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Reset the demo' });
    await user.click(within(card).getByRole('button', { name: 'Reset the demo' }));
    await user.click(within(card).getByRole('button', { name: 'Keep it' }));
    expect(sent.calls).toBe(0);

    await user.click(within(card).getByRole('button', { name: 'Reset the demo' }));
    await user.click(within(card).getByRole('button', { name: 'Yes, reset' }));
    expect(await within(card).findByText(/15 rows removed, 4 accounts restored/)).toBeVisible();
    expect(within(card).getByText(/Restart the api and the worker/)).toBeVisible();
    expect(sent.calls).toBe(1);
    expect(sent.key).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('says when another reset was running', async () => {
    setMockSession('admin');
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.post('/api/v1/admin/demo/reset', () =>
        HttpResponse.json(job({ id: RESET, type: 'DEMO_RESET', status: 'QUEUED' }), {
          status: 202,
        }),
      ),
      http.get(`/api/v1/jobs/${RESET}`, () =>
        HttpResponse.json(
          job({
            id: RESET,
            type: 'DEMO_RESET',
            result: { skipped: 'another demo reset is running' },
          }),
        ),
      ),
    );
    const { user } = renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Reset the demo' });
    await waitFor(() => {
      expect(within(card).getByRole('button', { name: 'Reset the demo' })).toBeEnabled();
    });
    await user.click(within(card).getByRole('button', { name: 'Reset the demo' }));
    await user.click(within(card).getByRole('button', { name: 'Yes, reset' }));
    expect(await within(card).findByText(/Another reset was already running/)).toBeVisible();
  });

  it('is disabled without a dataset', async () => {
    setMockSession('admin');
    server.use(
      http.get('/api/v1/status', () =>
        HttpResponse.json({ ...MOCK_STATUS, dataset_ready: false, models_ready: false }),
      ),
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
    );
    renderApp('/admin');
    const card = await screen.findByRole('region', { name: 'Reset the demo' });
    expect(within(card).getByRole('button', { name: 'Reset the demo' })).toBeDisabled();
    expect(within(card).getByText('There is no dataset to reset yet.')).toBeVisible();
  });
});

describe('/admin users', () => {
  it('lists the users, marks you, and never offers to disable you', async () => {
    setMockSession('admin');
    server.use(http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })));
    renderApp('/admin');
    const table = await screen.findByRole('table', { name: 'Users' });
    const [, adaRow, priyaRow] = within(table).getAllByRole('row');
    if (!adaRow || !priyaRow) throw new Error('missing rows');
    expect(within(adaRow).getByText('you')).toBeVisible();
    expect(within(adaRow).queryByRole('button', { name: 'Disable' })).not.toBeInTheDocument();
    expect(within(priyaRow).getByRole('button', { name: 'Disable' })).toBeVisible();
    expect(screen.getByText(/2 accounts, 2 enabled/)).toBeVisible();
  });

  it('changes a role with the row’s version as If-Match, and shows a 412', async () => {
    setMockSession('admin');
    const sent: { ifMatch: string | null; body: unknown }[] = [];
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.patch('/api/v1/admin/users/:id', async ({ request }) => {
        sent.push({ ifMatch: request.headers.get('If-Match'), body: await request.json() });
        return sent.length === 1
          ? HttpResponse.json(user({ role: 'FDE_ENGINEER', version: 4 }))
          : problem(
              412,
              'Precondition Failed',
              'VERSION_CONFLICT',
              'This user was changed by someone else; reload and retry.',
              request.url,
            );
      }),
    );
    const { user: u } = renderApp('/admin');
    const role = await screen.findByLabelText('Role of Priya Investigator');
    await u.selectOptions(role, 'FDE_ENGINEER');
    expect(sent[0]).toEqual({ ifMatch: '"3"', body: { role: 'FDE_ENGINEER' } });

    await u.click(screen.getByRole('button', { name: 'Disable' }));
    expect(
      await screen.findByText('This user was changed by someone else; reload and retry.'),
    ).toBeVisible();
    expect(sent[1]?.body).toEqual({ disabled: true });
  });

  it('resets a password only once it is long enough', async () => {
    setMockSession('admin');
    let body: unknown = null;
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.patch('/api/v1/admin/users/:id', async ({ request }) => {
        body = await request.json();
        return HttpResponse.json(user({ version: 4 }));
      }),
    );
    const { user: u } = renderApp('/admin');
    const table = await screen.findByRole('table', { name: 'Users' });
    const reset = within(table).getAllByRole('button', { name: 'Reset password' })[1];
    if (!reset) throw new Error('missing button');
    await u.click(reset);
    const field = screen.getByLabelText('New password for Priya Investigator');
    await u.type(field, 'short');
    expect(screen.getByText('At least 12 characters.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Set the password' })).toBeDisabled();
    await u.type(field, '-but-now-long');
    await u.click(screen.getByRole('button', { name: 'Set the password' }));
    expect(body).toEqual({ password: 'short-but-now-long' });
    await waitForGone('New password for Priya Investigator');
  });

  it('adds a user, and shows a taken username', async () => {
    setMockSession('admin');
    const bodies: unknown[] = [];
    server.use(
      http.get('/api/v1/jobs', () => HttpResponse.json({ items: [], next_cursor: null })),
      http.post('/api/v1/admin/users', async ({ request }) => {
        bodies.push(await request.json());
        return problem(
          422,
          'Unprocessable',
          'VALIDATION_FAILED',
          'That username is taken.',
          request.url,
        );
      }),
    );
    const { user: u } = renderApp('/admin');
    await u.click(await screen.findByRole('button', { name: 'Add a user' }));
    const form = screen.getByRole('form', { name: 'Add a user' });
    const add = within(form).getByRole('button', { name: 'Add the user' });
    expect(add).toBeDisabled();
    await u.type(within(form).getByLabelText('Username'), 'ravi.k');
    await u.type(within(form).getByLabelText('Display name'), 'Ravi Kumar');
    await u.type(within(form).getByLabelText('Password'), 'a-long-password');
    await u.selectOptions(within(form).getByLabelText('Role'), 'INVESTIGATOR');
    expect(within(form).getByText('Works cases and chases')).toBeVisible();
    await u.click(add);
    expect(await within(form).findByText('That username is taken.')).toBeVisible();
    expect(bodies[0]).toEqual({
      username: 'ravi.k',
      display_name: 'Ravi Kumar',
      password: 'a-long-password',
      role: 'INVESTIGATOR',
    });
  });
});

async function waitForGone(label: string) {
  await waitFor(() => {
    expect(screen.queryByLabelText(label)).not.toBeInTheDocument();
  });
}
