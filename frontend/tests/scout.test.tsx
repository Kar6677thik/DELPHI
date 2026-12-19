import { act, screen, waitFor, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { DRAFT_POLL_MS } from '../src/api/scout';
import type { ClusterView, DraftView } from '../src/api/types';
import {
  backtestMessage,
  confidencePresets,
  noReportReason,
  normalise,
  readLoss,
  readSpec,
  staleShadowParent,
} from '../src/routes/TypologyDraftPage';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

afterEach(() => {
  vi.useRealTimers();
});

/** The Typology Scout and the draft editor (`/scout`, `/scout/drafts/:id`, docs/18 §2, #118). */

const DRAFT_ID = '01930000-0000-7000-8000-0000000000d1';

const CLUSTER: ClusterView = {
  id: '01930000-0000-7000-8000-0000000000c1',
  run_id: '01930000-0000-7000-8000-0000000000e1',
  size: 14,
  member_refs: [],
  distinguishing_features: {
    features: [
      {
        feature: 'payee_account_age_days',
        smd: -2.1,
        separates: false,
        cluster_mean: 3,
        reference_mean: 412.5,
      },
      { feature: 'is_new_payee', smd: null, separates: true, cluster_mean: 1, reference_mean: 0 },
    ],
    first_at: '2026-11-20T00:00:00Z',
    last_at: '2026-11-25T00:00:00Z',
  },
  outcome_profile: {},
  created_at: '2026-11-25T10:00:00Z',
  draft_id: DRAFT_ID,
  draft_status: 'CANDIDATE',
  suggested_name: 'New-payee collect scam',
};

function draft(overrides: Partial<DraftView> = {}): DraftView {
  return {
    id: DRAFT_ID,
    cluster_id: CLUSTER.id,
    status: 'DRAFT',
    revision: 2,
    spec: {
      name: 'New-payee collect scam',
      key: 'APP_COLLECT_NEW_PAYEE',
      description: 'Collect requests from payees added minutes before.',
      color: '#7C3AED',
      open_mass_share: 0.5,
      likelihoods: { CALL_STATUS: { probs: [0.25, 0.75], ess: 16 } },
    },
    editors: ['00000000-0000-4000-8000-000000000003'],
    last_edited_by: '00000000-0000-4000-8000-000000000003',
    backtest_report: null,
    backtested_revision: null,
    shadow_kb_version_id: null,
    rolled_back: false,
    approved_by: null,
    rejected_reason: null,
    created_at: '2026-11-25T10:00:00Z',
    updated_at: '2026-11-25T11:00:00Z',
    version: 4,
    issues: [],
    ...overrides,
  };
}

const REPORT = {
  new_hypothesis: 'APP_COLLECT_NEW_PAYEE',
  sessions: 120,
  cases: 8,
  skipped: 1,
  attributed: 11,
  attributed_labelled: 6,
  attributed_labelled_precision: 0.8333,
  genuine_disturbed: 0,
  decision_changes: { 'RELEASE→RELEASE': 100, 'HOLD_FOR_REVIEW→PROTECTIVE_HOLD': 3 },
  unexplained_rate: { before: 0.12, after: 0.04 },
  limitations: ['A replay cannot run probes that were never run.'],
};

/** APP_INVESTMENT's loss block, as the KB serves it: a draft with none takes it (docs/11 §3). */
const APP_INVESTMENT_LOSS = {
  GUARDIAN_PAYMENT: {
    RELEASE: { base_inr: 0, rate: 0.95, vulnerability_scaled: true },
    HOLD_FOR_REVIEW: { base_inr: 200, rate: 0.06, vulnerability_scaled: true },
  },
  CASE_PAYMENT_HOLD: { CONFIRM_FRAUD: { base_inr: 50, rate: 0, vulnerability_scaled: false } },
};

/** Three unexplained items waiting, oldest first (docs/11 §1). */
const QUEUE_ITEMS = [1, 2, 3].map((n) => ({
  id: `01930000-0000-7000-8000-00000000a00${String(n)}`,
  subject_type: 'PAYMENT',
  entered_at: '2026-11-25T20:00:00Z',
  p_unexplained: 0.5 + n / 10,
  payment_id: `01930000-0000-7000-8000-00000000a00${String(n)}`,
  account_id: null,
}));
const FIRST_ITEM = '01930000-0000-7000-8000-00000000a001';

/** docs/11 §5: KB version 7's shadow so far, 12 of the 200 sessions a promotion needs. */
const SHADOW_REPORT = {
  kb_version_id: 7,
  status: 'SHADOW',
  evaluations: 15,
  evaluations_by_subject: { GUARDIAN_SESSION: 12, CASE: 3 },
  agreeing: 13,
  agreement_rate: 13 / 15,
  new_hypotheses: ['APP_COLLECT_NEW_PAYEE'],
  attributed_to_new: 4,
  disagreements: [
    {
      subject_type: 'GUARDIAN_SESSION',
      subject_id: '01930000-0000-7000-8000-0000000000f1',
      shadow_decision: 'HOLD_FOR_REVIEW',
      would_select_first: 'COLLECT_INTENT_CHECK',
      at: '2026-11-26T10:00:00Z',
    },
  ],
  shadow_only_sources: [] as string[],
  minimum_sessions: 200 as number | null,
};

interface Seen {
  patches: { ifMatch: string | null; body: unknown }[];
  runs: number;
  backtests: number;
}

function serve(current: DraftView = draft()): Seen {
  const seen: Seen = { patches: [], runs: 0, backtests: 0 };
  server.use(
    http.get('/api/v1/scout/queue', () =>
      HttpResponse.json({ items: QUEUE_ITEMS, next_cursor: null }),
    ),
    http.get('/api/v1/scout/clusters', () =>
      HttpResponse.json({ items: [CLUSTER], next_cursor: null }),
    ),
    http.post('/api/v1/scout/runs', () => {
      seen.runs += 1;
      return HttpResponse.json({ job_id: crypto.randomUUID(), created: true }, { status: 202 });
    }),
    http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)),
    http.get('/api/v1/typology-drafts/:id/shadow-report', () => HttpResponse.json(SHADOW_REPORT)),
    http.patch('/api/v1/typology-drafts/:id', async ({ request }) => {
      const body = await request.json();
      seen.patches.push({ ifMatch: request.headers.get('If-Match'), body });
      return HttpResponse.json({ ...current, revision: current.revision + 1 });
    }),
    http.post('/api/v1/typology-drafts/:id/backtest', () => {
      seen.backtests += 1;
      return HttpResponse.json(
        { job_id: crypto.randomUUID(), created: true, status: 'QUEUED' },
        { status: 202 },
      );
    }),
    http.get('/api/v1/jobs/:id', ({ params }) =>
      HttpResponse.json({
        id: String(params.id),
        type: 'RUN_BACKTEST',
        status: 'RUNNING',
        progress: 0,
        result: null,
        error: null,
        attempts: 1,
        created_at: '2026-11-25T10:00:00Z',
        finished_at: null,
      }),
    ),
    http.get('/api/v1/kb/versions', () =>
      HttpResponse.json({
        items: [
          {
            id: 1,
            status: 'ACTIVE',
            parent_id: null,
            change_summary: 'Seed.',
            created_by: null,
            created_at: '2026-11-08T00:00:00Z',
            activated_at: null,
            content_sha256: 'abc',
          },
        ],
        next_cursor: null,
      }),
    ),
    http.get('/api/v1/kb/versions/:id', () =>
      HttpResponse.json({
        id: 1,
        status: 'ACTIVE',
        parent_id: null,
        change_summary: 'Seed.',
        created_by: null,
        created_at: '2026-11-08T00:00:00Z',
        activated_at: null,
        content_sha256: 'abc',
        content: {
          hypotheses: {
            GENUINE: { likelihoods: { COLLECT_INTENT_CHECK: { probs: [0.02, 0.98], ess: 20 } } },
            ATO: { likelihoods: { COLLECT_INTENT_CHECK: { probs: [0.02, 0.98], ess: 20 } } },
            APP_INVESTMENT: { loss: APP_INVESTMENT_LOSS },
          },
          sources: {
            CALL_STATUS: {
              kind: 'PROBE',
              mode: 'PASSIVE',
              friction_tier: 'NONE',
              outcomes: ['NO_CALL', 'ON_CALL_UNKNOWN_NUMBER'],
              description: '',
              question: false,
              enabled: true,
            },
            COLLECT_INTENT_CHECK: {
              kind: 'PROBE',
              mode: 'ACTIVE',
              friction_tier: 'LOW',
              outcomes: ['EXPECTS_TO_RECEIVE', 'UNDERSTANDS_PAYING'],
              description: '',
              question: true,
              enabled: false,
            },
          },
          source_order: ['CALL_STATUS', 'COLLECT_INTENT_CHECK'],
          config: {
            elicitation: { default_ess: 20, confidence_ess: { LOW: 12, MEDIUM: 24, HIGH: 60 } },
            scout: { lookback_days: 21 },
          },
        },
      }),
    ),
  );
  return seen;
}

