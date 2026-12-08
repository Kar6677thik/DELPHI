import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { apiFetch } from './client';
import type { components } from './schema';

type Schemas = components['schemas'];

/** `GET /chase/operations/{id}` (docs/16 `ChaseView`). */
export type ChaseView = Schemas['ChaseView'];
/** An account still holding traced money, with its score (docs/10 §4). */
export type ChaseCandidate = Schemas['CandidateView'];
export type ChaseLien = Schemas['LienView'];
export type ChaseTicket = Schemas['TicketView'];
export type ChaseGraph = Schemas['GraphView'];
export type ChaseGraphNode = Schemas['GraphNodeView'];
export type ChaseGraphEdge = Schemas['GraphEdgeView'];

/** Every chase query sits under this key, so a `chase.*` event refreshes them all. */
export const CHASE_ROOT_KEY = ['chase'] as const;

export function chaseQueryKey(id: string) {
  return [...CHASE_ROOT_KEY, 'operation', id] as const;
}

/** A chase operation: its candidates, liens and tickets. */
export function useChase(id: string) {
  return useQuery({
    queryKey: chaseQueryKey(id),
    queryFn: async () =>
      (await (await apiFetch(`/chase/operations/${encodeURIComponent(id)}`)).json()) as ChaseView,
  });
}

/** One approval request: the candidates and its `Idempotency-Key`. A retry of the same
 * approval sends the same key and payload, so a response that was lost is answered once. */
export interface Approval {
  candidateIds: readonly string[];
  key: string;
}

/**
 * Approve liens on the selected candidates (docs/10 §5, FR-CHS-04): only a person does this.
 * The operation is read again afterwards, rather than taken from the answer: an SSE-triggered
 * read may already hold newer state, and a 409 means the screen is out of date.
 */
export function useApproveLiens(id: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ candidateIds, key }: Approval) => {
      const response = await apiFetch(`/chase/operations/${encodeURIComponent(id)}/liens`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          // docs/16 §1: a retried approval with the same key is answered once.
          'Idempotency-Key': key,
        },
        body: JSON.stringify({ candidate_ids: candidateIds }),
      });
      return (await response.json()) as ChaseView;
    },
    onSettled: () => client.invalidateQueries({ queryKey: chaseQueryKey(id) }),
  });
}

/**
 * `POST /chase/operations` (docs/10 §1, FR-CHS-01): trace a complaint's money. Only a person
 * starts a chase (docs/10 §8). The key is the caller's, so a retry starts one operation.
 */
export function useStartChase() {
  return useMutation({
    mutationFn: async ({ complaintId, key }: { complaintId: string; key: string }) => {
      const body: Schemas['StartChase'] = { complaint_id: complaintId };
      const response = await apiFetch('/chase/operations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body),
      });
      return (await response.json()) as ChaseView;
    },
  });
}
