import { screen, waitFor, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it } from 'vitest';

import type { QuestionVariantView } from '../src/api/types';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

/** The question bank review (`/kb/questions`, docs/18 §2, #110). */

const ORIGINAL = {
  variant_id: 'PQ-en-1',
  text: 'What is this payment for?',
  options: [
    { key: 'FAMILY_OR_FRIEND', text: 'Family or a friend' },
    { key: 'OTHER', text: 'Something else' },
  ],
};

function variant(overrides: Partial<QuestionVariantView> = {}): QuestionVariantView {
  return {
    id: '01930000-0000-7000-8000-0000000000b1',
    probe_key: 'PURPOSE_QUESTION',
    language: 'te',
    text: 'ఈ చెల్లింపు దేనికోసం?',
    options: [
      { key: 'FAMILY_OR_FRIEND', text: 'కుటుంబం లేదా స్నేహితుడు' },
      { key: 'OTHER', text: 'ఇంకేదైనా' },
    ],
    status: 'PENDING_REVIEW',
    generated_by: 'LLM',
    llm_call_id: '01930000-0000-7000-8000-0000000000c1',
    reviewed_by: null,
    reviewed_at: null,
    included_in_kb_version: null,
    created_at: '2026-11-26T10:00:00Z',
    original: ORIGINAL,
    ...overrides,
  };
}

const TE = variant();
const HI = variant({
  id: '01930000-0000-7000-8000-0000000000b2',
  language: 'hi',
  text: 'यह भुगतान किसलिए है?',
});

/** The ACTIVE KB's question probes, from which "Draft new variants" picks (not a fixed list). */
const QUESTION_SOURCE = (description: string) => ({
  kind: 'PROBE',
  mode: 'ACTIVE',
  friction_tier: 'LOW',
  outcomes: ['A', 'B'],
  description,
  question: true,
});
const EN = (text: string) => ({
  variants: [{ language: 'en', status: 'APPROVED', text, options: ORIGINAL.options }],
});
const KB_CONTENT = {
  name: 'KB v1',
  description: '',
  hypothesis_order: [],
  hypotheses: {},
  sources: {
    PURPOSE_QUESTION: QUESTION_SOURCE('The purpose question.'),
    COLLECT_INTENT_CHECK: QUESTION_SOURCE('Collect intent.'),
    CALL_STATUS: { ...QUESTION_SOURCE('Call status.'), mode: 'PASSIVE', question: false },
  },
  question_bank: {
    PURPOSE_QUESTION: EN(ORIGINAL.text),
    COLLECT_INTENT_CHECK: EN('Are you expecting to receive money?'),
  },
};
const KB_VERSION = {
  id: 1,
  status: 'ACTIVE',
  parent_id: null,
  change_summary: 'Seed.',
  created_by: null,
  created_at: '2026-11-08T00:00:00Z',
  activated_at: null,
  content_sha256: 'abc123def4567890',
};

interface Seen {
  reviews: { id: string; body: unknown }[];
  generated: unknown[];
  batches: number;
  lists: string[];
}

function serve(pending: QuestionVariantView[], approved: QuestionVariantView[] = []): Seen {
  const seen: Seen = { reviews: [], generated: [], batches: 0, lists: [] };
  server.use(
    http.get('/api/v1/kb/versions', () =>
      HttpResponse.json({ items: [KB_VERSION], next_cursor: null }),
    ),
    http.get('/api/v1/kb/versions/1', () =>
      HttpResponse.json({ ...KB_VERSION, content: KB_CONTENT }),
    ),
    http.get('/api/v1/question-bank/variants', ({ request }) => {
      const params = new URL(request.url).searchParams;
      seen.lists.push(params.toString());
      const items = params.get('status') === 'APPROVED' ? approved : pending;
      return HttpResponse.json({ items, next_cursor: null });
    }),
    http.post('/api/v1/question-bank/variants/:id/review', async ({ params, request }) => {
      const body = await request.json();
      seen.reviews.push({ id: String(params.id), body });
      return HttpResponse.json({ ...TE, status: 'APPROVED' });
    }),
    http.post('/api/v1/question-bank/generate', async ({ request }) => {
      seen.generated.push(await request.json());
      return HttpResponse.json({ job_id: crypto.randomUUID(), created: true }, { status: 202 });
    }),
    http.post('/api/v1/question-bank/approve-batch', () => {
      seen.batches += 1;
      return HttpResponse.json(
        { kb_version_id: 7, variant_count: 1, variant_ids: [TE.id] },
        { status: 201 },
      );
    }),
  );
  return seen;
}

