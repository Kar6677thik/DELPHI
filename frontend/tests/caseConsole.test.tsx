import { act, screen, waitFor, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import type { CaseDetail, KbVersionView } from '../src/api/types';
import { caseChanges, typologies } from '../src/routes/DispositionPanel';
import { FakeEventSource } from './fakeEventSource';
import {
  MOCK_KB_CONTENT,
  mockCaseDetail,
  mockEvidence,
  problem,
  setMockSession,
} from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

const CASE_ID = '01930000-0000-7000-8000-000000000001';
const CASE_URL = `/api/v1/cases/${CASE_ID}`;

const KB: KbVersionView = {
  id: 1,
  status: 'ACTIVE',
  parent_id: null,
  content_sha256: 'abc',
  change_summary: 'KB v1',
  created_by: null,
  created_at: '2026-11-01T00:00:00Z',
  activated_at: '2026-11-01T00:00:00Z',
  approved_by: null,
  retired_at: null,
  rollback_reason: null,
  content: MOCK_KB_CONTENT,
};

function serve(detail: CaseDetail | (() => CaseDetail)) {
  server.use(
    http.get('/api/v1/kb/versions/1', () => HttpResponse.json(KB)),
    http.get(CASE_URL, () => {
      const body = typeof detail === 'function' ? detail() : detail;
      return HttpResponse.json(body, { headers: { ETag: `"${String(body.version)}"` } });
    }),
  );
}

async function openConsole(user = 'investigator') {
  setMockSession(user);
  const app = renderApp(`/cases/${CASE_ID}`);
  expect(await screen.findByRole('heading', { name: 'Navigator console' })).toBeInTheDocument();
  await screen.findByRole('heading', { name: 'Hypotheses and recommendation' });
  return app;
}

describe('Navigator console (docs/09 §2)', () => {
  it('shows a loading state, then the case (docs/18 §4)', async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get('/api/v1/kb/versions/1', () => HttpResponse.json(KB)),
      http.get(CASE_URL, async () => {
        await gate;
        return HttpResponse.json(mockCaseDetail(), { headers: { ETag: '"1"' } });
      }),
    );
    setMockSession('viewer');
    renderApp(`/cases/${CASE_ID}`);
    expect(await screen.findByText('Loading the case…')).toBeInTheDocument();
    release();
    expect(
      await screen.findByRole('heading', { name: 'Hypotheses and recommendation' }),
    ).toBeInTheDocument();
    expect(screen.queryByText('Loading the case…')).not.toBeInTheDocument();
  });

  it('shows the problem when the case cannot load (docs/18 §4)', async () => {
    server.use(
      http.get(CASE_URL, ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No case with that id.', request.url),
      ),
    );
    setMockSession('viewer');
    renderApp(`/cases/${CASE_ID}`);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Could not load the case');
    expect(alert).toHaveTextContent('NOT_FOUND');
  });

  it('shows a disposed case as decided, with nothing left to fetch', async () => {
    serve(
      mockCaseDetail({
        status: 'DISPOSED',
        disposition: 'CONFIRM_FRAUD',
        evidence_sufficient: true,
        next_best_evidence: [],
      }),
    );
    await openConsole();
    const taken = await screen.findByRole('row', { current: true });
    expect(taken).toHaveTextContent('Confirm fraud(decision taken)');
    expect(screen.queryByText(/Evidence sufficient/)).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Next best evidence' })).not.toBeInTheDocument();
  });

  it('shows the "evidence sufficient" banner when the planner says STOP (FR-NAV-03)', async () => {
    serve(mockCaseDetail({ evidence_sufficient: true }));
    await openConsole();
    const banner = (await screen.findByText(/Evidence sufficient/)).closest('[role="status"]');
    expect(banner).toHaveTextContent(
      'Evidence sufficient — recommend Confirm fraud (expected loss ₹12,000.00)',
    );
    // Fetching more is still allowed.
    expect(screen.getByRole('button', { name: 'Fetch' })).toBeEnabled();
  });

  it('has no banner while more evidence is worth fetching', async () => {
    serve(mockCaseDetail());
    await openConsole();
    await screen.findByRole('heading', { name: 'Next best evidence' });
    expect(screen.queryByText(/Evidence sufficient/)).not.toBeInTheDocument();
  });

  it('ranks the next best evidence with the protocol row pinned and badged', async () => {
    serve(mockCaseDetail());
    await openConsole();
    const table = within(await screen.findByRole('table', { name: /Evidence to fetch next/ }));
    const rows = table.getAllByRole('row').slice(1);
    expect(rows[0]).toHaveTextContent('Customer outreach call');
    expect(rows[0]).toHaveTextContent('Protocol');
    expect(rows[0]).toHaveTextContent('42.5% of remaining uncertainty');
    expect(rows[0]).toHaveTextContent('₹2,500.00');
    expect(rows[1]).toHaveTextContent('Pass through dwell');
    expect(rows[1]).not.toHaveTextContent('Protocol');
  });

  it('shows write controls disabled to a viewer (docs/18 §3 RoleGate)', async () => {
    serve(mockCaseDetail());
    await openConsole('viewer');
    expect(await screen.findByRole('button', { name: 'Fetch' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Record call' })).toBeDisabled();
    expect(screen.getByText('Only investigators decide cases.')).toBeInTheDocument();
    expect(screen.queryByRole('form', { name: 'Decide the case' })).not.toBeInTheDocument();
  });

  it('fetches evidence with an idempotency key and shows its card', async () => {
    const sent: { body?: unknown; key?: string | null } = {};
    serve(mockCaseDetail());
    server.use(
      http.post(`${CASE_URL}/evidence-requests`, async ({ request }) => {
        sent.body = await request.json();
        sent.key = request.headers.get('Idempotency-Key');
        const after = mockCaseDetail({
          version: 2,
          evidence_records: [mockEvidence({ source_key: 'PASS_THROUGH_DWELL' })],
        });
        return HttpResponse.json(after, { headers: { ETag: '"2"' } });
      }),
    );
    const { user } = await openConsole();
    await user.click(await screen.findByRole('button', { name: 'Fetch' }));
    expect(await screen.findByRole('article', { name: /Pass through dwell/ })).toBeInTheDocument();
    expect(sent).toMatchObject({
      body: { source_key: 'PASS_THROUGH_DWELL', refresh: false, simulate: false },
    });
    expect(sent.key).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('records an outreach call with its outcome and note (docs/09 §3)', async () => {
    let body: unknown = null;
    serve(mockCaseDetail());
    server.use(
      http.post(`${CASE_URL}/evidence-requests`, async ({ request }) => {
        body = await request.json();
        return HttpResponse.json(mockCaseDetail({ version: 2 }), { headers: { ETag: '"2"' } });
      }),
    );
    const { user } = await openConsole();
    await user.click(await screen.findByRole('button', { name: 'Record call' }));
    const form = within(screen.getByRole('form', { name: 'Record the outreach call' }));
    expect(form.getByRole('button', { name: 'Record' })).toBeDisabled();
    await user.click(form.getByRole('radio', { name: 'Confirms coercion' }));
    await user.type(form.getByRole('textbox', { name: 'Note' }), 'Caller on the line');
    await user.click(form.getByRole('button', { name: 'Record' }));
    await screen.findByRole('button', { name: 'Record call' });
    expect(
      screen.queryByRole('form', { name: 'Record the outreach call' }),
    ).not.toBeInTheDocument();
    expect(body).toEqual({
      source_key: 'CUSTOMER_OUTREACH_CALL',
      outcome: 'CONFIRMS_COERCION',
      note: 'Caller on the line',
      refresh: false,
      simulate: false,
    });
  });

  it('says what would change its mind (docs/06 §12)', async () => {
    serve(
      mockCaseDetail({
        what_would_change_my_mind: {
          source_key: 'CUSTOMER_OUTREACH_CALL',
          outcome: 'CONFIRMS_GENUINE_PURPOSE',
          probability: 0.12,
          new_decision: 'RELEASE',
          risk_change_paise: -500_000,
        },
      }),
    );
    await openConsole();
    const section = await screen.findByRole('region', { name: 'What would change my mind' });
    expect(section).toHaveTextContent(
      'If Customer outreach call came back Confirms genuine purpose (chance 12%), the recommendation would become Release',
    );
  });

  it('refreshes the case when its narrative is written (SSE evidence.narrative_ready)', async () => {
    let calls = 0;
    const record = mockEvidence();
    serve(() => {
      calls += 1;
      return mockCaseDetail({
        evidence_records: [{ ...record, narrative: calls === 1 ? null : record.narrative }],
      });
    });
    await openConsole();
    expect(await screen.findByText('The summary is being written…')).toBeInTheDocument();
    act(() => {
      FakeEventSource.latest().emit('evidence.narrative_ready', '9');
    });
    expect(await screen.findByText('Template summary')).toBeInTheDocument();
  });
});

describe('disposition (docs/09 §2 item 6, docs/05 §4)', () => {
  it('sends the decision with If-Match and shows the disposed case', async () => {
    const sent: { body?: unknown; ifMatch?: string | null } = {};
    serve(mockCaseDetail({ version: 3 }));
    server.use(
      http.post(`${CASE_URL}/disposition`, async ({ request }) => {
        sent.body = await request.json();
        sent.ifMatch = request.headers.get('If-Match');
        return HttpResponse.json(
          mockCaseDetail({
            version: 4,
            status: 'DISPOSED',
            disposition: 'CONFIRM_FRAUD',
            disposition_typology: 'APP_DIGITAL_ARREST',
            disposition_confidence: 4,
          }),
          { headers: { ETag: '"4"' } },
        );
      }),
    );
    const { user } = await openConsole();
    const form = within(await screen.findByRole('form', { name: 'Decide the case' }));
    await user.click(form.getByRole('radio', { name: /Confirm fraud/ }));
    await user.selectOptions(
      form.getByRole('combobox', { name: /Typology/ }),
      'APP_DIGITAL_ARREST',
    );
    await user.selectOptions(form.getByRole('combobox', { name: /Confidence/ }), '4');
    await user.click(form.getByRole('button', { name: 'Decide' }));
    expect(
      await screen.findByText('Confirm fraud (Coerced victim — digital arrest), confidence 4/5'),
    ).toBeInTheDocument();
    expect(sent).toEqual({
      ifMatch: '"3"',
      body: {
        decision: 'CONFIRM_FRAUD',
        typology: 'APP_DIGITAL_ARREST',
        confidence: 4,
        note: null,
        override_rationale: null,
      },
    });
  });

  it('needs a rationale of 20 characters to override the recommendation', async () => {
    let posted = false;
    serve(mockCaseDetail());
    server.use(
      http.post(`${CASE_URL}/disposition`, () => {
        posted = true;
        return HttpResponse.json(mockCaseDetail());
      }),
    );
    const { user } = await openConsole();
    const form = within(await screen.findByRole('form', { name: 'Decide the case' }));
    await user.click(form.getByRole('radio', { name: 'Release' }));
    await user.selectOptions(form.getByRole('combobox', { name: /Confidence/ }), '2');
    await user.type(form.getByRole('textbox', { name: /Override rationale/ }), 'too short');
    await user.click(form.getByRole('button', { name: 'Decide' }));
    expect(
      await form.findByText('An override needs a rationale of at least 20 characters.'),
    ).toBeInTheDocument();
    expect(posted).toBe(false);
  });

  it('on a 412 says the case changed, with what changed, and reloads (FR-UI-04)', async () => {
    let version = 1;
    serve(() =>
      version === 1
        ? mockCaseDetail({ version: 1 })
        : mockCaseDetail({
            version: 2,
            recommended_decision: 'RELEASE',
            evidence_records: [mockEvidence()],
          }),
    );
    server.use(
      http.post(`${CASE_URL}/disposition`, ({ request }) => {
        version = 2; // someone else fetched evidence meanwhile
        return problem(
          412,
          'Precondition Failed',
          'VERSION_CONFLICT',
          'The case changed since you read it.',
          request.url,
        );
      }),
    );
    const { user } = await openConsole();
    const form = within(await screen.findByRole('form', { name: 'Decide the case' }));
    await user.click(form.getByRole('radio', { name: /Confirm fraud/ }));
    await user.selectOptions(form.getByRole('combobox', { name: /Typology/ }), 'MULE');
    await user.selectOptions(form.getByRole('combobox', { name: /Confidence/ }), '3');
    await user.click(form.getByRole('button', { name: 'Decide' }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('This case changed — reload');
    expect(await within(alert).findByText('Recommendation: Confirm fraud → Release')).toBeVisible();
    expect(within(alert).getByText('Evidence records: 0 → 1')).toBeVisible();
    expect(form.getByRole('button', { name: 'Decide' })).toBeDisabled();

    await user.click(within(alert).getByRole('button', { name: 'Reload' }));
    expect(screen.queryByText('This case changed — reload')).not.toBeInTheDocument();
    expect(form.getByRole('button', { name: 'Decide' })).toBeEnabled();
  });
});

describe('disposition helpers', () => {
  it('offers the fraud hypotheses, most likely first, then FRAUD_OTHER', () => {
    expect(typologies(mockCaseDetail())).toEqual(['APP_DIGITAL_ARREST', 'MULE', 'FRAUD_OTHER']);
  });

  it('lists nothing when nothing a reader sees changed', () => {
    const detail = mockCaseDetail();
    expect(caseChanges(detail, { ...detail, version: 9 })).toEqual([]);
  });
});

describe('view events (docs/09 §5, #264)', () => {
  it('sends what the investigator viewed when they leave the console', async () => {
    Element.prototype.scrollIntoView = () => undefined; // jsdom has no layout
    // The previous test's console sends its last batch a tick after it unmounts: let it go first.
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    const batches: { type: string; payload?: { evidence_record_id: string } }[][] = [];
    const record = mockEvidence();
    serve(
      mockCaseDetail({
        evidence_records: [record],
        what_would_change_my_mind: {
          source_key: 'CUSTOMER_OUTREACH_CALL',
          outcome: 'CONFIRMS_GENUINE_PURPOSE',
          probability: 0.12,
          new_decision: 'RELEASE',
          risk_change_paise: -500_000,
        },
      }),
    );
    server.use(
      http.post(`${CASE_URL}/trace-events`, async ({ request }) => {
        const body = (await request.json()) as { events: (typeof batches)[number] };
        batches.push(body.events);
        return HttpResponse.json({ recorded: body.events.length });
      }),
      http.get('/api/v1/cases', () => HttpResponse.json({ items: [], next_cursor: null })),
    );
    const { user, router } = await openConsole('viewer');
    await user.click(await screen.findByRole('button', { name: 'Show the facts: Inbound fan in' }));
    expect(batches).toEqual([]); // batched: nothing sent yet
    await act(async () => {
      await router.navigate('/cases'); // leaving the console sends the batch
    });
    await waitFor(() => {
      expect(batches).toHaveLength(1);
    });
    const [events] = batches;
    const types = events?.map((e) => e.type) ?? [];
    // The views as the page shows (React runs children's effects first), then the click.
    expect(types.slice(0, 3).sort()).toEqual(['CASE_VIEWED', 'EVIDENCE_VIEWED', 'WCMM_VIEWED']);
    expect(types[3]).toBe('NARRATIVE_EXPANDED');
    expect(events?.find((e) => e.type === 'NARRATIVE_EXPANDED')?.payload).toEqual({
      evidence_record_id: record.id,
    });
  });
});

describe('Start chase (docs/10 §1 "Manual", #519)', () => {
  const RELEASED: Partial<CaseDetail> = {
    status: 'DISPOSED',
    disposition: 'RELEASE',
    next_best_evidence: [],
  };
  const OP = '01930000-0000-7000-8000-0000000000c1';

  it('starts a chase from a released case whose payment executed, and opens it', async () => {
    serve(mockCaseDetail({ ...RELEASED, subject_payment_status: 'EXECUTED' }));
    const sent: { body: unknown; key: string | null }[] = [];
    server.use(
      http.post('/api/v1/chase/operations', async ({ request }) => {
        sent.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') });
        return HttpResponse.json({ id: OP }, { status: 201 });
      }),
      http.get(`/api/v1/chase/operations/${OP}`, () => new HttpResponse(null, { status: 404 })),
    );
    const { router, user } = await openConsole();
    await user.click(await screen.findByRole('button', { name: 'Start chase' }));
    expect(sent).toEqual([]); // nothing is sent before the confirmation
    const confirm = screen.getByRole('group', { name: 'Confirm the start' });
    await user.click(within(confirm).getByRole('button', { name: 'Yes, start it' }));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe(`/chase/${OP}`);
    });
    expect(sent).toHaveLength(1);
    expect(sent[0]?.body).toEqual({ case_id: CASE_ID });
    expect(sent[0]?.key).toBeTruthy();
  });

  const NONE: [string, Partial<CaseDetail>, string][] = [
    [
      'a confirmed case (its payment was cancelled)',
      { status: 'DISPOSED', disposition: 'CONFIRM_FRAUD', subject_payment_status: 'CANCELLED' },
      'investigator',
    ],
    [
      'a released case whose payment has not executed',
      { ...RELEASED, subject_payment_status: 'RELEASED' },
      'investigator',
    ],
    ['an open case', { subject_payment_status: 'HELD' }, 'investigator'],
    ['a user without chase:write', { ...RELEASED, subject_payment_status: 'EXECUTED' }, 'viewer'],
  ];

  it.each(NONE)('offers no start for %s', async (_what, overrides, who) => {
    serve(mockCaseDetail({ next_best_evidence: [], ...overrides }));
    await openConsole(who);
    expect(screen.queryByRole('button', { name: 'Start chase' })).not.toBeInTheDocument();
  });

  it.each([
    ['a lost answer', () => HttpResponse.error()],
    ['a server error', () => new HttpResponse(null, { status: 503 })],
  ])('retries a start after %s with the same key, so it starts one chase', async (_what, fail) => {
    serve(mockCaseDetail({ ...RELEASED, subject_payment_status: 'EXECUTED' }));
    const keys: (string | null)[] = [];
    server.use(
      http.post('/api/v1/chase/operations', ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        // The first start may have gone through on the server; its answer never arrived.
        return keys.length === 1 ? fail() : HttpResponse.json({ id: OP }, { status: 201 });
      }),
      http.get(`/api/v1/chase/operations/${OP}`, () => new HttpResponse(null, { status: 404 })),
    );
    const { router, user } = await openConsole();
    await user.click(await screen.findByRole('button', { name: 'Start chase' }));
    await user.click(screen.getByRole('button', { name: 'Yes, start it' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not start the chase');
    // Still confirming the same start: the retry is that request again.
    const confirm = screen.getByRole('group', { name: 'Confirm the start' });
    await user.click(within(confirm).getByRole('button', { name: 'Yes, start it' }));
    await waitFor(() => {
      expect(router.state.location.pathname).toBe(`/chase/${OP}`);
    });
    expect(keys).toHaveLength(2);
    expect(keys[1]).toBe(keys[0]);
  });

  it('shows a refusal and reads the case again', async () => {
    let reads = 0;
    const keys: (string | null)[] = [];
    serve(() => {
      reads += 1;
      return mockCaseDetail({ ...RELEASED, subject_payment_status: 'EXECUTED' });
    });
    server.use(
      http.post('/api/v1/chase/operations', ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'Case cannot start a chase: only a disposed RELEASE case whose payment was executed can.',
          request.url,
        );
      }),
    );
    const { user } = await openConsole();
    const before = reads;
    await user.click(await screen.findByRole('button', { name: 'Start chase' }));
    await user.click(screen.getByRole('button', { name: 'Yes, start it' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Could not start the chase');
    expect(alert).toHaveTextContent('only a disposed RELEASE case');
    await waitFor(() => {
      expect(reads).toBeGreaterThan(before);
    });
    // A refusal is an answer: starting again is a new request, with a new key.
    await user.click(screen.getByRole('button', { name: 'Start chase' }));
    await user.click(screen.getByRole('button', { name: 'Yes, start it' }));
    await waitFor(() => {
      expect(keys).toHaveLength(2);
    });
    expect(keys[1]).not.toBe(keys[0]);
  });
});
