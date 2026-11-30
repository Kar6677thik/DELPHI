import { useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query';

import { apiFetch, getJson } from './client';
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

async function post<T>(path: string, body: unknown, idempotent: boolean): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  // docs/16 §1: a retried request with the same key does the work once.
  if (idempotent) headers['Idempotency-Key'] = crypto.randomUUID();
  const response = await apiFetch(path, { method: 'POST', headers, body: JSON.stringify(body) });
  return (await response.json()) as T;
}

/** Refreshes the lists after the action, whether it worked or not. */
function useBankMutation<I, O>(run: (input: I) => Promise<O>) {
  const client = useQueryClient();
  const refresh = () => {
    void client.invalidateQueries({ queryKey: QUESTION_BANK_KEY });
  };
  return useMutation({ mutationFn: run, onSuccess: refresh, onError: refresh });
}

/** Refreshes every question bank list, e.g. after a refused review. */
export function useRefreshQuestionBank() {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: QUESTION_BANK_KEY });
  };
}

/** `POST /question-bank/generate`: an `LLM_QUESTION_VARIANTS` job; drafts arrive as it ends. */
export function useGenerateVariants() {
  return useBankMutation((request: GenerateRequest) =>
    post<GenerateQueued>('/question-bank/generate', request, true),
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
      post<QuestionVariantView>(`/question-bank/variants/${id}/review`, body, false),
    onSuccess: () => {
      handlers.onReviewed?.();
      void client.invalidateQueries({ queryKey: QUESTION_BANK_KEY });
    },
    onError: (error) => {
      handlers.onRefused?.(error);
    },
  });
}

/** `POST /question-bank/approve-batch`: a CANDIDATE KB version with the approved variants. */
export function useApproveBatch() {
  return useBankMutation(() => post<BatchView>('/question-bank/approve-batch', {}, true));
}
