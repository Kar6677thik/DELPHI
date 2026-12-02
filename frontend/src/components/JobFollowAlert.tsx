import type { UseQueryResult } from '@tanstack/react-query';

import type { JobView } from '../api/types';
import { ProblemAlert } from './ProblemAlert';

const BUTTON =
  'mt-2 rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';

/**
 * A followed job whose progress could not be read (after the query's own retries). Following
 * stops there rather than polling for good, so this says why and offers to read it again; a read
 * that works picks the following back up (#309 review).
 */
export function JobFollowAlert({ job }: { job: UseQueryResult<JobView> }) {
  if (!job.isError) return null;
  return (
    <div className="mt-3">
      <ProblemAlert error={job.error} title="Could not read the job's progress" />
      <button
        type="button"
        className={BUTTON}
        disabled={job.isFetching}
        onClick={() => {
          void job.refetch();
        }}
      >
        Check again
      </button>
    </div>
  );
}
