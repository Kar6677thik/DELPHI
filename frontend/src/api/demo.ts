import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';

import { ADMIN_QUERY_KEY } from './admin';
import { apiFetch, getJson } from './client';
import { useStatus } from './overview';
import {
  PHONE_QUERY_KEY,
  type PaymentDraft,
  type Situation,
  situationOf,
  usePersonas,
} from './phone';
import type { components } from './schema';
import type { JobView } from './types';

type Schemas = components['schemas'];

/**
 * The demo story runner (docs/16 §2 "Admin and jobs", docs/14 §10, #101):
 * `POST /admin/demo/scenarios/{story}/run` queues a `DEMO_STORY` job. In `autoplay` the worker
 * plays the story on its own; in `interactive` the job's result is the payment the presenter
 * pays with from the mock phone.
 */

/** The stories the phone can play too. */
export const STORIES = [
  { name: 'S1', title: 'S-1 Kamala', note: 'A digital-arrest call: ₹4,80,000 to a new payee.' },
  { name: 'S2', title: 'S-2 Arjun', note: 'A genuine hospital bill, from a new phone.' },
] as const;

/**
 * S-3 (docs/10 §8, #116) is not played on the phone: the job stages Ravi's released payment,
 * Ring-7's onward moves and his complaint, and an investigator starts the chase from it.
 */
export const CHASE_STORY = {
  name: 'S3',
  title: 'S-3 Ravi',
  note: 'An investment scam: ₹3,00,000 already released, then a 1930 complaint.',
  /** The persona whose complaint the story files (`sim/config/personas.yaml` S3). */
  victim: 'RAVI',
} as const;

/**
 * S-4 (docs/11 §7, docs/14 §10, #119) runs in steps, each the one the KB's state calls for: the
 * victims' collect-refund payments, then sessions for a draft in shadow, then, once the typology
 * is promoted, one fresh payment.
 */
export const REVEAL_STORY = {
  name: 'S4',
  title: 'S-4 The reveal',
  note: 'Collect-refund scams KB v1 has no typology for. Each run plays the next step: the 15 victims pay; with a draft in shadow, 12 sessions for the shadow; once it is promoted, one fresh payment.',
} as const;

export type StoryName =
  (typeof STORIES)[number]['name'] | typeof CHASE_STORY.name | typeof REVEAL_STORY.name;

/** The S-4 step a finished job played, and how many sessions it started. */
export interface RevealOutcome {
  step: 'VICTIMS' | 'SHADOW' | 'FRESH';
  sessions: number;
}

const REVEAL_STEPS: ReadonlySet<string> = new Set(['VICTIMS', 'SHADOW', 'FRESH']);

export function revealOutcome(job: JobView | undefined): RevealOutcome | null {
  if (job?.status !== 'SUCCEEDED' || !isRecord(job.result)) return null;
  const { step, session_ids: sessions } = job.result;
  if (typeof step !== 'string' || !REVEAL_STEPS.has(step) || !Array.isArray(sessions)) {
    return null;
  }
  return { step: step as RevealOutcome['step'], sessions: sessions.length };
}
export type StoryMode = Schemas['StoryRunRequest']['mode'];

/** How often an unfinished job is read again, in milliseconds. */
export const JOB_POLL_MS = 1000;

const FINISHED: ReadonlySet<JobView['status']> = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED']);

export function isFinished(job: JobView): boolean {
  return FINISHED.has(job.status);
}

export function useRunStory() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ story, mode }: { story: StoryName; mode: StoryMode }) => {
      const body: Schemas['StoryRunRequest'] = { mode };
      const response = await apiFetch(`/admin/demo/scenarios/${story}/run`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          // docs/16 §1: a retried request with the same key starts one job, not two.
          'Idempotency-Key': crypto.randomUUID(),
        },
        body: JSON.stringify(body),
      });
      return (await response.json()) as JobView;
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: ADMIN_QUERY_KEY });
    },
  });
}

/** What a finished job (a story staged, a reset) can change: the job lists and the S-3 state. */
const JOB_LISTS_KEY = [...ADMIN_QUERY_KEY, 'jobs'] as const;
/** S-3's complaint state: a finished job and a `chase.updated` event both refresh it. */
export const STORY_STATE_KEY = [...ADMIN_QUERY_KEY, 'story-state'] as const;

/**
 * `GET /jobs/{id}`, read again every second until the job finishes; then what it may have
 * changed is read again (the job lists, the staged S-3 complaint).
 */
export function useJob(id: string | null) {
  const client = useQueryClient();
  const job = useQuery({
    queryKey: [...ADMIN_QUERY_KEY, 'job', id],
    queryFn: () => getJson<JobView>(`/jobs/${encodeURIComponent(id ?? '')}`),
    enabled: id !== null,
    refetchInterval: (query) => {
      const data = query.state.data;
      return data && isFinished(data) ? false : JOB_POLL_MS;
    },
  });
  const finished = job.data !== undefined && isFinished(job.data);
  useEffect(() => {
    if (!finished) return;
    void client.invalidateQueries({ queryKey: JOB_LISTS_KEY });
    void client.invalidateQueries({ queryKey: STORY_STATE_KEY });
  }, [client, finished, id]);
  return job;
}

