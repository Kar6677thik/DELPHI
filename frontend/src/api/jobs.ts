import { type QueryKey, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';

import { getJson } from './client';
import { isFinished, JOB_POLL_MS } from './demo';
import type { JobView } from './types';

/**
 * A job this page started, read every second until it ends; then the queries under `refresh`
 * are refetched. A page follows its own jobs rather than refetching on every `job.updated`
 * (a SIM_TICK every few seconds). A read that fails (after the query's own retries) stops the
 * polling rather than going on for good: the page shows it with "Check again" (JobFollowAlert),
 * and a read that works resumes it.
 */
export function useFollowedJob(jobId: string | null | undefined, refresh: QueryKey) {
  const client = useQueryClient();
  const job = useQuery({
    queryKey: ['job', jobId],
    queryFn: () => getJson<JobView>(`/jobs/${encodeURIComponent(jobId ?? '')}`),
    enabled: Boolean(jobId),
    refetchInterval: (query) => {
      if (query.state.status === 'error') return false;
      const data = query.state.data;
      return data && isFinished(data) ? false : JOB_POLL_MS;
    },
  });
  const finished = job.data !== undefined && isFinished(job.data);
  useEffect(() => {
    if (finished) void client.invalidateQueries({ queryKey: refresh });
  }, [finished, client, refresh]);
  return job;
}