describe('the Typology Scout', () => {
  beforeEach(() => {
    setMockSession('fde');
  });

  it('shows the queue, the clusters with what sets them apart, and their drafts', async () => {
    const seen = serve();
    const { user } = renderApp('/scout');
    const waiting = await screen.findByText('Unexplained items waiting');
    await waitFor(() => {
      expect(waiting.nextElementSibling).toHaveTextContent(/^3$/);
    });
    const table = await screen.findByRole('table', { name: 'Clusters, newest first' });
    const row = within(table).getByRole('row', { name: /New-payee collect scam/ });
    expect(within(row).getByText(/Payee account age days/)).toBeVisible();
    expect(within(row).getByText('412.50')).toBeVisible();
    expect(within(row).getByRole('link', { name: /Candidate/ })).toHaveAttribute(
      'href',
      `/scout/drafts/${DRAFT_ID}`,
    );
    await user.click(screen.getByRole('button', { name: 'Run the Scout now' }));
    expect(await screen.findByText(/Run started/)).toBeVisible();
    expect(seen.runs).toBe(1);
  });

  it('lists the items waiting, and dismisses one with a reason (#525)', async () => {
    serve();
    const posted: { body: unknown; key: string | null }[] = [];
    server.use(
      http.post('/api/v1/scout/queue/:id/dismiss', async ({ params, request }) => {
        posted.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') });
        return HttpResponse.json(QUEUE_ITEMS.find((i) => i.id === params.id));
      }),
    );
    const { user } = renderApp('/scout');
    await user.click(await screen.findByText('Show the items waiting'));
    const table = screen.getByRole('table', { name: 'Unexplained items waiting, oldest first' });
    const row = within(table).getByRole('row', { name: new RegExp(FIRST_ITEM) });
    // 20:00 UTC on the 25th is 01:30 IST on the 26th.
    expect(within(row).getByText(/26 Nov 2026/)).toBeVisible();
    expect(within(row).getByText('0.60')).toBeVisible();
    await user.click(within(row).getByRole('button', { name: `Dismiss ${FIRST_ITEM}` }));
    const form = within(row).getByRole('form', { name: `Dismiss ${FIRST_ITEM}` });
    const confirm = within(form).getByRole('button', { name: 'Dismiss it' });
    expect(confirm).toBeDisabled(); // a reason first
    await user.type(within(form).getByLabelText('Reason for dismissing'), ' Test payment ');
    await user.click(confirm);
    expect(await screen.findByText('Dismissed. The item left the queue.')).toBeVisible();
    expect(posted).toHaveLength(1);
    expect(posted[0]?.body).toEqual({ reason: 'Test payment' });
    expect(posted[0]?.key).toMatch(/^[0-9a-f-]{36}$/); // its own Idempotency-Key
  });

  it.each([
    [404, 'NOT_FOUND', 'This item had already left the queue, so nothing changed.'],
    [409, 'CONFLICT', 'Another engineer dismissed this item first.'],
  ])('says why a dismissal was refused (%i, #525)', async (status, code, text) => {
    serve();
    server.use(
      http.post('/api/v1/scout/queue/:id/dismiss', ({ request }) =>
        problem(status, 'Refused', code, 'Refused.', request.url),
      ),
    );
    const { user } = renderApp('/scout');
    await user.click(await screen.findByText('Show the items waiting'));
    await user.click(screen.getByRole('button', { name: `Dismiss ${FIRST_ITEM}` }));
    await user.type(screen.getByLabelText('Reason for dismissing'), 'Duplicate');
    await user.click(screen.getByRole('button', { name: 'Dismiss it' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(text);
  });

  it('pages the clusters with the cursor, so an older draft stays reachable', async () => {
    serve();
    server.use(
      http.get('/api/v1/scout/clusters', ({ request }) => {
        const cursor = new URL(request.url).searchParams.get('cursor');
        return HttpResponse.json(
          cursor === 'older'
            ? {
                items: [{ ...CLUSTER, id: 'c-2', suggested_name: 'Older cluster' }],
                next_cursor: null,
              }
            : { items: [CLUSTER], next_cursor: 'older' },
        );
      }),
    );
    const { user } = renderApp('/scout');
    await screen.findByRole('row', { name: /New-payee collect scam/ });
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('row', { name: /Older cluster/ })).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it('shows when a cluster was found in IST, whatever the browser zone', async () => {
    serve();
    server.use(
      http.get('/api/v1/scout/clusters', () =>
        HttpResponse.json({
          items: [{ ...CLUSTER, created_at: '2026-11-25T20:00:00Z' }],
          next_cursor: null,
        }),
      ),
    );
    renderApp('/scout');
    const row = await screen.findByRole('row', { name: /New-payee collect scam/ });
    // 20:00 UTC on the 25th is 01:30 IST on the 26th.
    expect(within(row).getByText('26 Nov 2026')).toBeVisible();
  });

  it("says when the run's progress can't be read, and picks it up again on request", async () => {
    serve();
    let readable = false;
    server.use(
      http.get('/api/v1/jobs/:id', ({ params, request }) =>
        readable
          ? HttpResponse.json({
              id: String(params.id),
              type: 'RUN_SCOUT',
              status: 'SUCCEEDED',
              progress: 1,
              result: null,
              error: null,
              attempts: 1,
              created_at: '2026-11-25T10:00:00Z',
              finished_at: '2026-11-25T10:01:00Z',
            })
          : problem(404, 'Not Found', 'NOT_FOUND', 'No such job.', request.url),
      ),
    );
    const { user } = renderApp('/scout');
    await user.click(await screen.findByRole('button', { name: 'Run the Scout now' }));
    expect(await screen.findByText('No such job.')).toBeVisible();
    readable = true;
    await user.click(screen.getByRole('button', { name: 'Check again' }));
    expect(await screen.findByText('The run ended. Its clusters are below.')).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull();
  });

  it('lets a viewer read it without the run button', async () => {
    setMockSession('viewer');
    serve();
    renderApp('/scout');
    expect(await screen.findByRole('table', { name: 'Clusters, newest first' })).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Run the Scout now' })).toBeNull();
    // The items show, but only `fde` dismisses one (#525).
    expect(
      screen.getByRole('table', { name: 'Unexplained items waiting, oldest first' }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: `Dismiss ${FIRST_ITEM}` })).toBeNull();
  });
});

describe('the typology draft editor', () => {
  beforeEach(() => {
    setMockSession('fde');
  });

  it('normalises the weights live and saves the normalised row with the ETag', async () => {
    const seen = serve();
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const row = await screen.findByRole('group', { name: 'Call status' });
    const onCall = await within(row).findByLabelText('On call unknown number');
    await user.clear(onCall);
    await user.type(onCall, '3');
    const noCall = within(row).getByLabelText('No call');
    await user.clear(noCall);
    await user.type(noCall, '1');
    expect(within(row).getByText('75%')).toBeVisible();
    // The confidence presets are the ACTIVE KB's `elicitation.confidence_ess`, not fixed numbers.
    await user.selectOptions(within(row).getByLabelText('Confidence'), '60');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('Saved as revision 3.')).toBeVisible();
    expect(seen.patches).toHaveLength(1);
    expect(seen.patches[0]?.ifMatch).toBe('"4"');
    expect(seen.patches[0]?.body).toMatchObject({
      key: 'APP_COLLECT_NEW_PAYEE',
      likelihoods: { CALL_STATUS: { probs: [0.25, 0.75], ess: 60 } },
    });
  });

  it('shows the KB rules a save breaks', async () => {
    serve();
    server.use(
      http.patch('/api/v1/typology-drafts/:id', ({ request }) =>
        HttpResponse.json(
          {
            type: 'about:blank',
            title: 'Unprocessable Entity',
            status: 422,
            detail: 'The draft breaks the KB rules.',
            code: 'VALIDATION_FAILED',
            instance: new URL(request.url).pathname,
            request_id: crypto.randomUUID(),
            errors: [
              {
                path: 'hypotheses.APP_COLLECT_NEW_PAYEE',
                code: 'OPEN_MASS',
                message: 'open_mass_share exceeds 0.9',
              },
            ],
          },
          { status: 422, headers: { 'Content-Type': 'application/problem+json' } },
        ),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    await user.click(await screen.findByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('What the KB rules refuse')).toBeVisible();
    expect(screen.getByText('open_mass_share exceeds 0.9')).toBeVisible();
  });

  it('starts a backtest and shows its report, flagged stale after an edit', async () => {
    const seen = serve(draft({ backtest_report: REPORT, backtested_revision: 1 }));
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Backtest' });
    expect(within(section).getByText(/report is for revision 1/)).toBeVisible();
    expect(within(section).getByText('11')).toBeVisible();
    expect(within(section).getByText('83% of 6')).toBeVisible();
    expect(within(section).getByText('12% → 4%')).toBeVisible();
    expect(within(section).getByText('Hold for review → Protective hold')).toBeVisible();
    await user.click(within(section).getByRole('button', { name: 'Backtest revision 2' }));
    expect(await within(section).findByText(/Backtest started/)).toBeVisible();
    expect(seen.backtests).toBe(1);
  });

  it('cannot edit or backtest a draft with KB issues or past review', async () => {
    serve(
      draft({
        status: 'CANDIDATE',
        issues: [{ path: 'hypotheses', code: 'KEY', message: 'A key is required.' }],
      }),
    );
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByText('A key is required.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Backtest revision 2' })).toBeDisabled();
  });

  it('keeps unsaved edits when someone saves a new revision, and offers a reload', async () => {
    let current = draft();
    serve(current);
    server.use(http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)));
    const { user, queryClient } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const name = await screen.findByLabelText('Display name');
    await user.clear(name);
    await user.type(name, 'My edit');
    // Someone's save bumps the revision (and the version) on the server.
    current = draft({ version: 5, revision: 3, spec: { ...draft().spec, name: 'Server name' } });
    await queryClient.invalidateQueries();
    expect(await screen.findByText(/changed on the server/)).toBeVisible();
    expect(screen.getByLabelText('Display name')).toHaveValue('My edit');
    expect(screen.getByRole('button', { name: 'Save as revision 4' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: /Reload the draft/ }));
    expect(screen.getByLabelText('Display name')).toHaveValue('Server name');
  });

  it('keeps editing through a backtest, which bumps the version but not the revision', async () => {
    let current = draft();
    const seen = serve(current);
    server.use(http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)));
    const { user, queryClient } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const name = await screen.findByLabelText('Display name');
    await user.clear(name);
    await user.type(name, 'My edit');
    // The backtest's report lands: version 4 → 5, revision still 2.
    current = draft({
      version: 5,
      status: 'BACKTESTED',
      backtest_report: REPORT,
      backtested_revision: 2,
    });
    await queryClient.invalidateQueries();
    expect(await screen.findByText(/Queue items it now explains/)).toBeVisible();
    expect(screen.queryByText(/changed on the server/)).toBeNull();
    expect(screen.getByLabelText('Display name')).toHaveValue('My edit');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    await waitFor(() => {
      expect(seen.patches).toHaveLength(1);
    });
    expect(seen.patches[0]?.ifMatch).toBe('"5"'); // the server's version now, quietly
    expect(seen.patches[0]?.body).toMatchObject({ name: 'My edit' });
  });

  it('locks the form while a save is in flight, so nothing typed then is lost', async () => {
    serve();
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.patch('/api/v1/typology-drafts/:id', async () => {
        await held;
        return HttpResponse.json({ ...draft(), revision: 3, version: 5 });
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    await user.type(await screen.findByLabelText('Display name'), '!');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    await waitFor(() => {
      expect(screen.getByLabelText('Display name')).toBeDisabled();
    });
    release();
    await waitFor(() => {
      expect(screen.getByLabelText('Display name')).toBeEnabled();
    });
  });

  it('takes a server-side bump quietly when nothing is unsaved', async () => {
    let current = draft();
    serve(current);
    server.use(http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)));
    const { queryClient } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByLabelText('Display name')).toHaveValue('New-payee collect scam');
    current = draft({ version: 5, spec: { ...draft().spec, name: 'After the backtest' } });
    await queryClient.invalidateQueries();
    await waitFor(() => {
      expect(screen.getByLabelText('Display name')).toHaveValue('After the backtest');
    });
    expect(screen.queryByText(/changed on the server/)).toBeNull();
  });

  it('explains a 412 and keeps the edits until the reload', async () => {
    serve();
    server.use(
      http.patch('/api/v1/typology-drafts/:id', ({ request }) =>
        problem(412, 'Precondition Failed', 'VERSION_CONFLICT', 'Stale ETag.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const name = await screen.findByLabelText('Display name');
    await user.type(name, '!');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText(/Someone saved this draft after you started/)).toBeVisible();
    expect(screen.getByLabelText('Display name')).toHaveValue('New-payee collect scam!');
  });

  it('makes the form read-only after a 409, and for a superseded draft', async () => {
    serve();
    server.use(
      http.patch('/api/v1/typology-drafts/:id', ({ request }) =>
        problem(409, 'Conflict', 'INVALID_STATE_TRANSITION', 'Not editable.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    await user.click(await screen.findByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText(/can no longer be edited/)).toBeVisible();
    expect(screen.getByLabelText('Display name')).toBeDisabled();
  });

  it('says a superseded draft is kept for audit and is read-only', async () => {
    serve(draft({ status: 'SUPERSEDED' }));
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByText(/superseded this candidate/)).toBeVisible();
    expect(screen.getByLabelText('Display name')).toBeDisabled();
  });

  it('says a promoted draft was rolled back and its items are queued again', async () => {
    serve(draft({ status: 'PROMOTED', shadow_kb_version_id: 7, rolled_back: true }));
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByText(/assignment of its cluster was removed/)).toBeVisible();
    expect(screen.getByText(/rolled back · revision/)).toBeVisible();
  });

  it('picks up a rollback made elsewhere while a promoted draft is open', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let current = draft({ status: 'PROMOTED', shadow_kb_version_id: 7 });
    serve(current);
    server.use(http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)));
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByText(/Promoted · revision/)).toBeVisible();
    current = { ...current, rolled_back: true };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(DRAFT_POLL_MS + 100);
    });
    expect(await screen.findByText(/assignment of its cluster was removed/)).toBeVisible();
  });

  it('never sends a colour nobody chose', async () => {
    const bare = draft();
    const seen = serve(draft({ spec: { ...bare.spec, color: undefined } }));
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    await user.type(await screen.findByLabelText('Display name'), '!');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    await waitFor(() => {
      expect(seen.patches).toHaveLength(1);
    });
    expect(seen.patches[0]?.body).not.toHaveProperty('color');
  });

  it('sends a cleared open mass share as null, so the server default applies', async () => {
    const bare = draft();
    const seen = serve(draft({ spec: { ...bare.spec, open_mass_share: 0.3 } }));
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const share = await screen.findByLabelText('Open mass share');
    expect(share).toHaveValue(0.3);
    await user.clear(share);
    expect(share).toHaveAttribute('placeholder', 'Server default');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    await waitFor(() => {
      expect(seen.patches).toHaveLength(1);
    });
    expect(seen.patches[0]?.body).toHaveProperty('open_mass_share', null);
  });

  it('takes any open mass share from 0 to 1, and saves it', async () => {
    const seen = serve();
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const share = await screen.findByLabelText('Open mass share');
    await user.clear(share);
    await user.type(share, '0.33');
    expect(share).toBeValid();
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    await waitFor(() => {
      expect(seen.patches).toHaveLength(1);
    });
    expect(seen.patches[0]?.body).toHaveProperty('open_mass_share', 0.33);
  });

  it('keeps the editor and its edits when a background re-read fails', async () => {
    serve();
    const { user, queryClient } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const name = await screen.findByLabelText('Display name');
    await user.clear(name);
    await user.type(name, 'My edit');
    server.use(
      http.get('/api/v1/typology-drafts/:id', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No typology draft.', request.url),
      ),
    );
    await queryClient.refetchQueries();
    expect(await screen.findByText(/Could not refresh the draft/)).toBeVisible();
    expect(screen.getByLabelText('Display name')).toHaveValue('My edit');
    expect(screen.getByRole('button', { name: 'Save as revision 3' })).toBeEnabled();
  });

  it("says when a backtest's progress can't be read, and offers to check again", async () => {
    serve();
    server.use(
      http.get('/api/v1/jobs/:id', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such job.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Backtest' });
    await user.click(within(section).getByRole('button', { name: 'Backtest revision 2' }));
    expect(await within(section).findByText('No such job.')).toBeVisible();
    expect(within(section).getByRole('button', { name: 'Check again' })).toBeEnabled();
  });

  it('names unsaved edits on a draft a Scout run superseded, and offers the stored one', async () => {
    let current = draft();
    serve(current);
    server.use(http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)));
    const { user, queryClient } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const name = await screen.findByLabelText('Display name');
    await user.clear(name);
    await user.type(name, 'My edit');
    // RUN_SCOUT supersedes the candidate: a new status, the same revision.
    current = draft({ status: 'SUPERSEDED', version: 5 });
    await queryClient.invalidateQueries();
    expect(await screen.findByText(/were not saved/)).toBeVisible();
    expect(screen.getByLabelText('Display name')).toHaveValue('My edit');
    expect(screen.getByLabelText('Display name')).toBeDisabled();
    await user.click(
      screen.getByRole('button', { name: 'Discard your edits and show the draft as stored' }),
    );
    expect(screen.getByLabelText('Display name')).toHaveValue('New-payee collect scam');
    expect(screen.queryByText(/were not saved/)).toBeNull();
  });

  it("drops an earlier revision's backtest status once a save makes a new revision", async () => {
    let current = draft();
    serve(current);
    server.use(
      http.get('/api/v1/typology-drafts/:id', () => HttpResponse.json(current)),
      http.patch('/api/v1/typology-drafts/:id', () => {
        current = draft({ revision: 3, version: 5 });
        return HttpResponse.json(current);
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Backtest' });
    await user.click(within(section).getByRole('button', { name: 'Backtest revision 2' }));
    expect(await within(section).findByText(/Backtest started/)).toBeVisible();
    await user.type(screen.getByLabelText('Display name'), '!');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    const fresh = await screen.findByRole('button', { name: 'Backtest revision 3' });
    expect(fresh).toBeEnabled();
    expect(screen.queryByText(/Backtest started/)).toBeNull();
  });

  it("waits for a reused backtest's result before saying its report is below", async () => {
    serve(draft({ backtested_revision: null, backtest_report: null }));
    server.use(
      http.post('/api/v1/typology-drafts/:id/backtest', () =>
        HttpResponse.json(
          { job_id: crypto.randomUUID(), created: false, status: 'SUCCEEDED' },
          { status: 202 },
        ),
      ),
      http.get('/api/v1/jobs/:id', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such job.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Backtest' });
    await user.click(within(section).getByRole('button', { name: 'Backtest revision 2' }));
    expect(await within(section).findByText('No such job.')).toBeVisible();
    expect(within(section).getByText(/Checking whether it left a new report/)).toBeVisible();
    expect(within(section).queryByText(/report is below/)).toBeNull();
  });

  it('puts a backtested draft in shadow, then says what promotion needs (#119)', async () => {
    serve(draft({ status: 'BACKTESTED', backtest_report: REPORT, backtested_revision: 2 }));
    let posted = '';
    let ifMatch: string | null = null;
    const inShadow = draft({ status: 'IN_SHADOW', shadow_kb_version_id: 7 });
    server.use(
      http.get('/api/v1/typology-drafts/:id', () =>
        HttpResponse.json(
          posted
            ? inShadow
            : draft({ status: 'BACKTESTED', backtest_report: REPORT, backtested_revision: 2 }),
        ),
      ),
      http.post('/api/v1/typology-drafts/:id/shadow', ({ request }) => {
        posted = new URL(request.url).pathname;
        ifMatch = request.headers.get('If-Match');
        return HttpResponse.json(inShadow);
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await user.click(within(section).getByRole('button', { name: 'Put revision 2 in shadow' }));
    expect(await within(section).findByText(/In shadow as KB version 7/)).toBeVisible();
    expect(posted).toBe(`/api/v1/typology-drafts/${DRAFT_ID}/shadow`);
    expect(ifMatch).toBe('"4"'); // the version this page showed (#362)
    expect(within(section).getByRole('link', { name: 'See KB version 7' })).toHaveAttribute(
      'href',
      '/kb?v=7',
    );
    expect(within(section).getByRole('button', { name: 'Promote to the KB in use' })).toBeVisible();
  });

  it('refuses to shadow a revision changed since the page loaded it, and shows the new one', async () => {
    const backtested = (revision: number, version: number) =>
      draft({
        status: 'BACKTESTED',
        backtest_report: REPORT,
        backtested_revision: revision,
        revision,
        version,
      });
    let refused = false;
    serve(backtested(2, 4));
    server.use(
      http.get('/api/v1/typology-drafts/:id', () =>
        HttpResponse.json(refused ? backtested(3, 6) : backtested(2, 4)),
      ),
      http.post('/api/v1/typology-drafts/:id/shadow', ({ request }) => {
        refused = true;
        return problem(
          412,
          'Precondition Failed',
          'VERSION_CONFLICT',
          'The draft changed since you loaded it; reload it and review it again.',
          request.url,
        );
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await user.click(within(section).getByRole('button', { name: 'Put revision 2 in shadow' }));
    const alert = await within(section).findByRole('alert');
    expect(alert).toHaveTextContent('Could not put the draft in shadow');
    expect(alert).toHaveTextContent('review it again');
    // The refetch shows the revision now backtested, so the next click names it.
    expect(
      await within(section).findByRole('button', { name: 'Put revision 3 in shadow' }),
    ).toBeVisible();
  });

  /** A draft in shadow as KB version 7 that the signed-in engineer never edited. */
  const shadowed = (extra: Partial<DraftView> = {}) =>
    draft({ status: 'IN_SHADOW', shadow_kb_version_id: 7, editors: [], ...extra });

  async function confirmPromotion() {
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await user.click(within(section).getByRole('button', { name: 'Promote to the KB in use' }));
    const confirm = within(section).getByRole('group', { name: 'Confirm' });
    return { user, section, confirm };
  }

  it('promotes after a confirmation naming the version retired and the one taking over', async () => {
    let promoted = false;
    serve(shadowed());
    server.use(
      http.get('/api/v1/typology-drafts/:id', () =>
        HttpResponse.json(promoted ? shadowed({ status: 'PROMOTED' }) : shadowed()),
      ),
      http.post('/api/v1/typology-drafts/:id/promote', () => {
        promoted = true;
        return HttpResponse.json(shadowed({ status: 'PROMOTED' }));
      }),
    );
    const { user, section, confirm } = await confirmPromotion();
    expect(confirm).toHaveTextContent(
      'KB version 1 is retired, and KB version 7 decides every later session.',
    );
    expect(promoted).toBe(false);
    await user.click(within(confirm).getByRole('button', { name: 'Yes, promote it' }));
    expect(await within(section).findByText(/Promoted as KB version 7\./)).toBeVisible();
    expect(promoted).toBe(true);
  });

  it.each([
    ['FOUR_EYES_REQUIRED', 'Four-eyes: someone who has not edited this change must approve it.'],
    ['SHADOW_INSUFFICIENT', 'Promotion needs 200 shadow evaluations; KB version 7 has 12.'],
    ['KB_STALE_PARENT', 'KB version 7 was built on version 1, but version 3 is ACTIVE now.'],
    ['INVALID_STATE_TRANSITION', 'Draft is PROMOTED, not IN_SHADOW.'],
  ])('shows why a promotion was refused (%s)', async (code, detail) => {
    serve(shadowed());
    server.use(
      http.post('/api/v1/typology-drafts/:id/promote', ({ request }) =>
        problem(409, 'Conflict', code, detail, request.url),
      ),
    );
    const { user, section, confirm } = await confirmPromotion();
    await user.click(within(confirm).getByRole('button', { name: 'Yes, promote it' }));
    const alert = await within(section).findByRole('alert');
    expect(alert).toHaveTextContent('Could not promote the draft');
    expect(alert).toHaveTextContent(detail);
    expect(alert).toHaveTextContent(code);
  });

  it('keeps the promotion buttons disabled while it is pending', async () => {
    serve(shadowed());
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post('/api/v1/typology-drafts/:id/promote', async () => {
        await held;
        return HttpResponse.json(shadowed({ status: 'PROMOTED' }));
      }),
    );
    const { user, confirm } = await confirmPromotion();
    const yes = within(confirm).getByRole('button', { name: 'Yes, promote it' });
    await user.click(yes);
    await waitFor(() => {
      expect(yes).toBeDisabled();
    });
    expect(within(confirm).getByRole('button', { name: 'Cancel' })).toBeDisabled();
    release();
  });

  it('tells an engineer who edited the draft that someone else promotes it', async () => {
    serve(shadowed({ editors: ['00000000-0000-4000-8000-000000000003'] })); // the fde user
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await waitFor(() => {
      expect(
        within(section).getByRole('button', { name: 'Promote to the KB in use' }),
      ).toBeDisabled();
    });
    expect(within(section).getByText(/another engineer approves its promotion/)).toBeVisible();
  });

  /** KB versions with 7 in shadow on version `parent`, and version 3 ACTIVE (a rollback since). */
  const versionsWithShadowOn = (parent: number) =>
    http.get('/api/v1/kb/versions', () =>
      HttpResponse.json({
        items: [7, 3].map((id) => ({
          id,
          status: id === 7 ? 'SHADOW' : 'ACTIVE',
          parent_id: id === 7 ? parent : 1,
          change_summary: '',
          created_by: null,
          created_at: '2026-11-08T00:00:00Z',
          activated_at: null,
          content_sha256: 'abc',
        })),
        next_cursor: null,
      }),
    );

  it('recreates a stale shadow on the current ACTIVE instead of promoting it (#352)', async () => {
    let rebased = false;
    serve(shadowed());
    server.use(
      versionsWithShadowOn(1),
      http.get('/api/v1/typology-drafts/:id', () =>
        HttpResponse.json(rebased ? shadowed({ shadow_kb_version_id: 8 }) : shadowed()),
      ),
      http.post('/api/v1/typology-drafts/:id/rebase', () => {
        rebased = true;
        return HttpResponse.json(shadowed({ shadow_kb_version_id: 8 }));
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    const recreate = await within(section).findByRole('button', {
      name: 'Recreate on current ACTIVE',
    });
    expect(
      within(section).getByText(/was built on version 1, but version 3 is in use/),
    ).toBeVisible();
    expect(
      within(section).getByRole('button', { name: 'Promote to the KB in use' }),
    ).toBeDisabled();
    await user.click(recreate);
    expect(await within(section).findByText(/In shadow as KB version 8/)).toBeVisible();
    expect(rebased).toBe(true);
  });

  it('offers no recreate while the shadow is on the version in use', async () => {
    serve(shadowed());
    server.use(versionsWithShadowOn(3));
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await waitFor(() => {
      expect(
        within(section).getByRole('button', { name: 'Promote to the KB in use' }),
      ).toBeEnabled();
    });
    expect(
      within(section).queryByRole('button', { name: 'Recreate on current ACTIVE' }),
    ).toBeNull();
  });

  it('shows why a recreate was refused', async () => {
    serve(shadowed());
    server.use(
      versionsWithShadowOn(1),
      http.post('/api/v1/typology-drafts/:id/rebase', ({ request }) =>
        problem(409, 'Conflict', 'INVALID_STATE_TRANSITION', 'Nothing to recreate.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await user.click(
      await within(section).findByRole('button', { name: 'Recreate on current ACTIVE' }),
    );
    const alert = await within(section).findByRole('alert');
    expect(alert).toHaveTextContent('Could not recreate the shadow on the current ACTIVE');
    expect(alert).toHaveTextContent('Nothing to recreate.');
  });

  it('rejects a draft only with a reason and a confirmation, and shows it', async () => {
    serve();
    let body: unknown = null;
    server.use(
      http.get('/api/v1/typology-drafts/:id', () =>
        HttpResponse.json(
          body === null ? draft() : draft({ status: 'REJECTED', rejected_reason: 'Too broad.' }),
        ),
      ),
      http.post('/api/v1/typology-drafts/:id/reject', async ({ request }) => {
        body = await request.json();
        return HttpResponse.json(draft({ status: 'REJECTED', rejected_reason: 'Too broad.' }));
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    const reject = within(section).getByRole('button', { name: 'Reject the draft' });
    expect(reject).toBeDisabled();
    await user.type(within(section).getByLabelText('Reason for rejecting'), 'Too broad.');
    await user.click(reject);
    const confirm = within(section).getByRole('group', { name: 'Confirm' });
    expect(confirm).toHaveTextContent('The draft is rejected for good.');
    expect(body).toBeNull();
    await user.click(within(confirm).getByRole('button', { name: 'Yes, reject it' }));
    // One full stop, though the reason ends in one.
    expect(await within(section).findByText('Rejected: Too broad.')).toBeVisible();
    expect(body).toEqual({ reason: 'Too broad.' });
  });

  it('says a draft in shadow takes its shadow version with it, and shows a refused reject', async () => {
    serve(shadowed());
    server.use(
      http.post('/api/v1/typology-drafts/:id/reject', ({ request }) =>
        problem(409, 'Conflict', 'INVALID_STATE_TRANSITION', 'Draft is PROMOTED.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    await user.type(within(section).getByLabelText('Reason for rejecting'), 'Too broad');
    await user.click(within(section).getByRole('button', { name: 'Reject the draft' }));
    const confirm = within(section).getByRole('group', { name: 'Confirm' });
    expect(confirm).toHaveTextContent('its shadow, KB version 7, with it');
    await user.click(within(confirm).getByRole('button', { name: 'Yes, reject it' }));
    const alert = await within(section).findByRole('alert');
    expect(alert).toHaveTextContent('Could not reject the draft');
    expect(alert).toHaveTextContent('Draft is PROMOTED.');
  });

  it('announces where the draft stands (#361)', async () => {
    serve(shadowed());
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    expect(within(section).getByRole('status')).toHaveTextContent(/In shadow as KB version 7/);
  });

  it('shows a viewer where the draft stands, with no lifecycle actions', async () => {
    setMockSession('viewer');
    serve(shadowed());
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    expect(within(section).getByText(/In shadow as KB version 7/)).toBeVisible();
    expect(within(section).queryByRole('button')).toBeNull();
    expect(within(section).queryByLabelText('Reason for rejecting')).toBeNull();
  });

  it('shows a viewer the draft with its inputs disabled', async () => {
    setMockSession('viewer');
    serve();
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByLabelText('Display name')).toBeDisabled();
    expect(screen.queryByRole('button', { name: /Save as revision/ })).toBeNull();
  });

  it('shows a missing draft as not found', async () => {
    serve();
    server.use(
      http.get('/api/v1/typology-drafts/:id', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No typology draft.', request.url),
      ),
    );
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    expect(await screen.findByRole('alert')).toHaveTextContent('No typology draft.');
  });

  it("enables a disabled source with a row of its own, and saves every hypothesis's row (#525)", async () => {
    const seen = serve();
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const enable = await screen.findByRole('checkbox', {
      name: 'Enable Collect intent check in this draft',
    });
    expect(screen.queryByRole('group', { name: 'Collect intent check' })).toBeNull();
    await user.click(enable);
    // Its row joins the likelihood rows, from even odds, worth what the KB's rows are.
    const row = await screen.findByRole('group', { name: 'Collect intent check' });
    const receive = within(row).getByLabelText('Expects to receive');
    await user.clear(receive);
    await user.type(receive, '9');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('Saved as revision 3.')).toBeVisible();
    expect(seen.patches[0]?.body).toMatchObject({
      likelihoods: { COLLECT_INTENT_CHECK: { probs: [0.9, 0.1], ess: 20 } },
      enabled_sources: {
        COLLECT_INTENT_CHECK: {
          GENUINE: { probs: [0.02, 0.98], ess: 20 },
          ATO: { probs: [0.02, 0.98], ess: 20 },
          APP_COLLECT_NEW_PAYEE: { probs: [0.9, 0.1], ess: 20 },
        },
      },
    });
  });

  it('edits the F3 stages and contexts, and saves them (#525)', async () => {
    const seen = serve();
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const stages = await screen.findByRole('group', { name: 'F3 stages' });
    const contexts = screen.getByRole('group', { name: 'Contexts' });
    // None stored: no stage, and the server's default context.
    expect(within(stages).getByLabelText('Execution')).not.toBeChecked();
    expect(within(contexts).getByLabelText('Outbound payment')).toBeChecked();
    await user.click(within(stages).getByLabelText('Monetization'));
    await user.click(within(stages).getByLabelText('Initial access'));
    await user.click(within(contexts).getByLabelText('Account review'));
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('Saved as revision 3.')).toBeVisible();
    expect(seen.patches[0]?.body).toMatchObject({
      f3_stages: ['INITIAL_ACCESS', 'MONETIZATION'], // in the KB's order, not the clicks'
      contexts: ['OUTBOUND_PAYMENT', 'ACCOUNT_REVIEW'],
    });
  });

  it("shows APP_INVESTMENT's loss block until a cell is edited, then saves the block (#525)", async () => {
    const seen = serve();
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const block = await screen.findByRole('group', { name: 'Loss block' });
    expect(
      await within(block).findByText(
        "APP investment's, as the server copies it until you edit a cell.",
      ),
    ).toBeVisible();
    const rate = await within(block).findByLabelText('Guardian payment, Release: rate');
    expect(rate).toHaveValue(0.95);
    await user.clear(rate);
    await user.type(rate, '0.9');
    await user.click(
      within(block).getByLabelText('Case payment hold, Confirm fraud: scaled by vulnerability'),
    );
    expect(within(block).getByText(/This draft's own/)).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('Saved as revision 3.')).toBeVisible();
    expect((seen.patches[0]?.body as { loss: unknown }).loss).toEqual({
      GUARDIAN_PAYMENT: {
        RELEASE: { base_inr: 0, rate: 0.9, vulnerability_scaled: true },
        HOLD_FOR_REVIEW: { base_inr: 200, rate: 0.06, vulnerability_scaled: true },
      },
      CASE_PAYMENT_HOLD: { CONFIRM_FRAUD: { base_inr: 50, rate: 0, vulnerability_scaled: true } },
    });
  });

  it("sends a null loss while the block is APP_INVESTMENT's, and puts it back (#525)", async () => {
    const own = {
      GUARDIAN_PAYMENT: { RELEASE: { base_inr: 10, rate: 0.5, vulnerability_scaled: false } },
    };
    const seen = serve(draft({ spec: { ...draft().spec, loss: own } }));
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const block = await screen.findByRole('group', { name: 'Loss block' });
    expect(within(block).getByLabelText('Guardian payment, Release: base')).toHaveValue(10);
    await user.click(
      within(block).getByRole('button', { name: "Use APP investment's block again" }),
    );
    expect(within(block).getByLabelText('Guardian payment, Release: base')).toHaveValue(0);
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('Saved as revision 3.')).toBeVisible();
    expect(seen.patches[0]?.body).toMatchObject({ loss: null });
  });

  it('keeps edited stages, contexts and loss through a 412 (#525)', async () => {
    serve();
    server.use(
      http.patch('/api/v1/typology-drafts/:id', ({ request }) =>
        problem(412, 'Precondition Failed', 'VERSION_CONFLICT', 'Stale ETag.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const execution = await screen.findByLabelText('Execution');
    await user.click(execution);
    const base = await screen.findByLabelText('Guardian payment, Hold for review: base');
    await user.clear(base);
    await user.type(base, '150');
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText(/Someone saved this draft after you started/)).toBeVisible();
    expect(execution).toBeChecked();
    expect(base).toHaveValue(150);
  });

  it('keeps a source switched on through a 412, until the reload discards it (#525)', async () => {
    serve();
    server.use(
      http.patch('/api/v1/typology-drafts/:id', ({ request }) =>
        problem(412, 'Precondition Failed', 'VERSION_CONFLICT', 'Stale ETag.', request.url),
      ),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const enable = await screen.findByRole('checkbox', {
      name: 'Enable Collect intent check in this draft',
    });
    await user.click(enable);
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText(/Someone saved this draft after you started/)).toBeVisible();
    expect(enable).toBeChecked();
    expect(screen.getByRole('group', { name: 'Collect intent check' })).toBeVisible();
    await user.click(
      screen.getByRole('button', { name: 'Reload the draft (discards your edits)' }),
    );
    expect(enable).not.toBeChecked();
    expect(screen.queryByRole('group', { name: 'Collect intent check' })).toBeNull();
  });

  it('shows a stored enabled source checked, with its own row, and switches it off (#525)', async () => {
    const own = { probs: [0.7, 0.3], ess: 24 };
    const seen = serve(
      draft({
        spec: {
          ...draft().spec,
          // The enabled source's row wins over the cluster's (docs/11 §3).
          likelihoods: {
            CALL_STATUS: { probs: [0.25, 0.75], ess: 16 },
            COLLECT_INTENT_CHECK: { probs: [0.5, 0.5], ess: 3 },
          },
          enabled_sources: {
            COLLECT_INTENT_CHECK: {
              GENUINE: { probs: [0.02, 0.98], ess: 20 },
              ATO: { probs: [0.02, 0.98], ess: 20 },
              APP_COLLECT_NEW_PAYEE: own,
            },
          },
        },
      }),
    );
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const enable = await screen.findByRole('checkbox', {
      name: 'Enable Collect intent check in this draft',
    });
    expect(enable).toBeChecked();
    const row = screen.getByRole('group', { name: 'Collect intent check' });
    expect(within(row).getByText('70%')).toBeVisible();
    await user.click(enable);
    await user.click(screen.getByRole('button', { name: 'Save as revision 3' }));
    expect(await screen.findByText('Saved as revision 3.')).toBeVisible();
    expect(seen.patches[0]?.body).toMatchObject({ enabled_sources: {} });
  });

  it('shows how far the shadow has got against the promotion minimum (#525)', async () => {
    serve(shadowed());
    const { user } = renderApp(`/scout/drafts/${DRAFT_ID}`);
    const progress = await screen.findByRole('group', { name: 'Shadow progress' });
    expect(progress).toHaveTextContent(
      "12 of 200 Guardian sessions evaluated in shadow (and 3 case updates, which don't count). 188 more before it can be promoted.",
    );
    const bar = within(progress).getByRole('progressbar', {
      name: 'Shadow sessions against the minimum',
    });
    expect(bar).toHaveAttribute('value', '12');
    expect(bar).toHaveAttribute('max', '200');
    expect(within(progress).getByText('87%')).toBeVisible(); // 13 of 15 agree
    expect(within(progress).getByText('4')).toBeVisible(); // explained by the new typology
    expect(within(progress).getByText('2')).toBeVisible(); // decided differently
    await user.click(within(progress).getByText('The latest 1 decided differently'));
    expect(
      within(progress).getByText(
        /the shadow would hold for review, asking Collect intent check first/,
      ),
    ).toBeVisible();
  });

  it('says when the shadow has enough, and names sources never asked yet (#525)', async () => {
    serve(shadowed());
    server.use(
      http.get('/api/v1/typology-drafts/:id/shadow-report', () =>
        HttpResponse.json({
          ...SHADOW_REPORT,
          evaluations_by_subject: { GUARDIAN_SESSION: 10 },
          minimum_sessions: 10, // DEMO mode's minimum
          disagreements: [],
          shadow_only_sources: ['COLLECT_INTENT_CHECK'],
        }),
      ),
    );
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    const progress = await screen.findByRole('group', { name: 'Shadow progress' });
    expect(progress).toHaveTextContent(
      '10 of 10 Guardian sessions evaluated in shadow. Enough to promote.',
    );
    expect(progress).toHaveTextContent(
      'Enabled only in the shadow, so never asked yet: Collect intent check.',
    );
    expect(within(progress).queryByText(/decided differently$/)).toBeNull();
  });

  it("says when the shadow report can't be read (#525)", async () => {
    serve(shadowed());
    server.use(
      http.get('/api/v1/typology-drafts/:id/shadow-report', ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No such draft.', request.url),
      ),
    );
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    const section = await screen.findByRole('region', { name: 'Shadow and promotion' });
    expect(await within(section).findByRole('alert')).toHaveTextContent(
      'Could not load the shadow report',
    );
  });

  it('reads no shadow report for a draft never in shadow (#525)', async () => {
    serve();
    let asked = 0;
    server.use(
      http.get('/api/v1/typology-drafts/:id/shadow-report', () => {
        asked += 1;
        return HttpResponse.json(SHADOW_REPORT);
      }),
    );
    renderApp(`/scout/drafts/${DRAFT_ID}`);
    await screen.findByRole('region', { name: 'Shadow and promotion' });
    expect(screen.queryByRole('group', { name: 'Shadow progress' })).toBeNull();
    expect(asked).toBe(0);
  });
});

describe('the editor helpers', () => {
  it("reads a loss block in either form, leaving out what isn't a cell (#525)", () => {
    expect(
      readLoss({
        GUARDIAN_PAYMENT: {
          RELEASE: [0, 0.95, true], // the YAML triple
          DECLINE: { base_inr: 50, rate: 0.15, vulnerability_scaled: true },
          HOLD: [1, 2], // not a cell
        },
        BROKEN: 'x',
        EMPTY: { RELEASE: null },
      }),
    ).toEqual({
      GUARDIAN_PAYMENT: {
        RELEASE: { base_inr: 0, rate: 0.95, vulnerability_scaled: true },
        DECLINE: { base_inr: 50, rate: 0.15, vulnerability_scaled: true },
      },
    });
    expect(readLoss(null)).toBeNull();
    expect(readSpec({ f3_stages: ['EXECUTION', 'BOGUS'], contexts: 'x' })).toMatchObject({
      f3_stages: ['EXECUTION'],
      contexts: ['OUTBOUND_PAYMENT'],
      loss: null,
    });
  });

  it('normalises weights, and all-zero weights to a uniform row', () => {
    expect(normalise([1, 3])).toEqual([0.25, 0.75]);
    expect(normalise([0, 0])).toEqual([0.5, 0.5]);
    expect(normalise([-1, 2])).toEqual([0, 1]);
  });

  it('reads a stored spec leniently', () => {
    const spec = readSpec({ name: 'X', likelihoods: { A: { probs: [1], ess: 2 }, B: 'junk' } });
    expect(spec.likelihoods).toEqual({ A: { probs: [1], ess: 2 } });
    // Nothing stored: no default here (the server's applies), and no colour nobody picked.
    expect(spec.open_mass_share).toBeNull();
    expect(spec.color).toBeNull();
  });

  it('reads the confidence presets from the KB, Low to High', () => {
    expect(
      confidencePresets({ config: { elicitation: { confidence_ess: { HIGH: 50, LOW: 10 } } } }),
    ).toEqual([
      { label: 'Low', ess: 10 },
      { label: 'High', ess: 50 },
    ]);
    expect(confidencePresets(undefined)).toEqual([]);
  });

  it('tells a new backtest from one of the revision already', () => {
    expect(backtestMessage(true, 'QUEUED')).toMatch(/Backtest started/);
    expect(backtestMessage(false, 'QUEUED')).toMatch(/queued already/);
    expect(backtestMessage(false, 'RUNNING')).toMatch(/being backtested already/);
    expect(backtestMessage(false, 'SUCCEEDED')).toMatch(/report is below/);
    expect(backtestMessage(true, 'FAILED')).toMatch(/Asking again/);
    // A job that ended without replaying wrote no report, and says why.
    expect(backtestMessage(true, 'SUCCEEDED', 'it did not run (no ACTIVE KB version)')).toBe(
      'The backtest ended without a new report: it did not run (no ACTIVE KB version).',
    );
  });

  it('does not claim a report from a reused job before its result is read', () => {
    expect(backtestMessage(false, 'SUCCEEDED', null, false)).toMatch(/Checking whether/);
    expect(backtestMessage(false, 'SUCCEEDED', null, true)).toMatch(/report is below/);
  });

  it('tells a backtest that wrote no report from one that did', () => {
    expect(noReportReason(null)).toBeNull();
    expect(noReportReason({ draft_id: 'd', revision: 2, written: true })).toBeNull();
    // An earlier attempt of this revision wrote it: the report is there.
    expect(
      noReportReason({ draft_id: 'd', revision: 2, written: false, already_backtested: true }),
    ).toBeNull();
    // The guarded write found the draft changed during the replay (#309 review).
    expect(noReportReason({ draft_id: 'd', revision: 2, written: false })).toMatch(
      /draft changed while it replayed/,
    );
    expect(noReportReason({ skipped: 'the draft is at revision 3 now' })).toBe(
      'it did not run (the draft is at revision 3 now)',
    );
  });
});

describe('staleShadowParent (#352)', () => {
  const v = (id: number, status: string, parent_id: number | null) => ({ id, status, parent_id });
  const inShadow = draft({ status: 'IN_SHADOW', shadow_kb_version_id: 7 });

  it('names the parent a shadow was built on once another version is ACTIVE', () => {
    expect(staleShadowParent(inShadow, [v(7, 'SHADOW', 1), v(3, 'ACTIVE', 1)])).toBe(1);
  });

  it('is undefined while the shadow is on ACTIVE, the versions load, or not in shadow', () => {
    expect(staleShadowParent(inShadow, [v(7, 'SHADOW', 3), v(3, 'ACTIVE', 1)])).toBeUndefined();
    expect(staleShadowParent(inShadow, undefined)).toBeUndefined();
    expect(staleShadowParent(inShadow, [v(3, 'ACTIVE', 1)])).toBeUndefined();
    expect(
      staleShadowParent(draft({ status: 'PROMOTED', shadow_kb_version_id: 7 }), [
        v(7, 'RETIRED', 1),
        v(3, 'ACTIVE', 1),
      ]),
    ).toBeUndefined();
  });
});
