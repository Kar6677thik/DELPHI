import { useQuery } from '@tanstack/react-query';

import { getJson } from './client';
import type { components } from './schema';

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