/** `GET /chase/complaints` (docs/16): a complaint, with the chase started from it if any. */
export type FiledComplaint = Schemas['ComplaintView'];

/** Where S-3 stands, from the bank's complaints (#403), not from the job history. */
export type ChaseStoryState =
  | { kind: 'loading' }
  | { kind: 'error'; error: unknown; retry: () => void }
  | { kind: 'none' }
  | { kind: 'staged'; complaint: FiledComplaint }
  | { kind: 'chased'; complaint: FiledComplaint; operationId: string };

/**
 * S-3's state (docs/10 §8): the victim's newest complaint. None until the story is staged (and
 * again after a demo reset deletes it); staged until an investigator starts its chase; then
 * chased, with that operation.
 */
export function useChaseStoryState(): ChaseStoryState {
  const client = useQueryClient();
  const personas = usePersonas();
  const datasetReady = useStatus().data?.dataset_ready ?? false;
  const noPersonas = personas.data?.length === 0;
  // Read before seeding, the personas are []: read them again once the dataset exists, so the
  // seed-then-stage flow works without a reload (#405 review).
  useEffect(() => {
    if (datasetReady && noPersonas) {
      void client.invalidateQueries({ queryKey: [...PHONE_QUERY_KEY, 'personas'] });
    }
  }, [client, datasetReady, noPersonas]);
  const victim = personas.data?.find((p) => p.persona_key === CHASE_STORY.victim)?.customer_id;
  const complaints = useQuery({
    queryKey: [...STORY_STATE_KEY, CHASE_STORY.name, victim],
    queryFn: () =>
      getJson<readonly FiledComplaint[]>(
        `/chase/complaints?victim_customer_id=${encodeURIComponent(victim ?? '')}&limit=1`,
      ),
    enabled: victim !== undefined,
  });
  // A failed read is an error whatever the cache holds (#408): a cached empty list would offer
  // "Stage the story" for a story already staged. The row holds "Start chase"'s request and its
  // idempotency key above this state, so they outlive the error (AdminPage's ChaseStory).
  const failed = personas.isError ? personas : complaints.isError ? complaints : null;
  if (failed) {
    return {
      kind: 'error',
      error: failed.error,
      retry: () => {
        void failed.refetch();
      },
    };
  }
  if (personas.isPending) return { kind: 'loading' };
  if (victim === undefined) return { kind: 'none' }; // no personas seeded: nothing to stage yet
  if (!complaints.data) return { kind: 'loading' };
  const [complaint] = complaints.data;
  if (!complaint) return { kind: 'none' };
  return complaint.operation_id === null
    ? { kind: 'staged', complaint }
    : { kind: 'chased', complaint, operationId: complaint.operation_id };
}

/** An interactive story, staged on the phone: who pays, what, and around them. */
export interface StagedStory {
  story: string;
  customerId: string;
  payment: PaymentDraft;
  situation: Situation;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/**
 * The payment an interactive `DEMO_STORY` job staged, from its result; `null` until it
 * succeeds. The story's scripted telemetry sets where "Around the customer" starts (S-1 is on a
 * call with an unknown number), and the presenter can still change it.
 */
export function stagedStory(job: JobView | undefined): StagedStory | null {
  if (job?.status !== 'SUCCEEDED' || !isRecord(job.result)) return null;
  const { story, mode, customer_id: customerId, payment } = job.result;
  if (mode !== 'interactive' || typeof story !== 'string' || typeof customerId !== 'string') {
    return null;
  }
  if (!isRecord(payment)) return null;
  const { telemetry, ...draft } = payment as unknown as PaymentDraft & {
    telemetry?: Schemas['TelemetryIn'];
  };
  return { story, customerId, payment: draft, situation: situationOf(telemetry) };
}

/**
 * `POST /admin/demo/reset` (docs/16 §2, docs/14 §10): queues `DEMO_RESET`, which puts the bank
 * back to the moment after the seed. 409 without a dataset or while a reset is under way.
 */
export function useResetDemo() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      const response = await apiFetch('/admin/demo/reset', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          // docs/16 §1: a retried request with the same key starts one reset, not two.
          'Idempotency-Key': crypto.randomUUID(),
        },
        body: '{}',
      });
      return (await response.json()) as JobView;
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: ADMIN_QUERY_KEY });
    },
  });
}

/** What a finished reset did, from its job's result (`null` until it succeeds). */
export interface ResetOutcome {
  /** Another reset held the lock: this one did nothing. */
  skipped: boolean;
  rowsDeleted: number;
  accountsRestored: number;
  /** A KB version changed: the api and the worker load the ACTIVE KB only at start-up. */
  restartNeeded: boolean;
}

export function resetOutcome(job: JobView | undefined): ResetOutcome | null {
  if (job?.status !== 'SUCCEEDED' || !isRecord(job.result)) return null;
  const { skipped, deleted, accounts_restored: restored, restart_needed: restart } = job.result;
  const rows = isRecord(deleted)
    ? Object.values(deleted).reduce<number>((sum, n) => sum + (typeof n === 'number' ? n : 0), 0)
    : 0;
  return {
    skipped: skipped !== undefined && skipped !== null && skipped !== false,
    rowsDeleted: rows,
    accountsRestored: typeof restored === 'number' ? restored : 0,
    restartNeeded: restart === true,
  };
}
