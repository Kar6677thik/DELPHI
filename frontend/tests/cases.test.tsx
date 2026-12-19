import { act, screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import { expectedLoss, slaLabel, summary } from '../src/routes/CasesPage';
import { FakeEventSource } from './fakeEventSource';
import {
  MOCK_KB_CONTENT,
  mockCase,
  mockCaseDetail,
  problem,
  setMockSession,
} from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

describe('case queue', () => {
  it('lists the cases with their SLA, protocol and amount', async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/cases', () =>
        HttpResponse.json({
          items: [
            mockCase({ sla_breached: true }),
            mockCase({
              id: '01930000-0000-7000-8000-000000000002',
              protocol: 'STANDARD',
              leading_hypothesis: 'ATO',
              leading_hypothesis_name: 'Account takeover',
              amount_at_stake_paise: 1_250_000,
              sla_due_at: '2099-01-01T00:00:00Z',
            }),
          ],
          next_cursor: null,
        }),
      ),
    );
    renderApp('/cases');
    expect(await screen.findByRole('heading', { name: 'Case queue' })).toBeInTheDocument();
    const rows = within(await screen.findByRole('table'))
      .getAllByRole('row')
      .slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent('SLA breached');
    expect(rows[0]).toHaveTextContent('Coercion');
    expect(rows[0]).toHaveTextContent('Coerced victim — digital arrest');
    expect(rows[0]).toHaveTextContent('₹4,80,000.00');
    expect(within(rows[0] as HTMLElement).getByRole('link')).toHaveAttribute(
      'href',
      '/cases/01930000-0000-7000-8000-000000000001',
    );
    expect(rows[1]).toHaveTextContent('Standard');
    expect(rows[1]).toHaveTextContent('Account takeover');
    expect(rows[1]).toHaveTextContent('₹12,500.00');
  });

  it('says when there are no cases', async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/cases', () => HttpResponse.json({ items: [], next_cursor: null })),
    );
    renderApp('/cases');
    expect(await screen.findByText('No cases yet. Guardian holds open them.')).toBeInTheDocument();
  });

  it('shows the problem when the queue cannot load', async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/cases', ({ request }) =>
        problem(
          422,
          'Unprocessable Content',
          'VALIDATION_FAILED',
          'The cursor is not valid.',
          request.url,
        ),
      ),
    );
    renderApp('/cases');
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Could not load the cases');
    expect(alert).toHaveTextContent('VALIDATION_FAILED');
  });
});

describe('queue order (docs/18 §2)', () => {
  it('re-sorts on request, soonest SLA first by default', async () => {
    setMockSession('viewer');
    const sorts: (string | null)[] = [];
    server.use(
      http.get('/api/v1/cases', ({ request }) => {
        sorts.push(new URL(request.url).searchParams.get('sort'));
        return HttpResponse.json({ items: [mockCase()], next_cursor: null });
      }),
    );
    const { user } = renderApp('/cases');
    expect(
      await screen.findByRole('table', { name: 'Cases, soonest SLA first' }),
    ).toBeInTheDocument();
    await user.selectOptions(
      screen.getByRole('combobox', { name: 'Order' }),
      'Highest expected loss',
    );
    expect(
      await screen.findByRole('table', { name: 'Cases, highest expected loss first' }),
    ).toBeInTheDocument();
    await user.selectOptions(screen.getByRole('combobox', { name: 'Order' }), 'Newest');
    expect(await screen.findByRole('table', { name: 'Cases, newest first' })).toBeInTheDocument();
    expect(sorts).toEqual(['sla_due_at', 'expected_loss', 'opened_at']);
  });
});

