import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { apiFetch, getJson } from './client';
import { isFinished, JOB_POLL_MS } from './demo';
import type { components } from './schema';
import type { JobView } from './types';

type Schemas = components['schemas'];

/** `GET /evaluations/{id}`: one run with every policy's metrics and their CIs (docs/22). */
export type EvaluationView = Schemas['EvaluationView'];
export type EvaluationSummary = Schemas['EvaluationSummary'];
export type EvaluationPage = Schemas['EvaluationPage'];
export type EvaluationRequest = Schemas['EvaluationRequest'];
/** A metric's value and 95% CI: a number, "inf" (an unresolved hold) or null (undefined). */
export type Estimate = Schemas['EstimateView'];
export type EstimateNumber = Estimate['value'];

/** Every evaluation query sits under this key: a request, and a finished run, refresh them all. */
export const EVALUATION_QUERY_KEY = ['evaluations'] as const;

/** Runs a page of `GET /evaluations` holds. */
export const EVALUATION_PAGE = 20;

/**
 * The runs, newest first, a page at a time: the page's "Load older runs" follows `next_cursor`
 * (docs/16), so every stored run can be chosen (#342).
 */
export function useEvaluations() {
  return useInfiniteQuery({
    queryKey: [...EVALUATION_QUERY_KEY, 'list'],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ limit: String(EVALUATION_PAGE) });
      if (pageParam) params.set('cursor', pageParam);
      return getJson<EvaluationPage>(`/evaluations?${params.toString()}`);
    },
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
}

export function useEvaluation(id: string | undefined) {
  return useQuery({
    queryKey: [...EVALUATION_QUERY_KEY, 'run', id],
    queryFn: () => getJson<EvaluationView>(`/evaluations/${encodeURIComponent(id ?? '')}`),
    enabled: id !== undefined,
  });
}

/** `POST /evaluations` (admin): queues `RUN_EVALUATION`; 409 while one runs. */
export function useRunEvaluation() {
  const client = useQueryClient();
  return useMutation({
    // Every field has a server-side default (docs/16): the profile `test`, all five policies,
    // the replay seed 7.
    mutationFn: async (request: Partial<EvaluationRequest>): Promise<JobView> => {
      const response = await apiFetch('/evaluations', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          // docs/16 §1: a retried request with the same key starts one run, not two.
          'Idempotency-Key': crypto.randomUUID(),
        },
        body: JSON.stringify(request),
      });
      return (await response.json()) as JobView;
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: EVALUATION_QUERY_KEY });
    },
  });
}

/** The markdown report's URL (docs/22 §6), served as `evaluation-<profile>-<date>.md`. */
export function reportUrl(id: string): string {
  return `/api/v1/evaluations/${encodeURIComponent(id)}/report`;
}

/**
 * The run's job, read every second until it ends. A read that keeps failing (after the query's
 * own retries) stops the polling: the page shows why, with "Check again" (`JobFollowAlert`),
 * rather than polling for good or saying nothing (#331 review).
 */
export function useEvaluationJob(jobId: string | null) {
  return useQuery({
    queryKey: [...EVALUATION_QUERY_KEY, 'job', jobId],
    queryFn: () => getJson<JobView>(`/jobs/${encodeURIComponent(jobId ?? '')}`),
    enabled: jobId !== null,
    refetchInterval: (query) => {
      if (query.state.status === 'error') return false;
      const data = query.state.data;
      return data && isFinished(data) ? false : JOB_POLL_MS;
    },
  });
}
