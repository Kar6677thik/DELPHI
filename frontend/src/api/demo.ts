import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';

import { ADMIN_QUERY_KEY } from './admin';
import { apiFetch, getJson } from './client';
import { type PaymentDraft, type Situation, situationOf } from './phone';
import type { components } from './schema';
import type { JobPage, JobView } from './types';

type Schemas = components['schemas'];

/**
 * The demo story runner (docs/16 §2 "Admin and jobs", docs/14 §10, #101):
 * `POST /admin/demo/scenarios/{story}/run` queues a `DEMO_STORY` job. In `autoplay` the worker
 * plays the story on its own; in `interactive` the job's result is the payment the presenter
 * pays with from the mock phone.
 */

/** The stories that run so far (the server answers 422 for the others). */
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
} as const;

export type StoryName = (typeof STORIES)[number]['name'] | typeof CHASE_STORY.name;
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

/** The job lists under the Admin key: a finished job (a story staged, a reset) changes them. */
const JOB_LISTS_KEY = [...ADMIN_QUERY_KEY, 'jobs'] as const;

/**
 * `GET /jobs/{id}`, read again every second until the job finishes; then the job lists are
 * read again, so what they derive (such as the staged S-3 complaint) follows.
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
    if (finished) void client.invalidateQueries({ queryKey: JOB_LISTS_KEY });
  }, [client, finished, id]);
  return job;
}

/** How many succeeded `DEMO_STORY` jobs are searched for the newest S-3. */
const STAGED_SEARCH_LIMIT = 50;

/**
 * The complaint S-3 staged since the last demo reset, read from the server's jobs (#400
 * review), so it survives leaving Admin and is gone once a reset deletes it: the newest
 * succeeded S-3 job, unless a reset succeeded after it. `loading` until both lists are read.
 */
export function useStagedComplaint(): { complaintId: string | null; loading: boolean } {
  const stories = useQuery({
    queryKey: [...JOB_LISTS_KEY, 'staged', 'DEMO_STORY'],
    queryFn: () =>
      getJson<JobPage>(
        `/jobs?type=DEMO_STORY&status=SUCCEEDED&limit=${String(STAGED_SEARCH_LIMIT)}`,
      ),
  });
  const resets = useQuery({
    queryKey: [...JOB_LISTS_KEY, 'staged', 'DEMO_RESET'],
    queryFn: () => getJson<JobPage>('/jobs?type=DEMO_RESET&status=SUCCEEDED&limit=1'),
  });
  if (!stories.data || !resets.data) {
    return { complaintId: null, loading: true };
  }
  const story = stories.data.items.find((j) => stagedComplaint(j) !== null);
  const reset = resets.data.items[0];
  if (!story || (reset && Date.parse(reset.created_at) > Date.parse(story.created_at))) {
    return { complaintId: null, loading: false };
  }
  return { complaintId: stagedComplaint(story), loading: false };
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

/** The complaint a `DEMO_STORY` job for S-3 filed, from its result; `null` until it succeeds. */
export function stagedComplaint(job: JobView | undefined): string | null {
  if (job?.status !== 'SUCCEEDED' || !isRecord(job.result)) return null;
  const { story, complaint_id: complaintId } = job.result;
  return story === CHASE_STORY.name && typeof complaintId === 'string' ? complaintId : null;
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