describe('the question bank review', () => {
  beforeEach(() => {
    setMockSession('fde');
  });

  it('shows each draft beside its English original', async () => {
    serve([TE, HI]);
    renderApp('/kb/questions');
    const card = await screen.findByRole('article', { name: /Purpose question · Telugu/ });
    expect(within(card).getByText(ORIGINAL.text)).toBeVisible();
    expect(within(card).getByText(TE.text)).toHaveAttribute('lang', 'te');
    // Each option text carries its language too, the original's as English.
    expect(within(card).getByText('కుటుంబం లేదా స్నేహితుడు')).toHaveAttribute('lang', 'te');
    expect(within(card).getByText('Family or a friend')).toHaveAttribute('lang', 'en');
    expect(within(card).getByText('AI-drafted')).toBeVisible();
    expect(screen.getByRole('article', { name: /Purpose question · Hindi/ })).toBeVisible();
  });

  it('approves, approves with an edit, and rejects', async () => {
    const seen = serve([TE, HI]);
    const { user } = renderApp('/kb/questions');
    const te = await screen.findByRole('article', { name: /Telugu/ });
    await user.click(within(te).getByRole('button', { name: 'Edit' }));
    const box = within(te).getByLabelText('Edited question');
    await user.clear(box);
    await user.type(box, 'ఈ డబ్బు ఎందుకు?');
    await user.click(within(te).getByRole('button', { name: 'Approve with edit' }));
    const hi = screen.getByRole('article', { name: /Hindi/ });
    await user.click(within(hi).getByRole('button', { name: 'Reject' }));
    expect(seen.reviews).toEqual([
      { id: TE.id, body: { decision: 'APPROVE', edited_text: 'ఈ డబ్బు ఎందుకు?' } },
      { id: HI.id, body: { decision: 'REJECT', edited_text: null } },
    ]);
  });

  it('shows why a review was refused', async () => {
    serve([TE]);
    server.use(
      http.post('/api/v1/question-bank/variants/:id/review', ({ request }) =>
        problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'The variant is already APPROVED.',
          request.url,
        ),
      ),
    );
    const { user } = renderApp('/kb/questions');
    const te = await screen.findByRole('article', { name: /Telugu/ });
    await user.click(within(te).getByRole('button', { name: 'Approve' }));
    expect(await within(te).findByRole('alert')).toHaveTextContent(
      'The variant is already APPROVED.',
    );
    // The refusal doesn't refresh the queue, so the card and its message stay until asked.
    expect(within(te).getByRole('button', { name: 'Refresh the queue' })).toBeVisible();
    expect(within(te).getByRole('button', { name: 'Edit' })).toBeEnabled();
  });

  it("keeps a refused card and its message through another card's review, until a refresh", async () => {
    serve([]);
    // Someone else approved the Telugu draft: the server lists only the Hindi one now, and none
    // once that is reviewed here.
    let listed = [TE, HI];
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const status = new URL(request.url).searchParams.get('status');
        return HttpResponse.json({ items: status === 'APPROVED' ? [] : listed, next_cursor: null });
      }),
      http.post('/api/v1/question-bank/variants/:id/review', ({ params, request }) => {
        if (params.id === TE.id) {
          listed = [HI];
          return problem(
            409,
            'Conflict',
            'INVALID_STATE_TRANSITION',
            'The variant is already APPROVED.',
            request.url,
          );
        }
        listed = [];
        return HttpResponse.json({ ...HI, status: 'APPROVED' });
      }),
    );
    const { user } = renderApp('/kb/questions');
    const te = await screen.findByRole('article', { name: /Telugu/ });
    await user.click(within(te).getByRole('button', { name: 'Approve' }));
    expect(await within(te).findByRole('alert')).toHaveTextContent('already APPROVED');
    const hi = screen.getByRole('article', { name: /Hindi/ });
    await user.click(within(hi).getByRole('button', { name: 'Approve' }));
    await waitFor(() => {
      expect(screen.queryByRole('article', { name: /Hindi/ })).toBeNull();
    });
    // The refresh after the Hindi review left the refused Telugu card, and its message, in place.
    const kept = screen.getByRole('article', { name: /Telugu/ });
    expect(within(kept).getByRole('alert')).toHaveTextContent('already APPROVED');
    await user.click(within(kept).getByRole('button', { name: 'Refresh the queue' }));
    await waitFor(() => {
      expect(screen.queryByRole('article', { name: /Telugu/ })).toBeNull();
    });
    expect(await screen.findByText('No draft is waiting for review.')).toBeVisible();
  });

  it('says when the approved variants cannot be counted, and offers to try again', async () => {
    serve([]);
    let fail = true;
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const status = new URL(request.url).searchParams.get('status');
        if (status === 'APPROVED' && fail)
          return problem(400, 'Bad Request', 'VALIDATION_FAILED', 'Bad list.', request.url);
        return HttpResponse.json({
          items: status === 'APPROVED' ? [variant({ status: 'APPROVED' })] : [],
          next_cursor: null,
        });
      }),
    );
    const { user } = renderApp('/kb/questions');
    expect(await screen.findByText(/could not be counted/)).toBeVisible();
    expect(screen.getByText('Bad list.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeDisabled();
    fail = false;
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText(/1 approved variant is waiting/)).toBeVisible();
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeEnabled();
  });

  it('pages the review queue with the cursor', async () => {
    serve([]);
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const params = new URL(request.url).searchParams;
        if (params.get('status') === 'APPROVED')
          return HttpResponse.json({ items: [], next_cursor: null });
        const cursor = params.get('cursor');
        return HttpResponse.json(
          cursor === 'page-2'
            ? { items: [HI], next_cursor: null }
            : { items: [TE], next_cursor: 'page-2' },
        );
      }),
    );
    const { user } = renderApp('/kb/questions');
    expect(await screen.findByRole('article', { name: /Telugu/ })).toBeVisible();
    expect(screen.queryByRole('article', { name: /Hindi/ })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('article', { name: /Hindi/ })).toBeVisible();
  });

  it('counts the waiting variants on the server, not page 1', async () => {
    const seen = serve([]);
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const params = new URL(request.url).searchParams;
        seen.lists.push(params.toString());
        if (params.get('status') !== 'APPROVED')
          return HttpResponse.json({ items: [], next_cursor: null });
        return HttpResponse.json({ items: [variant({ status: 'APPROVED' })], next_cursor: 'more' });
      }),
    );
    renderApp('/kb/questions');
    expect(await screen.findByText(/More than 1 approved variants are waiting/)).toBeVisible();
    expect(
      seen.lists.some((q) => q.includes('status=APPROVED') && q.includes('included=false')),
    ).toBe(true);
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeEnabled();
  });

  it('asks for drafts in the languages chosen', async () => {
    const seen = serve([]);
    const { user } = renderApp('/kb/questions');
    expect(await screen.findByText('No draft is waiting for review.')).toBeVisible();
    // The choices are the ACTIVE KB's question probes, so they arrive with it.
    expect(await screen.findByRole('option', { name: 'Collect intent check' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'Call status' })).toBeNull();
    await user.selectOptions(screen.getByLabelText('Question'), 'COLLECT_INTENT_CHECK');
    await user.click(screen.getByRole('checkbox', { name: 'Hindi' }));
    await user.click(screen.getByRole('button', { name: 'Draft' }));
    expect(await screen.findByText(/Drafting started/)).toBeVisible();
    expect(seen.generated).toEqual([
      { probe_key: 'COLLECT_INTENT_CHECK', languages: ['te', 'hi'] },
    ]);
  });

  it('finds the ACTIVE KB past the first page of versions', async () => {
    serve([]);
    const lists: (string | null)[] = [];
    server.use(
      http.get('/api/v1/kb/versions', ({ request }) => {
        const cursor = new URL(request.url).searchParams.get('cursor');
        lists.push(cursor);
        return HttpResponse.json(
          cursor === 'older'
            ? { items: [KB_VERSION], next_cursor: null }
            : { items: [{ ...KB_VERSION, id: 2, status: 'CANDIDATE' }], next_cursor: 'older' },
        );
      }),
    );
    renderApp('/kb/questions');
    expect(await screen.findByRole('option', { name: 'Collect intent check' })).toBeInTheDocument();
    // Both the ACTIVE KB and the waiting batches (#522) walk these pages, and no other.
    expect(new Set(lists)).toEqual(new Set([null, 'older']));
  });

  it('sends the same Idempotency-Key when a Draft is retried, and a new one after it works', async () => {
    serve([]);
    const keys: (string | null)[] = [];
    server.use(
      // The job ends at once, so Draft is free again for the third press.
      http.get('/api/v1/jobs/:id', ({ params }) =>
        HttpResponse.json({
          id: String(params.id),
          type: 'LLM_QUESTION_VARIANTS',
          status: 'SUCCEEDED',
          progress: 1,
          result: null,
          error: null,
          attempts: 1,
          created_at: '2026-11-26T10:00:00Z',
          finished_at: '2026-11-26T10:00:01Z',
        }),
      ),
      http.post('/api/v1/question-bank/generate', ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        // The first answer is lost on the way back; the server did queue the job.
        if (keys.length === 1) return HttpResponse.error();
        return HttpResponse.json({ job_id: 'j-1', created: keys.length === 1 }, { status: 202 });
      }),
    );
    const { user } = renderApp('/kb/questions');
    await screen.findByRole('option', { name: 'Collect intent check' });
    const draft = screen.getByRole('button', { name: 'Draft' });
    await user.click(draft);
    expect(await screen.findByText('Could not start the drafting')).toBeVisible();
    await user.click(draft);
    expect(await screen.findByText(/Drafting ended/)).toBeVisible();
    await waitFor(() => {
      expect(draft).toBeEnabled();
    });
    await user.click(draft);
    await waitFor(() => {
      expect(keys).toHaveLength(3);
    });
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[0]);
  });

  it('drafts only a probe the ACTIVE KB still asks, after the KB changes', async () => {
    const seen = serve([]);
    const { user, queryClient } = renderApp('/kb/questions');
    await screen.findByRole('option', { name: 'Collect intent check' });
    await user.selectOptions(screen.getByLabelText('Question'), 'COLLECT_INTENT_CHECK');
    // The ACTIVE KB changes, and no longer asks the collect intent question.
    const sources = Object.fromEntries(
      Object.entries(KB_CONTENT.sources).filter(([key]) => key !== 'COLLECT_INTENT_CHECK'),
    );
    server.use(
      http.get('/api/v1/kb/versions/1', () =>
        HttpResponse.json({ ...KB_VERSION, content: { ...KB_CONTENT, sources } }),
      ),
    );
    await queryClient.invalidateQueries();
    await waitFor(() => {
      expect(screen.queryByRole('option', { name: 'Collect intent check' })).toBeNull();
    });
    expect(screen.getByLabelText('Question')).toHaveValue('PURPOSE_QUESTION');
    await user.click(screen.getByRole('button', { name: 'Draft' }));
    expect(await screen.findByText(/Drafting started/)).toBeVisible();
    expect(seen.generated).toEqual([{ probe_key: 'PURPOSE_QUESTION', languages: ['te'] }]);
  });

  it('keeps a refusal that arrives after its card left the list', async () => {
    serve([]);
    let listed = [TE, HI];
    let answerTe = () => {};
    const teAnswered = new Promise<void>((resolve) => {
      answerTe = resolve;
    });
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const status = new URL(request.url).searchParams.get('status');
        return HttpResponse.json({ items: status === 'APPROVED' ? [] : listed, next_cursor: null });
      }),
      http.post('/api/v1/question-bank/variants/:id/review', async ({ params, request }) => {
        if (params.id === TE.id) {
          await teAnswered;
          return problem(
            409,
            'Conflict',
            'INVALID_STATE_TRANSITION',
            'The variant is already APPROVED.',
            request.url,
          );
        }
        // Someone else approved the Telugu draft meanwhile: neither is listed any more.
        listed = [];
        return HttpResponse.json({ ...HI, status: 'APPROVED' });
      }),
    );
    const { user } = renderApp('/kb/questions');
    const te = await screen.findByRole('article', { name: /Telugu/ });
    await user.click(within(te).getByRole('button', { name: 'Approve' }));
    await user.click(
      within(screen.getByRole('article', { name: /Hindi/ })).getByRole('button', {
        name: 'Approve',
      }),
    );
    // The refresh after the Hindi review takes the Telugu card away while its review waits.
    await waitFor(() => {
      expect(screen.queryByRole('article', { name: /Telugu/ })).toBeNull();
    });
    answerTe();
    const back = await screen.findByRole('article', { name: /Telugu/ });
    expect(await within(back).findByRole('alert')).toHaveTextContent('already APPROVED');
    expect(within(back).getByRole('button', { name: 'Refresh the queue' })).toBeVisible();
  });

  it('stops "Approve batch" when a re-read of the approved list fails', async () => {
    serve([], [variant({ status: 'APPROVED' })]);
    const { user, queryClient } = renderApp('/kb/questions');
    expect(await screen.findByText(/1 approved variant is waiting/)).toBeVisible();
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeEnabled();
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) =>
        problem(400, 'Bad Request', 'VALIDATION_FAILED', 'Bad list.', request.url),
      ),
    );
    await queryClient.invalidateQueries();
    expect(await screen.findByText(/could not be counted/)).toBeVisible();
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeDisabled();
  });

  it('follows its own drafting job, and refreshes the queue when it ends', async () => {
    const seen = serve([]);
    let status = 'RUNNING';
    server.use(
      http.get('/api/v1/jobs/:id', ({ params }) =>
        HttpResponse.json({
          id: String(params.id),
          type: 'LLM_QUESTION_VARIANTS',
          status,
          progress: status === 'SUCCEEDED' ? 1 : 0,
          result: null,
          error: null,
          attempts: 1,
          created_at: '2026-11-26T10:00:00Z',
          finished_at: null,
        }),
      ),
    );
    const { user } = renderApp('/kb/questions');
    await screen.findByRole('option', { name: 'Collect intent check' });
    await user.click(screen.getByRole('button', { name: 'Draft' }));
    expect(await screen.findByText(/Drafting started/)).toBeVisible();
    const before = seen.lists.length;
    status = 'SUCCEEDED';
    // The job is read once a second, so the end shows within a poll or two.
    expect(
      await screen.findByText('Drafting ended. The drafts are below.', undefined, {
        timeout: 3000,
      }),
    ).toBeVisible();
    await waitFor(() => {
      expect(seen.lists.length).toBeGreaterThan(before);
    });
  });

  it('drafts one job at a time, and shows why a drafting job failed', async () => {
    serve([]);
    let job: { status: string; error: string | null } = { status: 'RUNNING', error: null };
    server.use(
      http.get('/api/v1/jobs/:id', ({ params }) =>
        HttpResponse.json({
          id: String(params.id),
          type: 'LLM_QUESTION_VARIANTS',
          status: job.status,
          progress: 0,
          result: null,
          error: job.error,
          attempts: 1,
          created_at: '2026-11-26T10:00:00Z',
          finished_at: null,
        }),
      ),
    );
    const { user } = renderApp('/kb/questions');
    await screen.findByRole('option', { name: 'Collect intent check' });
    const draft = screen.getByRole('button', { name: 'Draft' });
    await user.click(draft);
    expect(await screen.findByText(/Drafting started/)).toBeVisible();
    expect(draft).toBeDisabled(); // while its job runs
    job = { status: 'FAILED', error: 'ModelUnavailable: the model is not configured' };
    // An FDE can't open Admin → Jobs, so the reason shows here.
    expect(
      await screen.findByText(
        'The drafting failed: ModelUnavailable: the model is not configured',
        undefined,
        { timeout: 3000 },
      ),
    ).toBeVisible();
    expect(draft).toBeEnabled();
  });

  it('keeps Draft off while its job cannot be read, until it is gone', async () => {
    serve([]);
    let reply: 'unreadable' | 'gone' = 'unreadable';
    server.use(
      http.get('/api/v1/jobs/:id', ({ request }) =>
        reply === 'unreadable'
          ? problem(403, 'Forbidden', 'FORBIDDEN', 'Not allowed.', request.url)
          : problem(404, 'Not Found', 'NOT_FOUND', 'No job with this id.', request.url),
      ),
    );
    const { user } = renderApp('/kb/questions');
    await screen.findByRole('option', { name: 'Collect intent check' });
    const draft = screen.getByRole('button', { name: 'Draft' });
    await user.click(draft);
    // A 403 is FORBIDDEN, so the job alert's heading says so (ProblemAlert).
    expect(await screen.findByText("You don't have permission to do this")).toBeVisible();
    // The job may still be running: a second one now would leave its drafts unrefreshed.
    expect(draft).toBeDisabled();
    expect(screen.getByText(/Draft waits until this job's progress can be read/)).toBeVisible();
    reply = 'gone';
    await user.click(screen.getByRole('button', { name: 'Check again' }));
    await waitFor(() => {
      expect(draft).toBeEnabled();
    });
  });

  it('reuses the batch key only while the same variants wait', async () => {
    const first = variant({ status: 'APPROVED' });
    const second = variant({ id: '01930000-0000-7000-8000-0000000000b9', status: 'APPROVED' });
    let approved = [first];
    const keys: (string | null)[] = [];
    serve([]);
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const status = new URL(request.url).searchParams.get('status');
        return HttpResponse.json({
          items: status === 'APPROVED' ? approved : [],
          next_cursor: null,
        });
      }),
      http.post('/api/v1/question-bank/approve-batch', ({ request }) => {
        keys.push(request.headers.get('Idempotency-Key'));
        return HttpResponse.error();
      }),
    );
    const { user } = renderApp('/kb/questions');
    expect(await screen.findByText(/1 approved variant is waiting/)).toBeVisible();
    const button = screen.getByRole('button', { name: 'Approve batch' });
    await user.click(button);
    expect(await screen.findByText('Could not make the KB version')).toBeVisible();
    await user.click(button); // a retry of the same batch: the same key
    await waitFor(() => {
      expect(keys).toHaveLength(2);
    });
    // Another variant is approved meanwhile: pressing again is a new batch, with a new key.
    approved = [first, second];
    await user.click(screen.getByRole('button', { name: 'Approve batch' }));
    expect(await screen.findByText(/2 approved variants are waiting/)).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Approve batch' }));
    await waitFor(() => {
      expect(keys.length).toBeGreaterThanOrEqual(4);
    });
    expect(keys[1]).toBe(keys[0]);
    expect(keys[3]).not.toBe(keys[0]);
  });

  it('says a failed batch may have gone through when nothing is waiting any more', async () => {
    let approved = [variant({ status: 'APPROVED' })];
    serve([]);
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const status = new URL(request.url).searchParams.get('status');
        return HttpResponse.json({
          items: status === 'APPROVED' ? approved : [],
          next_cursor: null,
        });
      }),
      http.post('/api/v1/question-bank/approve-batch', () => {
        approved = []; // the server made the CANDIDATE; the answer is lost
        return HttpResponse.error();
      }),
    );
    const { user } = renderApp('/kb/questions');
    await screen.findByText(/1 approved variant is waiting/);
    await user.click(screen.getByRole('button', { name: 'Approve batch' }));
    expect(await screen.findByText(/the batch may have gone through/)).toBeVisible();
  });

  it('bundles the approved variants into a candidate KB version', async () => {
    const seen = serve([], [variant({ status: 'APPROVED' })]);
    const { user } = renderApp('/kb/questions');
    expect(await screen.findByText(/1 approved variant is waiting/)).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Approve batch' }));
    expect(await screen.findByText(/Candidate KB version 7 holds 1 variant/)).toBeVisible();
    expect(seen.batches).toBe(1);
  });

  /** A CANDIDATE from a batch (v7, on v1), and a learning run's (v8), which is not one. */
  function serveCandidates(activeId = 1) {
    const sent: string[] = [];
    const statuses: Record<number, string> = { 1: 'RETIRED', 7: 'CANDIDATE', 8: 'CANDIDATE' };
    statuses[activeId] = 'ACTIVE';
    const held = [variant({ status: 'APPROVED', included_in_kb_version: 7 })];
    serve([]);
    server.use(
      http.get('/api/v1/kb/versions', () =>
        HttpResponse.json({
          items: Object.entries(statuses)
            .map(([id, status]) => ({
              ...KB_VERSION,
              id: Number(id),
              status,
              parent_id: Number(id) > 1 ? 1 : null,
            }))
            .reverse(),
          next_cursor: null,
        }),
      ),
      http.get('/api/v1/kb/versions/:id', ({ params }) =>
        HttpResponse.json({ ...KB_VERSION, id: Number(params.id), content: KB_CONTENT }),
      ),
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const params = new URL(request.url).searchParams;
        const included = params.get('status') === 'APPROVED' && params.get('included') === 'true';
        return HttpResponse.json({ items: included ? held : [], next_cursor: null });
      }),
      http.post('/api/v1/kb/versions/:id/:action', ({ params }) => {
        sent.push(`${String(params.id)}/${String(params.action)}`);
        statuses[7] = params.action === 'promote' ? 'ACTIVE' : 'REJECTED';
        if (params.action === 'promote') statuses[activeId] = 'RETIRED';
        return HttpResponse.json({ ...KB_VERSION, id: 7, status: statuses[7] });
      }),
    );
    return { sent, statuses };
  }

  it('promotes a batch it did not make itself, after a confirmation (#522)', async () => {
    const { sent } = serveCandidates();
    const { user } = renderApp('/kb/questions');
    const row = await screen.findByRole('listitem', { name: 'KB version 7' });
    expect(row).toHaveTextContent('adds 1 approved variant.');
    expect(screen.queryByRole('listitem', { name: 'KB version 8' })).toBeNull();
    await user.click(within(row).getByRole('button', { name: 'Promote version 7' }));
    expect(within(row).getByRole('group', { name: 'Confirm' })).toHaveTextContent(
      'Version 1 is retired',
    );
    expect(sent).toEqual([]);
    await user.click(within(row).getByRole('button', { name: 'Yes, promote it' }));
    expect(await screen.findByText(/KB version 7 is in use/)).toBeVisible();
    expect(sent).toEqual(['7/promote']);
    expect(screen.queryByRole('listitem', { name: 'KB version 7' })).toBeNull();
  });

  it('offers to reject a batch whose parent is no longer in use (#522)', async () => {
    const { sent } = serveCandidates(9);
    const { user } = renderApp('/kb/questions');
    const row = await screen.findByRole('listitem', { name: 'KB version 7' });
    expect(row).toHaveTextContent('built on version 1, but version 9 is in use now');
    expect(within(row).queryByRole('button', { name: /Promote/ })).toBeNull();
    await user.click(within(row).getByRole('button', { name: 'Reject version 7' }));
    expect(await screen.findByText(/can go into a new batch/)).toBeVisible();
    expect(sent).toEqual(['7/reject']);
  });

  it('shows why a promotion was refused, and what is true now (#522)', async () => {
    const { statuses } = serveCandidates();
    server.use(
      http.post('/api/v1/kb/versions/:id/promote', ({ request }) => {
        statuses[1] = 'RETIRED'; // another engineer promoted version 9 meanwhile
        statuses[9] = 'ACTIVE';
        return problem(409, 'Conflict', 'KB_STALE_PARENT', 'Its parent is retired.', request.url);
      }),
    );
    const { user } = renderApp('/kb/questions');
    await user.click(await screen.findByRole('button', { name: 'Promote version 7' }));
    await user.click(screen.getByRole('button', { name: 'Yes, promote it' }));
    const row = screen.getByRole('listitem', { name: 'KB version 7' });
    expect(await within(row).findByRole('alert')).toHaveTextContent('Its parent is retired.');
    expect(await within(row).findByRole('button', { name: 'Reject version 7' })).toBeVisible();
  });

  it('counts every variant in the batch, not only the ids the answer lists', async () => {
    serve([], [variant({ status: 'APPROVED' })]);
    server.use(
      http.post('/api/v1/question-bank/approve-batch', () =>
        HttpResponse.json(
          { kb_version_id: 7, variant_count: 120, variant_ids: [TE.id] },
          { status: 201 },
        ),
      ),
    );
    const { user } = renderApp('/kb/questions');
    await screen.findByText(/1 approved variant is waiting/);
    await user.click(screen.getByRole('button', { name: 'Approve batch' }));
    expect(await screen.findByText(/Candidate KB version 7 holds 120 variants/)).toBeVisible();
  });

  it('withdraws an approved variant that waits for a batch, with a reason (#374)', async () => {
    const seen = serve([], [variant({ status: 'APPROVED' })]);
    const { user } = renderApp('/kb/questions');
    const waiting = await screen.findByRole('list', { name: 'Approved, waiting for a batch' });
    const te = within(waiting).getByRole('listitem', { name: /Telugu/ });
    expect(within(te).getByText(TE.text)).toHaveAttribute('lang', 'te');
    await user.click(within(te).getByRole('button', { name: 'Withdraw' }));
    const confirm = within(te).getByRole('button', { name: 'Withdraw the approval' });
    expect(confirm).toBeDisabled(); // the API needs a reason
    await user.type(within(te).getByLabelText('Why is the approval taken back?'), 'Wrong tone.');
    await user.click(confirm);
    await waitFor(() => {
      expect(seen.reviews).toEqual([
        { id: TE.id, body: { decision: 'WITHDRAW', edited_text: null, reason: 'Wrong tone.' } },
      ]);
    });
  });

  it('shows why a withdrawal was refused (#374)', async () => {
    serve([], [variant({ status: 'APPROVED' })]);
    server.use(
      http.post('/api/v1/question-bank/variants/:id/review', ({ request }) =>
        problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'A KB version already holds this variant.',
          request.url,
        ),
      ),
    );
    const { user } = renderApp('/kb/questions');
    const waiting = await screen.findByRole('list', { name: 'Approved, waiting for a batch' });
    const te = within(waiting).getByRole('listitem', { name: /Telugu/ });
    await user.click(within(te).getByRole('button', { name: 'Withdraw' }));
    await user.type(within(te).getByLabelText('Why is the approval taken back?'), 'Wrong tone.');
    await user.click(within(te).getByRole('button', { name: 'Withdraw the approval' }));
    expect(await within(te).findByRole('alert')).toHaveTextContent(
      'A KB version already holds this variant.',
    );
    expect(within(te).getByRole('button', { name: 'Refresh the list' })).toBeVisible();
  });

  it('keeps a refused withdrawal and its message through a background refresh (#450)', async () => {
    serve([]);
    // The Telugu variant went into a KB version meanwhile: the server stops listing it, and
    // refuses its withdrawal.
    let approved = [variant({ status: 'APPROVED' })];
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const status = new URL(request.url).searchParams.get('status');
        return HttpResponse.json({
          items: status === 'APPROVED' ? approved : [],
          next_cursor: null,
        });
      }),
      http.post('/api/v1/question-bank/variants/:id/review', ({ request }) => {
        approved = [];
        return problem(
          409,
          'Conflict',
          'INVALID_STATE_TRANSITION',
          'A KB version already holds this variant.',
          request.url,
        );
      }),
    );
    const { user, queryClient } = renderApp('/kb/questions');
    const waiting = await screen.findByRole('list', { name: 'Approved, waiting for a batch' });
    const te = within(waiting).getByRole('listitem', { name: /Telugu/ });
    await user.click(within(te).getByRole('button', { name: 'Withdraw' }));
    await user.type(within(te).getByLabelText('Why is the approval taken back?'), 'Wrong tone.');
    await user.click(within(te).getByRole('button', { name: 'Withdraw the approval' }));
    expect(await within(te).findByRole('alert')).toHaveTextContent('already holds');
    // A background refresh (another action, a `job.updated`): the server no longer lists it.
    await queryClient.invalidateQueries();
    expect(await screen.findByText(/0 approved variants are waiting/)).toBeVisible();
    const kept = within(
      screen.getByRole('list', { name: 'Approved, waiting for a batch' }),
    ).getByRole('listitem', { name: /Telugu/ });
    expect(within(kept).getByRole('alert')).toHaveTextContent('already holds');
    expect(screen.getByRole('button', { name: 'Approve batch' })).toBeDisabled();
    await user.click(within(kept).getByRole('button', { name: 'Refresh the list' }));
    await waitFor(() => {
      expect(screen.queryByRole('list', { name: 'Approved, waiting for a batch' })).toBeNull();
    });
  });

  it('loads more waiting variants, and withdraws one from the second page (#450)', async () => {
    const seen = serve([]);
    const second = variant({
      id: '01930000-0000-7000-8000-0000000000b3',
      status: 'APPROVED',
      language: 'hi',
      text: HI.text,
      created_at: '2026-11-26T11:00:00Z',
    });
    server.use(
      http.get('/api/v1/question-bank/variants', ({ request }) => {
        const params = new URL(request.url).searchParams;
        if (params.get('status') !== 'APPROVED')
          return HttpResponse.json({ items: [], next_cursor: null });
        return HttpResponse.json(
          params.get('cursor') === 'page-2'
            ? { items: [second], next_cursor: null }
            : { items: [variant({ status: 'APPROVED' })], next_cursor: 'page-2' },
        );
      }),
    );
    const { user } = renderApp('/kb/questions');
    expect(await screen.findByText(/More than 1 approved variants are waiting/)).toBeVisible();
    const waiting = screen.getByRole('list', { name: 'Approved, waiting for a batch' });
    expect(within(waiting).queryByRole('listitem', { name: /Hindi/ })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    const hi = await within(waiting).findByRole('listitem', { name: /Hindi/ });
    expect(await screen.findByText(/2 approved variants are waiting/)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    await user.click(within(hi).getByRole('button', { name: 'Withdraw' }));
    await user.type(within(hi).getByLabelText('Why is the approval taken back?'), 'Typo.');
    await user.click(within(hi).getByRole('button', { name: 'Withdraw the approval' }));
    await waitFor(() => {
      expect(seen.reviews).toEqual([
        { id: second.id, body: { decision: 'WITHDRAW', edited_text: null, reason: 'Typo.' } },
      ]);
    });
  });

  it('offers a viewer no Withdraw (#374)', async () => {
    setMockSession('viewer');
    serve([], [variant({ status: 'APPROVED' })]);
    renderApp('/kb/questions');
    expect(await screen.findByText('No draft is waiting for review.')).toBeVisible();
    expect(screen.queryByRole('list', { name: 'Approved, waiting for a batch' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Withdraw' })).toBeNull();
  });

  it('lets a viewer read the queue but not act on it', async () => {
    setMockSession('viewer');
    serve([TE]);
    renderApp('/kb/questions');
    const te = await screen.findByRole('article', { name: /Telugu/ });
    expect(within(te).queryByRole('button')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Draft' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Approve batch' })).toBeNull();
  });
});