describe('opening an account review by hand (docs/09 §1, #518)', () => {
  const ACCOUNT = '01930000-0000-7000-8000-00000000acc1';

  it('opens the review and goes to its console', async () => {
    setMockSession('investigator');
    const opened = mockCaseDetail({
      id: '01930000-0000-7000-8000-00000000ca5e',
      type: 'ACCOUNT_REVIEW',
    });
    const sent: { body: unknown; key: string | null }[] = [];
    server.use(
      http.post('/api/v1/cases', async ({ request }) => {
        sent.push({ body: await request.json(), key: request.headers.get('Idempotency-Key') });
        if (sent.length === 1) return HttpResponse.error(); // an answer lost on the way
        return HttpResponse.json(opened, { status: 201, headers: { ETag: '"1"' } });
      }),
      http.get(`/api/v1/cases/${opened.id}`, () =>
        HttpResponse.json(opened, { headers: { ETag: '"1"' } }),
      ),
      http.get('/api/v1/kb/versions/1', () => HttpResponse.json({ content: MOCK_KB_CONTENT })),
    );
    const { user, router } = renderApp('/cases');
    await user.click(await screen.findByRole('button', { name: 'Open an account review' }));
    const form = within(screen.getByRole('form', { name: 'Open an account review' }));
    const submit = form.getByRole('button', { name: 'Open the review' });
    const account = form.getByLabelText(/Account id/);
    await user.type(account, ACCOUNT.slice(0, 8));
    await user.type(form.getByLabelText('Why does it need a review?'), ' Many new payers. ');
    expect(form.getByText(/not a whole account id/)).toBeVisible();
    expect(submit).toBeDisabled();
    await user.clear(account);
    await user.type(account, ` ${ACCOUNT}`);
    await user.click(submit);
    expect(await form.findByText('Could not open the review')).toBeVisible();
    await user.type(form.getByLabelText('Why does it need a review?'), ' ');
    await user.click(submit); // a retry: the same request once trimmed, so the same key
    expect(
      await screen.findByRole('heading', { name: 'Navigator console' }, { timeout: 5_000 }),
    ).toBeVisible();
    expect(router.state.location.pathname).toBe(`/cases/${opened.id}`);
    expect(sent).toHaveLength(2);
    expect(sent[0]?.body).toEqual({ account_id: ACCOUNT, reason: 'Many new payers.' });
    expect(sent[1]).toEqual(sent[0]);
  });

  it('shows why a review was refused, and keeps what was typed', async () => {
    setMockSession('investigator');
    server.use(
      http.post('/api/v1/cases', ({ request }) =>
        problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'This account already has an open review.',
          request.url,
        ),
      ),
    );
    const { user } = renderApp('/cases');
    await user.click(await screen.findByRole('button', { name: 'Open an account review' }));
    await user.type(screen.getByLabelText(/Account id/), ACCOUNT);
    await user.type(screen.getByLabelText('Why does it need a review?'), 'Many new payers.');
    await user.click(screen.getByRole('button', { name: 'Open the review' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('already has an open review');
    expect(screen.getByLabelText(/Account id/)).toHaveValue(ACCOUNT);
    await user.type(screen.getByLabelText(/Account id/), '{Backspace}2');
    expect(screen.queryByRole('alert')).toBeNull(); // it was about the account before
  });

  it('is not offered without case:write', async () => {
    setMockSession('viewer');
    renderApp('/cases');
    expect(await screen.findByRole('table')).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Open an account review' })).toBeNull();
  });
});

describe('past SLA only (docs/16, #529)', () => {
  it('asks the server for the breached cases, and for all of them again', async () => {
    setMockSession('viewer');
    const filters: (string | null)[] = [];
    server.use(
      http.get('/api/v1/cases', ({ request }) => {
        const filter = new URL(request.url).searchParams.get('sla_breached');
        filters.push(filter);
        const items = filter === 'true' ? [] : [mockCase()];
        return HttpResponse.json({ items, next_cursor: null });
      }),
    );
    const { user } = renderApp('/cases');
    expect(await screen.findByRole('table')).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: 'Past SLA only' }));
    expect(await screen.findByText('No case is past its SLA.')).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: 'Past SLA only' }));
    expect(await screen.findByRole('table')).toBeInTheDocument();
    expect(filters.slice(0, 2)).toEqual([null, 'true']);
  });
});

