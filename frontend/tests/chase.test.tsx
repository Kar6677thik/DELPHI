import { render, screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';

import type {
  ChaseCandidate,
  ChaseGraph,
  ChaseGraphEdge,
  ChaseLien,
  ChaseView,
} from '../src/api/chase';
import {
  ChaseGraph as ChaseGraphView,
  OUT,
  flowText,
  layoutGraph,
  muleFill,
  onwardTransfers,
} from '../src/components/ChaseGraph';
import {
  candidateStatus,
  defaultSelection,
  goldenHourLabel,
  maskAccount,
  recoveredPaise,
  sameCandidates,
} from '../src/routes/ChasePage';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

const OP = '01930000-0000-7000-8000-00000000c001';
const URL = `/api/v1/chase/operations/${OP}`;
const MULE = '01930000-0000-7000-8000-00000000a111';
const SHOP = '01930000-0000-7000-8000-00000000b222';

function candidate(overrides: Partial<ChaseCandidate>): ChaseCandidate {
  return {
    id: '01930000-0000-7000-8000-00000000d001',
    account_id: MULE,
    bank_code: 'DLPH',
    hop: 1,
    taint_paise: 8_000_000,
    balance_paise: 8_000_000,
    p_present: 0.95,
    p_mule: 0.9,
    erv_paise: 7_077_147,
    wrongful_cost_paise: 66_000,
    net_paise: 7_011_147,
    rank: 1,
    recommended: true,
    ...overrides,
  };
}

const RECOMMENDED = candidate({});
const NOT_RECOMMENDED = candidate({
  id: '01930000-0000-7000-8000-00000000d002',
  account_id: SHOP,
  hop: 2,
  taint_paise: 100_000,
  balance_paise: 9_000_000,
  p_present: 0.98,
  p_mule: 0.02,
  erv_paise: 30_000,
  wrongful_cost_paise: 491_960,
  net_paise: -461_960,
  rank: 2,
  recommended: false,
});

function lien(overrides: Partial<ChaseLien> = {}): ChaseLien {
  return {
    id: '01930000-0000-7000-8000-00000000e001',
    candidate_id: RECOMMENDED.id,
    account_id: MULE,
    bank_code: 'DLPH',
    amount_paise: 8_000_000,
    status: 'PLACED',
    recorded_reasons: 'Traced ₹80,000.00 of reported fraud.',
    evidence_refs: [],
    approved_by: '00000000-0000-4000-8000-000000000002',
    approved_at: '2026-11-14T10:05:00Z',
    placed_at: '2026-11-14T10:05:00Z',
    review_due_at: null,
    released_at: null,
    release_reason: null,
    ...overrides,
  };
}

const VICTIM = '01930000-0000-7000-8000-00000000f000';
const CASH = '01930000-0000-7000-8000-00000000c333';

/** The victim paid the mule (reported); the mule sent some on to the shop and cashed some out. */
const GRAPH: ChaseGraph = {
  nodes: [
    {
      account_id: VICTIM,
      bank_code: 'DLPH',
      internal: true,
      hop: 0,
      taint_now_paise: 0,
      p_mule: null,
    },
    {
      account_id: MULE,
      bank_code: 'DLPH',
      internal: true,
      hop: 1,
      taint_now_paise: 8_000_000,
      p_mule: 0.9,
    },
    {
      account_id: SHOP,
      bank_code: 'XBK1',
      internal: false,
      hop: 2,
      taint_now_paise: 100_000,
      p_mule: 0.02,
    },
  ],
  edges: [
    {
      payment_id: '01930000-0000-7000-8000-0000000000aa',
      from_account_id: VICTIM,
      to_account_id: MULE,
      at: '2026-11-14T09:58:00Z',
      taint_paise: 20_000_000,
      in_flight: false,
      reported: true,
    },
    {
      payment_id: '01930000-0000-7000-8000-0000000000ab',
      from_account_id: MULE,
      to_account_id: SHOP,
      at: '2026-11-14T10:01:00Z',
      taint_paise: 100_000,
      in_flight: false,
      reported: false,
    },
    {
      payment_id: '01930000-0000-7000-8000-0000000000ac',
      from_account_id: MULE,
      to_account_id: null,
      at: '2026-11-14T10:02:00Z',
      taint_paise: 4_000_000,
      in_flight: false,
      reported: false,
    },
    {
      payment_id: '01930000-0000-7000-8000-0000000000ad',
      from_account_id: MULE,
      to_account_id: null,
      at: '2026-11-14T10:03:00Z',
      taint_paise: 2_000_000,
      in_flight: true,
      reported: false,
    },
  ],
};

function chase(overrides: Partial<ChaseView> = {}): ChaseView {
  return {
    id: OP,
    complaint_id: null,
    source_payment_ids: ['01930000-0000-7000-8000-0000000000aa'],
    status: 'OPEN',
    reported_at: '2026-11-14T10:00:00Z',
    reported_loss_paise: 20_000_000,
    // Far ahead, so the timer is running whenever the test runs.
    golden_hour_ends_at: '2999-01-01T00:00:00Z',
    last_traced_at: '2026-11-14T10:00:00Z',
    graph: { nodes: [], edges: [] },
    candidates: [RECOMMENDED, NOT_RECOMMENDED],
    liens: [],
    tickets: [],
    max_liens_per_round: 10,
    version: 1,
    ...overrides,
  };
}

describe('the Chase screen (docs/10 §7, docs/18 §2)', () => {
  it('shows the candidates ranked, with their scores, to a viewer who cannot approve', async () => {
    setMockSession('viewer');
    server.use(http.get(URL, () => HttpResponse.json(chase())));
    renderApp(`/chase/${OP}`);
    const table = within(await screen.findByRole('table', { name: /Freeze candidates/ }));
    const [, first, second] = table.getAllByRole('row');
    expect(first).toHaveTextContent('••••a111');
    expect(first).toHaveTextContent('₹80,000.00');
    expect(first).toHaveTextContent('0.95');
    expect(first).toHaveTextContent('₹70,771.47');
    expect(first).toHaveTextContent('Recommended');
    expect(second).toHaveTextContent('••••b222');
    expect(second).toHaveTextContent('-₹4,619.60');
    expect(second).toHaveTextContent('Not recommended');
    expect(screen.getByRole('timer')).toHaveTextContent(/min \d\d s left/);
    expect(screen.getByText(/No lien yet/)).toBeVisible();
    // Approving is hidden without `chase:write` (docs/10 §5 step 1).
    expect(screen.queryByRole('button', { name: /Approve selected/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('lets an investigator approve the recommended candidates, selected by default', async () => {
    setMockSession('investigator');
    let sent: { ids: unknown; key: string | null } | null = null;
    let current = chase();
    server.use(
      http.get(URL, () => HttpResponse.json(current)),
      http.post(`${URL}/liens`, async ({ request }) => {
        const body = (await request.json()) as { candidate_ids: unknown };
        sent = { ids: body.candidate_ids, key: request.headers.get('Idempotency-Key') };
        current = chase({ liens: [lien()], version: 2 });
        return HttpResponse.json(current);
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    const approve = await screen.findByRole('button', { name: 'Approve selected (1)' });
    expect(screen.getByRole('checkbox', { name: 'Select account ••••a111' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'Select account ••••b222' })).not.toBeChecked();
    await user.click(approve);

    const liens = within(await screen.findByRole('table', { name: /Liens/ }));
    expect(liens.getByRole('row', { name: /••••a111 DLPH ₹80,000.00 Placed/ })).toBeVisible();
    expect(sent).toMatchObject({ ids: [RECOMMENDED.id] });
    expect((sent as { key: string | null } | null)?.key).toMatch(/^[0-9a-f-]{36}$/);
    // The gauge counts the placed lien; the liened candidate can no longer be selected.
    expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '8000000');
    expect(screen.queryByRole('checkbox', { name: 'Select account ••••a111' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Approve selected (0)' })).toBeDisabled();
  });

  it('sends the investigator’s own selection', async () => {
    setMockSession('investigator');
    let ids: unknown = null;
    server.use(
      http.get(URL, () => HttpResponse.json(chase())),
      http.post(`${URL}/liens`, async ({ request }) => {
        ids = ((await request.json()) as { candidate_ids: unknown }).candidate_ids;
        return HttpResponse.json(chase());
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('checkbox', { name: 'Select account ••••a111' }));
    await user.click(screen.getByRole('checkbox', { name: 'Select account ••••b222' }));
    await user.click(screen.getByRole('button', { name: 'Approve selected (1)' }));
    await screen.findByRole('button', { name: 'Approve selected (1)' });
    expect(ids).toEqual([NOT_RECOMMENDED.id]);
  });

  it('selects no more recommended candidates by default than one approval may take', async () => {
    setMockSession('investigator');
    const many = Array.from({ length: 11 }, (_, i) =>
      candidate({
        id: `01930000-0000-7000-8000-0000000d${String(i).padStart(4, '0')}`,
        account_id: `01930000-0000-7000-8000-00000000a${String(i).padStart(3, '0')}`,
        rank: i + 1,
      }),
    );
    server.use(http.get(URL, () => HttpResponse.json(chase({ candidates: many }))));
    renderApp(`/chase/${OP}`);
    expect(await screen.findByRole('button', { name: 'Approve selected (10)' })).toBeEnabled();
    expect(screen.getByRole('checkbox', { name: 'Select account ••••a010' })).not.toBeChecked();
  });

  it('shows an account the sweep has not scored as not scored, and leaves it unselected', async () => {
    setMockSession('investigator');
    // Ranked and recommended on the fallback score, but stored without a p_mule (docs/10 §4).
    const unscored = candidate({ p_mule: null, recommended: true });
    server.use(
      http.get(URL, () => HttpResponse.json(chase({ candidates: [unscored, NOT_RECOMMENDED] }))),
    );
    renderApp(`/chase/${OP}`);
    const row = await screen.findByRole('row', { name: /••••a111/ });
    expect(within(row).getAllByText('Not scored')).toHaveLength(2); // the score and the status
    expect(within(row).queryByText('Recommended')).toBeNull();
    expect(screen.getByRole('checkbox', { name: 'Select account ••••a111' })).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Approve selected (0)' })).toBeDisabled();
  });

  it('keeps the selection while an approval is in flight', async () => {
    setMockSession('investigator');
    let answer: (() => void) | undefined;
    let placed = false;
    server.use(
      http.get(URL, () =>
        HttpResponse.json(placed ? chase({ liens: [lien()], version: 2 }) : chase()),
      ),
      http.post(
        `${URL}/liens`,
        () =>
          new Promise<Response>((resolve) => {
            answer = () => {
              placed = true;
              resolve(HttpResponse.json(chase({ liens: [lien()], version: 2 })));
            };
          }),
      ),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Approve selected (1)' }));
    expect(await screen.findByRole('button', { name: 'Approving…' })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: 'Select account ••••b222' })).toBeDisabled();
    expect(screen.getByText('Approving the selected liens…')).toHaveAttribute('role', 'status');
    answer?.();
    const liens = within(await screen.findByRole('table', { name: /Liens/ }));
    expect(await liens.findByRole('row', { name: /Placed/ })).toBeVisible();
  });

  it('drops the error of an unanswered approval once the re-read shows it committed', async () => {
    setMockSession('investigator');
    let committed = false;
    server.use(
      http.get(URL, () =>
        HttpResponse.json(committed ? chase({ liens: [lien()], version: 2 }) : chase()),
      ),
      http.post(`${URL}/liens`, () => {
        committed = true; // it commits, but the answer is lost on the way
        return HttpResponse.error();
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Approve selected (1)' }));
    const liens = within(await screen.findByRole('table', { name: /Liens/ }));
    expect(await liens.findByRole('row', { name: /Placed/ })).toBeVisible();
    expect(screen.queryByText('Could not approve the liens')).toBeNull();
  });

  it('lets the investigator choose and approve again after a lost reply that committed', async () => {
    setMockSession('investigator');
    let committed = false;
    const sent: { ids: unknown; key: string | null }[] = [];
    const second = lien({
      id: '01930000-0000-7000-8000-00000000e002',
      candidate_id: NOT_RECOMMENDED.id,
      account_id: SHOP,
    });
    let liens: ChaseLien[] = [];
    server.use(
      http.get(URL, () => HttpResponse.json(chase({ liens, version: liens.length + 1 }))),
      http.post(`${URL}/liens`, async ({ request }) => {
        const body = (await request.json()) as { candidate_ids: unknown };
        sent.push({ ids: body.candidate_ids, key: request.headers.get('Idempotency-Key') });
        if (!committed) {
          committed = true;
          liens = [lien()];
          return HttpResponse.error(); // it commits, but the answer is lost on the way
        }
        liens = [lien(), second];
        return HttpResponse.json(chase({ liens, version: 3 }));
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Approve selected (1)' }));
    const table = within(await screen.findByRole('table', { name: /Liens/ }));
    expect(await table.findByRole('row', { name: /••••a111/ })).toBeVisible();
    // The remaining candidate can be chosen and approved, under a new key.
    const box = screen.getByRole('checkbox', { name: 'Select account ••••b222' });
    await user.click(box);
    expect(box).toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Approve selected (1)' }));
    expect(await table.findByRole('row', { name: /••••b222/ })).toBeVisible();
    expect(sent).toHaveLength(2);
    expect(sent[1]?.ids).toEqual([NOT_RECOMMENDED.id]);
    expect(sent[1]?.key).not.toBe(sent[0]?.key);
  });

  it('keeps the operation on screen when a refresh fails', async () => {
    setMockSession('investigator');
    let fail = false;
    server.use(
      http.get(URL, ({ request }) =>
        fail
          ? problem(503, 'Service Unavailable', 'NOT_INITIALISED', 'Try again.', request.url)
          : HttpResponse.json(chase()),
      ),
    );
    const { queryClient } = renderApp(`/chase/${OP}`);
    await screen.findByRole('button', { name: 'Approve selected (1)' });
    fail = true;
    await queryClient.refetchQueries();
    expect(await screen.findByText('Could not refresh the chase')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Approve selected (1)' })).toBeVisible();
  });

  it('retries an unanswered approval with the same key and candidates', async () => {
    setMockSession('investigator');
    const sent: { ids: unknown; key: string | null }[] = [];
    server.use(
      http.get(URL, () => HttpResponse.json(chase())),
      http.post(`${URL}/liens`, async ({ request }) => {
        const body = (await request.json()) as { candidate_ids: unknown };
        sent.push({ ids: body.candidate_ids, key: request.headers.get('Idempotency-Key') });
        return HttpResponse.error(); // the answer is lost on the way
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Approve selected (1)' }));
    await screen.findByRole('alert');
    await user.click(screen.getByRole('button', { name: 'Approve selected (1)' }));
    await vi.waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    expect(sent[1]).toEqual(sent[0]);
  });

  it('shows the operation as read after the approval, not the approval’s older answer', async () => {
    setMockSession('investigator');
    const acknowledged = chase({
      liens: [lien({ bank_code: 'XBK1', status: 'TICKET_ACKNOWLEDGED', placed_at: null })],
      version: 3,
    });
    let approved = false;
    server.use(
      http.get(URL, () => HttpResponse.json(approved ? acknowledged : chase())),
      http.post(`${URL}/liens`, () => {
        approved = true;
        // The approval's own answer is older than what the next read returns.
        return HttpResponse.json(
          chase({
            liens: [lien({ bank_code: 'XBK1', status: 'TICKET_SENT', placed_at: null })],
            version: 2,
          }),
        );
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Approve selected (1)' }));
    const liens = within(await screen.findByRole('table', { name: /Liens/ }));
    expect(await liens.findByRole('row', { name: /Ticket acknowledged/ })).toBeVisible();
  });

  it('starts each operation with its own selection', async () => {
    setMockSession('investigator');
    const OTHER = '01930000-0000-7000-8000-00000000c002';
    server.use(
      http.get(URL, () => HttpResponse.json(chase())),
      http.get(`/api/v1/chase/operations/${OTHER}`, () => HttpResponse.json(chase({ id: OTHER }))),
    );
    const { user, router } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('checkbox', { name: 'Select account ••••b222' }));
    expect(screen.getByRole('button', { name: 'Approve selected (2)' })).toBeVisible();
    await router.navigate(`/chase/${OTHER}`);
    expect(await screen.findByRole('button', { name: 'Approve selected (1)' })).toBeVisible();
    expect(screen.getByRole('checkbox', { name: 'Select account ••••b222' })).not.toBeChecked();
  });

  it('shows why an approval was refused', async () => {
    setMockSession('investigator');
    server.use(
      http.get(URL, () => HttpResponse.json(chase())),
      http.post(`${URL}/liens`, ({ request }) =>
        problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'A candidate already has a lien.',
          request.url,
        ),
      ),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Approve selected (1)' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('A candidate already has a lien.');
  });

  it('closes the chase after a confirmation (#519)', async () => {
    setMockSession('investigator');
    let current = chase();
    const keys: (string | null)[] = [];
    server.use(
      http.get(URL, () => HttpResponse.json(current)),
      http.post(`${URL}/close`, ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        if (keys.length === 1) return HttpResponse.error(); // an answer lost on the way
        current = chase({ status: 'CLOSED', version: 2 });
        return HttpResponse.json(current);
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Close the chase' }));
    expect(screen.getByRole('group', { name: 'Confirm the close' })).toHaveTextContent(
      'Liens already placed stay',
    );
    expect(keys).toEqual([]);
    await user.click(screen.getByRole('button', { name: 'Yes, close it' }));
    expect(await screen.findByText('Could not close the chase')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Yes, close it' }));
    expect(await screen.findByText('Closed')).toBeVisible();
    expect(keys).toHaveLength(2);
    expect(keys[1]).toBe(keys[0]); // the same close, sent again
    expect(screen.queryByRole('button', { name: /close/i })).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows why a close was refused, and what is true now (#519)', async () => {
    setMockSession('investigator');
    let current = chase();
    server.use(
      http.get(URL, () => HttpResponse.json(current)),
      http.post(`${URL}/close`, ({ request }) => {
        current = chase({ status: 'CLOSED', version: 2 }); // someone else closed it first
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'The operation is already closed.',
          request.url,
        );
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Close the chase' }));
    await user.click(screen.getByRole('button', { name: 'Yes, close it' }));
    expect(await screen.findByText('Closed')).toBeVisible();
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The operation is already closed.',
    );
  });

  it('releases a placed lien, with a reason (#519)', async () => {
    setMockSession('investigator');
    // A closed chase's lien can still be released (docs/10 §5).
    let current = chase({ status: 'CLOSED', liens: [lien()] });
    const sent: unknown[] = [];
    server.use(
      http.get(URL, () => HttpResponse.json(current)),
      http.post(`${URL}/liens/${lien().id}/release`, async ({ request }) => {
        sent.push(await request.json());
        current = chase({ status: 'CLOSED', liens: [lien({ status: 'RELEASED' })], version: 2 });
        return HttpResponse.json(current);
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Release the lien on ••••a111' }));
    const form = within(screen.getByRole('form', { name: 'Release the lien on ••••a111' }));
    const confirm = form.getByRole('button', { name: 'Yes, release it' });
    expect(confirm).toBeDisabled(); // it needs a reason
    await user.type(form.getByLabelText('Why is the lien released?'), ' A refund, not fraud. ');
    await user.click(confirm);
    expect(
      await screen.findByRole('row', { name: /••••a111 DLPH ₹80,000.00 Released/ }),
    ).toBeVisible();
    expect(sent).toEqual([{ reason: 'A refund, not fraud.' }]);
    expect(screen.queryByRole('form')).toBeNull();
    expect(screen.queryByRole('button', { name: /Release/ })).toBeNull();
  });

  it('shows why a release was refused, and reads the lien again (#519)', async () => {
    setMockSession('investigator');
    let current = chase({ liens: [lien()] });
    server.use(
      http.get(URL, () => HttpResponse.json(current)),
      http.post(`${URL}/liens/${lien().id}/release`, ({ request }) => {
        current = chase({ liens: [lien({ status: 'RELEASED' })], version: 2 });
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'A RELEASED lien cannot be released.',
          request.url,
        );
      }),
    );
    const { user } = renderApp(`/chase/${OP}`);
    await user.click(await screen.findByRole('button', { name: 'Release the lien on ••••a111' }));
    await user.type(screen.getByLabelText('Why is the lien released?'), 'Refunded.');
    await user.click(screen.getByRole('button', { name: 'Yes, release it' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'A RELEASED lien cannot be released.',
    );
    expect(await screen.findByRole('row', { name: /₹80,000.00 Released/ })).toBeVisible();
    expect(screen.queryByRole('form')).toBeNull();
  });

  it('offers a viewer neither the close nor a release (#519)', async () => {
    setMockSession('viewer');
    server.use(http.get(URL, () => HttpResponse.json(chase({ liens: [lien()] }))));
    renderApp(`/chase/${OP}`);
    expect(await screen.findByRole('table', { name: /Liens/ })).toBeVisible();
    expect(screen.queryByRole('button', { name: /Close|Release/ })).toBeNull();
  });

  it('offers no approval on a closed operation, and shows a ticket’s status', async () => {
    setMockSession('investigator');
    const ticketed = lien({ bank_code: 'XBK1', status: 'TICKET_SENT', placed_at: null });
    server.use(
      http.get(URL, () =>
        HttpResponse.json(
          chase({
            status: 'CLOSED',
            golden_hour_ends_at: '2026-11-14T11:00:00Z',
            liens: [ticketed],
            tickets: [
              {
                id: '01930000-0000-7000-8000-00000000f001',
                lien_id: ticketed.id,
                target_bank: 'XBK1',
                status: 'SENT_SIMULATED',
                sent_at: '2026-11-14T10:05:00Z',
                acknowledged_at: null,
              },
            ],
          }),
        ),
      ),
    );
    renderApp(`/chase/${OP}`);
    const liens = within(await screen.findByRole('table', { name: /Liens/ }));
    expect(
      liens.getByRole('row', { name: /XBK1 ₹80,000.00 Ticket sent Sent simulated/ }),
    ).toBeVisible();
    expect(screen.getByRole('timer')).toHaveTextContent('Golden hour ended');
    expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '0'); // not placed yet
    expect(screen.queryByRole('button', { name: /Approve selected/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('draws the traced graph, the candidates’ banks and the onward transfers', async () => {
    setMockSession('viewer');
    const external = { ...NOT_RECOMMENDED, bank_code: 'XBK1' };
    server.use(
      http.get(URL, () =>
        HttpResponse.json(chase({ graph: GRAPH, candidates: [RECOMMENDED, external] })),
      ),
    );
    renderApp(`/chase/${OP}`);
    const graph = await screen.findByRole('img', { name: /Where the money went/ });
    expect(graph).toHaveAccessibleName(/3 accounts and 3 flows/);
    expect(within(graph).getByText('₹2,00,000.00')).toBeInTheDocument();
    expect(within(graph).getByText('••••b222 · XBK1')).toBeInTheDocument();
    // Its text alternative names every flow, the reported payment too (docs/18 §5).
    const flows = within(screen.getByRole('list', { name: 'Flows of traced money' }));
    expect(flows.getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'Reported payment: ••••f000 to ••••a111, ₹2,00,000.00',
      'Onward transfer: ••••a111 to ••••b222, ₹1,000.00',
      'Onward transfer: ••••a111 to cashed out or in flight, ₹60,000.00',
    ]);
    const table = within(screen.getByRole('table', { name: /Freeze candidates/ }));
    const [, , second] = table.getAllByRole('row');
    expect(second).toHaveTextContent('XBK1');
    const feed = within(screen.getByRole('list', { name: 'Onward transfers' }));
    const items = feed.getAllByRole('listitem');
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent('••••a111 → in flight');
    expect(items[0]).toHaveTextContent('₹20,000.00');
    expect(items[1]).toHaveTextContent('cashed out');
    expect(items[2]).toHaveTextContent('••••a111 → ••••b222');
  });

  it('draws no graph and no feed before the first trace is stored', async () => {
    setMockSession('viewer');
    server.use(http.get(URL, () => HttpResponse.json(chase())));
    renderApp(`/chase/${OP}`);
    await screen.findByRole('table', { name: /Freeze candidates/ });
    expect(screen.queryByRole('img', { name: /Where the money went/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Onward transfers' })).not.toBeInTheDocument();
  });

  it('says so when the operation cannot be read', async () => {
    setMockSession('viewer');
    server.use(
      http.get(URL, ({ request }) =>
        problem(404, 'Not Found', 'NOT_FOUND', 'No chase operation with this id.', request.url),
      ),
    );
    renderApp(`/chase/${OP}`);
    expect(await screen.findByRole('alert')).toHaveTextContent('No chase operation with this id.');
  });
});

describe('the Chase screen’s figures', () => {
  it('masks an account to its last four characters', () => {
    expect(maskAccount(MULE)).toBe('••••a111');
  });

  it('counts down the golden hour and says when it has ended', () => {
    const ends = '2026-11-14T11:00:00Z';
    expect(goldenHourLabel(ends, Date.parse('2026-11-14T10:17:55Z'))).toBe('42 min 05 s left');
    expect(goldenHourLabel(ends, Date.parse('2026-11-14T10:59:59.5Z'))).toBe('0 min 01 s left');
    expect(goldenHourLabel(ends, Date.parse(ends))).toBe('Golden hour ended');
  });

  it('counts the liens placed within the golden hour, released since or not', () => {
    const ends = '2026-11-14T11:00:00Z';
    const liens = [
      lien({ amount_paise: 500 }),
      lien({ amount_paise: 700, status: 'TICKET_SENT', placed_at: null }),
      lien({ amount_paise: 900, status: 'RELEASED', released_at: '2026-11-14T12:00:00Z' }),
      lien({ amount_paise: 300, placed_at: ends }), // exactly at the deadline still counts
      lien({ amount_paise: 1_000, placed_at: '2026-11-14T11:00:01Z' }), // after it: does not
      lien({ amount_paise: 0, status: 'FAILED_FUNDS_MOVED', placed_at: null }),
    ];
    expect(recoveredPaise(liens, ends)).toBe(1_700);
  });

  it('selects the recommended candidates by default, up to the per-approval limit', () => {
    const many = Array.from({ length: 11 }, (_, i) =>
      candidate({ id: `01930000-0000-7000-8000-0000000d${String(i).padStart(4, '0')}` }),
    );
    const picked = defaultSelection([...many, NOT_RECOMMENDED], 10);
    expect(picked.size).toBe(10);
    expect(picked.has(many[10]?.id ?? '')).toBe(false);
    expect(picked.has(NOT_RECOMMENDED.id)).toBe(false);
  });

  it('shows a lien’s status over the recommendation, and an unscored candidate as such', () => {
    expect(candidateStatus(RECOMMENDED, lien({ status: 'FAILED_FUNDS_MOVED' }))).toBe(
      'Failed funds moved',
    );
    expect(candidateStatus(candidate({ recommended: null }), undefined)).toBe('Not scored');
    expect(candidateStatus(candidate({ p_mule: null }), undefined)).toBe('Not scored');
  });

  it('takes the same candidates in another order for the same approval', () => {
    expect(sameCandidates(['a', 'b'], ['b', 'a'])).toBe(true);
    expect(sameCandidates(['a', 'b'], ['a'])).toBe(false);
    expect(sameCandidates(['a', 'a'], ['a', 'b'])).toBe(false);
  });
});

describe('the Chase graph (docs/10 §7)', () => {
  it('lays the hops out left to right, with the flows that left the trace last', () => {
    const layout = layoutGraph(GRAPH);
    const x = new Map(layout.nodes.map((n) => [n.key, n.x]));
    expect(x.get(VICTIM)).toBeLessThan(x.get(MULE) ?? 0);
    expect(x.get(MULE)).toBeLessThan(x.get(SHOP) ?? 0);
    expect(x.get(SHOP)).toBeLessThan(x.get(OUT) ?? 0);
  });

  it('sizes a node by its taint now', () => {
    const r = new Map(layoutGraph(GRAPH).nodes.map((n) => [n.key, n.r]));
    expect(r.get(MULE)).toBeGreaterThan(r.get(SHOP) ?? Infinity);
    expect(r.get(SHOP)).toBeGreaterThan(r.get(VICTIM) ?? Infinity);
  });

  it('joins the flows between the same two ends into one edge with their total', () => {
    const out = layoutGraph(GRAPH).edges.filter((e) => e.to === OUT);
    expect(out).toEqual([{ from: MULE, to: OUT, taintPaise: 6_000_000, reported: false }]);
  });

  it('leaves out a flow whose account is not in the graph', () => {
    const [reported, onward] = GRAPH.edges as [ChaseGraphEdge, ChaseGraphEdge];
    const stray = { ...onward, from_account_id: CASH };
    const layout = layoutGraph({ ...GRAPH, edges: [reported, stray] });
    expect(layout.edges).toHaveLength(1);
    expect(layout.nodes.some((n) => n.key === OUT)).toBe(false);
  });

  it('fills a node by its mule score, and an unscored one grey', () => {
    expect(muleFill(null)).toBe('var(--color-control)');
    expect(muleFill(0.9)).toContain('90%');
    expect(muleFill(1.4)).toContain('100%');
  });

  it('lists the onward transfers newest first, without the reported payments', () => {
    expect(onwardTransfers(GRAPH).map((e) => e.payment_id.slice(-2))).toEqual(['ad', 'ac', 'ab']);
  });

  it('words a flow for the text alternative', () => {
    expect(flowText({ from: MULE, to: OUT, taintPaise: 100, reported: false })).toBe(
      'Onward transfer: ••••a111 to cashed out or in flight, ₹1.00',
    );
  });

  it('draws transfers both ways between two accounts apart, each label legible', () => {
    const [victim, mule] = GRAPH.nodes as [ChaseGraph['nodes'][0], ChaseGraph['nodes'][0]];
    const back = {
      ...GRAPH.edges[0],
      payment_id: 'back',
      from_account_id: MULE,
      to_account_id: VICTIM,
      taint_paise: 50_000,
      reported: false,
    } as ChaseGraphEdge;
    render(
      <ChaseGraphView
        graph={{ nodes: [victim, mule], edges: [GRAPH.edges[0] as ChaseGraphEdge, back] }}
      />,
    );
    const there = screen.getByText('₹2,00,000.00');
    const backAgain = screen.getByText('₹500.00');
    const gap = Math.hypot(
      Number(there.getAttribute('x')) - Number(backAgain.getAttribute('x')),
      Number(there.getAttribute('y')) - Number(backAgain.getAttribute('y')),
    );
    expect(gap).toBeGreaterThan(12);
  });
});
