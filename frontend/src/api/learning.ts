import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { apiFetch, getJson } from './client';
import { useFollowedJob } from './jobs';
import type { components } from './schema';
import type { JobView, KbVersionView } from './types';

type Schemas = components['schemas'];

/** `GET /learning/trace-analytics`: docs/09 §5's investigator trace analytics (#122). */
export type TraceAnalytics = Schemas['TraceAnalyticsView'];
export type HeatmapCell = Schemas['HeatmapCellView'];

/** Every Learning page query sits under this key. */
export const LEARNING_QUERY_KEY = ['learning'] as const;

/** The windows the page offers, in days (the api takes 1–365). */
export const TRACE_WINDOWS = [7, 30, 90] as const;
export type TraceWindow = (typeof TRACE_WINDOWS)[number];
export const DEFAULT_TRACE_WINDOW: TraceWindow = 30;

// The api caches each window for 60 s (docs/12 §6), so a sooner refetch shows the same figures.
const TRACE_STALE_MS = 60_000;

export function useTraceAnalytics(days: TraceWindow) {
  return useQuery({
    queryKey: [...LEARNING_QUERY_KEY, 'trace-analytics', days],
    queryFn: () => getJson<TraceAnalytics>(`/learning/trace-analytics?days=${String(days)}`),
    staleTime: TRACE_STALE_MS,
  });
}

// ------------------------------------------------------- off-policy evaluation (docs/12 §3)

/** `GET /learning/ope`: the newest learning run's OPE table (#521). */
export type OpeView = Schemas['OpeView'];
export type OpeEstimate = Schemas['OpeEstimateView'];

/**
 * The table a learning run built. It sits under the runs' key, so a run that ends (which builds
 * a new table) refreshes it too.
 */
export function useOpe() {
  return useQuery({
    queryKey: [...LEARNING_QUERY_KEY, 'runs', 'ope'],
    queryFn: () => getJson<OpeView>('/learning/ope'),
  });
}

/** `GET /learning/probe-yield`: the daily yields and their drift alerts (docs/12 §5, #356). */
export type ProbeYield = Schemas['ProbeYieldView'];

export function useProbeYield() {
  return useQuery({
    queryKey: [...LEARNING_QUERY_KEY, 'probe-yield'],
    queryFn: () => getJson<ProbeYield>('/learning/probe-yield'),
  });
}

// ---------------------------------------------------------------- learning runs (docs/12 §2)

/** A row of `GET /learning/runs`: a run without its report's rows (#520). */
export type LearningRunSummary = Schemas['LearningRunSummaryView'];

/** Everything about the runs sits under this key: a run that ended, or a decision, refreshes it. */
export const LEARNING_RUNS_KEY = [...LEARNING_QUERY_KEY, 'runs'] as const;

/** Runs per page of the list. */
export const RUN_PAGE_SIZE = 20;

/** The learning runs, newest first, a page at a time. */
export function useLearningRuns() {
  return useInfiniteQuery({
    queryKey: [...LEARNING_RUNS_KEY, 'list'],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams({ limit: String(RUN_PAGE_SIZE) });
      if (pageParam) params.set('cursor', pageParam);
      return getJson<Schemas['LearningRunPage']>(`/learning/runs?${params.toString()}`);
    },
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
}

/** A likelihood row a run changed: P(outcome | hypothesis) before and after. */
export interface ChangedRow {
  source: string;
  hypothesis: string;
  oldMean: number[];
  newMean: number[];
  klBits: number;
  observations: number;
}

/** What the page shows of a run's diff report (docs/12 §2). */
export interface RunReport {
  skipped: number;
  rowsChanged: number;
  topRows: ChangedRow[];
  selectionBiasNote: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function numbers(value: unknown): number[] {
  return Array.isArray(value) ? value.filter((v): v is number => typeof v === 'number') : [];
}

function count(value: unknown): number {
  return typeof value === 'number' ? value : 0;
}

/**
 * Reads `LearningRunView.report`. The api types it as an open object, so each field is checked
 * here rather than cast; a malformed row is skipped.
 */
export function parseRunReport(report: Record<string, unknown>): RunReport {
  const rows = Array.isArray(report.top_rows) ? report.top_rows : [];
  return {
    skipped: count(report.skipped),
    rowsChanged: count(report.rows_changed),
    topRows: rows.flatMap((r): ChangedRow[] =>
      isRecord(r) && typeof r.source === 'string' && typeof r.hypothesis === 'string'
        ? [
            {
              source: r.source,
              hypothesis: r.hypothesis,
              oldMean: numbers(r.old_mean),
              newMean: numbers(r.new_mean),
              klBits: count(r.kl_bits),
              observations: count(r.observations_added),
            },
          ]
        : [],
    ),
    selectionBiasNote:
      typeof report.selection_bias_note === 'string' ? report.selection_bias_note : '',
  };
}

/** One run's diff report, read when it is opened. A stored report never changes. */
export function useRunReport(id: string) {
  return useQuery({
    queryKey: [...LEARNING_QUERY_KEY, 'run-report', id],
    queryFn: () => getJson<Schemas['LearningRunView']>(`/learning/runs/${encodeURIComponent(id)}`),
    staleTime: Infinity,
    select: (run) => parseRunReport(run.report),
  });
}

async function post<T>(path: string, body: unknown, key?: string): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (key !== undefined) headers['Idempotency-Key'] = key;
  const response = await apiFetch(path, { method: 'POST', headers, body: JSON.stringify(body) });
  return (await response.json()) as T;
}

/**
 * `POST /learning/runs` (`fde`): queue `RUN_LEARNING`. The key is the caller's, so a retry after
 * a lost answer starts one run; 409 while another run is queued or running.
 */
export function useStartLearningRun() {
  return useMutation({ mutationFn: (key: string) => post<JobView>('/learning/runs', {}, key) });
}

/** The run this page started, followed until it ends; then the runs are read again. */
export function useFollowLearningRun(jobId: string | undefined) {
  return useFollowedJob(jobId, LEARNING_RUNS_KEY);
}

export type CandidateDecision =
  { action: 'promote'; overrideReason: string | null } | { action: 'reject' };

/**
 * Promote a run's candidate to the KB in use, or reject it (docs/12 §2). Worked or not, the runs
 * and the KB are read again before the buttons come back.
 */
export function useDecideCandidate(versionId: number) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (decision: CandidateDecision) =>
      post<KbVersionView>(
        `/kb/versions/${String(versionId)}/${decision.action}`,
        decision.action === 'promote' ? { override_reason: decision.overrideReason } : {},
      ),
    onSettled: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: LEARNING_RUNS_KEY }),
        client.invalidateQueries({ queryKey: ['kb'] }),
      ]),
  });
}
