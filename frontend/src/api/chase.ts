import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { ApiError, apiFetch } from './client';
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

/** Posts one action on a chase. The key is the caller's: a retry of the same action reuses it. */
async function act(id: string, path: string, body: unknown, key: string): Promise<ChaseView> {
  const response = await apiFetch(`/chase/operations/${encodeURIComponent(id)}/${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
    body: JSON.stringify(body),
  });
  return (await response.json()) as ChaseView;
}

/** Close the chase by hand (docs/10 §5 step 7). Read again afterwards, like an approval. */
export function useCloseChase(id: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (key: string) => act(id, 'close', {}, key),
    onSettled: () => client.invalidateQueries({ queryKey: chaseQueryKey(id) }),
  });
}

export interface LienRelease {
  lienId: string;
  reason: string;
  key: string;
}

/** Release a placed lien, with the reason (docs/05 §6). Read again afterwards, as above. */
export function useReleaseLien(id: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ lienId, reason, key }: LienRelease) => {
      const body: Schemas['ReleaseLien'] = { reason };
      return act(id, `liens/${encodeURIComponent(lienId)}/release`, body, key);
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

/**
 * `POST /chase/operations {case_id}` (docs/10 §1 "Manual", #519): chase a disposed RELEASE case's
 * executed payment. The server refuses any other case (409). The key is the caller's, so a retry
 * after a lost answer starts one operation.
 */
export function useStartChaseFromCase(caseId: string) {
  return useMutation({
    mutationFn: async (key: string) => {
      const body: Schemas['StartChase'] = { case_id: caseId };
      const response = await apiFetch('/chase/operations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body),
      });
      return (await response.json()) as ChaseView;
    },
  });
}

// The refusal's detail names the OPEN chase: "… already has an open chase (operation <id>) …"
// (docs/10 §1). The problem has no field for it, so it is read from the text.
const REFUSED_BY = /\(operation ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)/i;

/**
 * The OPEN chase a refused start names (409, docs/10 §1, #448), or null: any other error, and the
 * 409 for a start still waiting on another one (it names none).
 */
export function refusingChaseId(error: unknown): string | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  return REFUSED_BY.exec(error.problem?.detail ?? '')?.[1] ?? null;
}
