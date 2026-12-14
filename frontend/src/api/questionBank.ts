import { useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useMemo, useRef } from 'react';

import { apiFetch, getJson } from './client';
import { useFollowedJob } from './jobs';
import type {
  BatchView,
  GenerateQueued,
  GenerateRequest,
  QuestionVariantPage,
  QuestionVariantView,
  ReviewRequest,
  VariantStatus,
} from './types';

/** The question bank review's queries share this key, so every action refreshes them. */
export const QUESTION_BANK_KEY = ['question-bank'] as const;

/** One page of a list: oldest first, as the reviewers work through it. */
export const VARIANT_PAGE_SIZE = 100;

/**
 * `GET /question-bank/variants` (docs/16 "KB"), each one beside the English original, a page at
 * a time. `included: false` with `APPROVED` is what "Approve batch" would take.
 */
export function useVariants(status: VariantStatus, included?: boolean) {
  return useInfiniteQuery({
    queryKey: [...QUESTION_BANK_KEY, 'variants', status, included ?? null],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ status, limit: String(VARIANT_PAGE_SIZE) });
      if (included !== undefined) params.set('included', String(included));
      if (pageParam) params.set('cursor', pageParam);
      return getJson<QuestionVariantPage>(`/question-bank/variants?${params.toString()}`);
    },
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
}

async function post<T>(path: string, body: unknown, key: string | null): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (key !== null) headers['Idempotency-Key'] = key;
  const response = await apiFetch(path, { method: 'POST', headers, body: JSON.stringify(body) });
  return (await response.json()) as T;
}

/**
 * The `Idempotency-Key` of one intended action (docs/16 §1). Sending the same request again after
 * a failure (a lost response, say) reuses its key, so the server replays what the first one did
 * instead of doing it twice; a success, or a different body, starts a new key. A refused request
 * isn't stored, so its retry runs again (#308 review).
 */
function useActionKey() {
  const last = useRef<{ request: string; key: string } | null>(null);
  return useMemo(
    () => ({
      keyFor(request: unknown): string {
        const text = JSON.stringify(request);
        if (last.current?.request !== text)
          last.current = { request: text, key: crypto.randomUUID() };
        return last.current.key;
      },
      done(): void {
        last.current = null;
      },
    }),
    [],
  );
}

/**
 * A keyed action that refreshes the lists after it, whether it worked or not. `identity` names
 * what the action is about when the body doesn't (Approve batch sends `{}`): the key is reused
 * only for a retry of the same thing (#308 review).
 */
function useBankAction<I, O>(
  path: string,
  body: (input: I) => unknown,
  identity: (input: I) => unknown = () => null,
) {
  const client = useQueryClient();
  const key = useActionKey();
  const refresh = () => {
    void client.invalidateQueries({ queryKey: QUESTION_BANK_KEY });
  };
  return useMutation({
    mutationFn: (input: I) => {
      const sent = body(input);
      return post<O>(path, sent, key.keyFor([path, sent, identity(input)]));
    },
    onSuccess: () => {
      key.done();
      refresh();
    },
    onError: refresh,
  });
}

/** Refreshes every question bank list, e.g. after a refused review. */
export function useRefreshQuestionBank() {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: QUESTION_BANK_KEY });
  };
}

/**
 * The drafting job this page started, followed until it ends; then the question bank's lists
 * refresh. Only its own job does that, not every `job.updated` (#308 review).
 */
export function useFollowDrafting(jobId: string | null | undefined) {
  return useFollowedJob(jobId, QUESTION_BANK_KEY);
}

/** `POST /question-bank/generate`: an `LLM_QUESTION_VARIANTS` job; drafts arrive as it ends. */
export function useGenerateVariants() {
  return useBankAction<GenerateRequest, GenerateQueued>(
    '/question-bank/generate',
    (request) => request,
  );
}

/**
 * `POST /question-bank/variants/{id}/review`: 409 once someone else reviewed it. A refusal
 * leaves the lists as they are. The handlers are the hook's, not one call's: they run even when
 * the card has left the list (another card's review refreshed it) before the answer arrives, so
 * the page can keep a refused card and its message until the reviewer refreshes (#308 review).
 */
export function useReviewVariant(
  handlers: { onRefused?: (error: Error) => void; onReviewed?: () => void } = {},
) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: ReviewRequest & { id: string }) =>
      post<QuestionVariantView>(`/question-bank/variants/${id}/review`, body, null),
    onSuccess: () => {
      handlers.onReviewed?.();
      void client.invalidateQueries({ queryKey: QUESTION_BANK_KEY });
    },
    onError: (error) => {
      handlers.onRefused?.(error);
    },
  });
}

/**
 * `POST /question-bank/approve-batch`: a CANDIDATE KB version with the approved variants. The
 * input is the waiting variants' ids as the page counted them: a retry with the same ones keeps
 * the key, so a lost answer replays; once the waiting set has changed, pressing again is a new
 * batch, not a replay of the old one (#308 review).
 */
export function useApproveBatch() {
  return useBankAction<readonly string[], BatchView>(
    '/question-bank/approve-batch',
    () => ({}),
    (waiting) => waiting,
  );
}