describe('expected loss (docs/18 §2, #208)', () => {
  it("shows an open case's stored recommendation's expected loss", async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/cases', () =>
        HttpResponse.json({
          items: [
            mockCase({
              recommended_decision: 'CONFIRM_FRAUD',
              risk_by_decision: { CONFIRM_FRAUD: 1_200_000.4, RELEASE: 30_000_000 },
            }),
            mockCase({ id: '01930000-0000-7000-8000-000000000002' }),
          ],
          next_cursor: null,
        }),
      ),
    );
    renderApp('/cases');
    const rows = within(await screen.findByRole('table')).getAllByRole('row');
    expect(rows[0]).toHaveTextContent('Expected loss');
    expect(rows[1]).toHaveTextContent('₹12,000.00');
    expect(rows[2]).toHaveTextContent('—'); // a row without a recommendation
  });

  it('reads the loss of the recommended decision, and nothing else', () => {
    expect(expectedLoss(mockCase())).toBeNull();
    expect(
      expectedLoss(
        mockCase({ recommended_decision: 'RELEASE', risk_by_decision: { RELEASE: 7.6 } }),
      ),
    ).toBe(8);
    expect(
      expectedLoss(
        mockCase({ recommended_decision: 'RELEASE', risk_by_decision: { CONFIRM_FRAUD: 5 } }),
      ),
    ).toBeNull();
    expect(
      expectedLoss(
        mockCase({ recommended_decision: 'RELEASE', risk_by_decision: { RELEASE: 'x' } }),
      ),
    ).toBeNull();
  });
});

describe('slaLabel', () => {
  const now = Date.parse('2026-11-14T10:00:00Z');

  it('counts down in minutes, then hours, rounding up', () => {
    expect(slaLabel(mockCase({ sla_due_at: '2026-11-14T10:25:00Z' }), now)).toBe('Due in 25 min');
    expect(slaLabel(mockCase({ sla_due_at: '2026-11-14T10:24:20Z' }), now)).toBe('Due in 25 min');
    expect(slaLabel(mockCase({ sla_due_at: '2026-11-14T13:10:00Z' }), now)).toBe(
      'Due in 3 h 10 min',
    );
    expect(slaLabel(mockCase({ sla_due_at: '2026-11-14T14:00:00Z' }), now)).toBe('Due in 4 h');
  });

  it('takes the breach from the server, never from the browser clock', () => {
    // 20 s left by the browser clock: still counting, not breached early.
    expect(slaLabel(mockCase({ sla_due_at: '2026-11-14T10:00:20Z' }), now)).toBe('Due in 1 min');
    // The server says breached (DEMO time): believe it.
    expect(
      slaLabel(mockCase({ sla_breached: true, sla_due_at: '2099-01-01T00:00:00Z' }), now),
    ).toBe('SLA breached');
    expect(slaLabel(mockCase({ status: 'DISPOSED' }), now)).toBe('Disposed');
  });
});

describe('live updates', () => {
  it('re-fetches the queue when a case opens (docs/18 §1)', async () => {
    setMockSession('viewer');
    let calls = 0;
    server.use(
      http.get('/api/v1/cases', () => {
        calls += 1;
        return HttpResponse.json({
          items: calls === 1 ? [] : [mockCase()],
          next_cursor: null,
        });
      }),
    );
    renderApp('/cases');
    expect(await screen.findByText('No cases yet. Guardian holds open them.')).toBeInTheDocument();
    act(() => {
      FakeEventSource.latest().emit('case.opened', '7');
    });
    expect(await screen.findByText('Coerced victim — digital arrest')).toBeInTheDocument();
    expect(calls).toBe(2);
  });
});

describe('queue summary', () => {
  it('counts the open cases and those past their SLA', () => {
    const late = mockCase({ id: '01930000-0000-7000-8000-0000000000c2', sla_breached: true });
    expect(summary([mockCase()], false)).toBe('1 open case, none past SLA.');
    expect(summary([mockCase(), late], false)).toBe('2 open cases, 1 past their SLA.');
  });

  it('says it shows only the first page when more cases follow', () => {
    expect(summary([mockCase()], true)).toBe('Showing the first 1 cases.');
    const late = mockCase({ id: '01930000-0000-7000-8000-0000000000c3', sla_breached: true });
    expect(summary([mockCase(), late], true)).toBe('Showing the first 2 cases; 1 past their SLA.');
  });

  it('shows the first-page wording on the queue when the server has more', async () => {
    setMockSession('viewer');
    server.use(
      http.get('/api/v1/cases', () =>
        HttpResponse.json({ items: [mockCase()], next_cursor: 'next-page' }),
      ),
    );
    renderApp('/cases');
    expect(await screen.findByText('Showing the first 1 cases.')).toBeVisible();
    expect(screen.queryByText(/none past SLA/)).not.toBeInTheDocument();
  });
});
