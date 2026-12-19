import { useState } from 'react';
import { useNavigate } from 'react-router';

import { ApiError } from '../api/client';
import { useStartChaseFromCase } from '../api/chase';
import type { CaseDetail } from '../api/types';
import { ProblemAlert } from '../components/ProblemAlert';
import { RoleGate } from '../components/RoleGate';

/**
 * docs/10 §1 "Manual": a disposed RELEASE case whose payment executed can start a chase. The
 * bank let the money go, and it later turned out to be fraud. A CONFIRM_FRAUD case never can:
 * its payment was cancelled when it was disposed.
 */
export function canStartChase(detail: CaseDetail): boolean {
  return (
    detail.status === 'DISPOSED' &&
    detail.disposition === 'RELEASE' &&
    detail.subject_payment_status === 'EXECUTED'
  );
}

/**
 * "Start chase" on the case console (docs/18 §2 `/cases/:id`, #519), with `chase:write`. It asks
 * for confirmation, then opens the new chase. A refusal shows its message and reloads the case.
 */
export function StartChasePanel({
  detail,
  reload,
}: {
  detail: CaseDetail;
  reload: () => Promise<unknown>;
}) {
  if (!canStartChase(detail)) return null;
  return (
    <RoleGate permission="chase:write">
      <StartChase caseId={detail.id} reload={reload} />
    </RoleGate>
  );
}

/** The server answered with a refusal (4xx), so the start did not happen. */
export function refused(error: unknown): boolean {
  return error instanceof ApiError && error.status < 500;
}

function StartChase({ caseId, reload }: { caseId: string; reload: () => Promise<unknown> }) {
  const start = useStartChaseFromCase(caseId);
  const navigate = useNavigate();
  // The key of the start being confirmed: a retry after a lost answer sends the same one.
  const [key, setKey] = useState<string | null>(null);
  return (
    <section aria-labelledby="start-chase-title" className="space-y-2 text-sm">
      <h2 id="start-chase-title" className="text-lg font-semibold">
        Chase the money
      </h2>
      <p className="text-slate-600">
        This payment was released and executed. If it has since turned out to be fraud, a chase
        traces where the money went and lets you freeze what is left.
      </p>
      {key === null ? (
        <button
          type="button"
          className={SECONDARY}
          onClick={() => {
            start.reset();
            setKey(crypto.randomUUID());
          }}
        >
          Start chase
        </button>
      ) : (
        <div role="group" aria-label="Confirm the start" className="space-y-2">
          <p>
            Start a chase from this case's payment? The money is traced now, and nothing is frozen
            until you approve liens on the chase page.
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              className={PRIMARY}
              disabled={start.isPending}
              onClick={() => {
                start.mutate(key, {
                  onSuccess: (chase) => {
                    void navigate(`/chase/${chase.id}`);
                  },
                  onError: (error) => {
                    // A refusal (4xx) is an answer: the next start is a new request. A lost
                    // answer (network, 5xx) may have started the chase, so a retry sends the
                    // same key and gets that chase back, not a second one (#554 review).
                    if (refused(error)) setKey(null);
                    void reload();
                  },
                });
              }}
            >
              {start.isPending ? 'Starting…' : 'Yes, start it'}
            </button>
            <button
              type="button"
              className={SECONDARY}
              disabled={start.isPending}
              onClick={() => {
                start.reset();
                setKey(null);
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      {start.isError && (
        <div className="max-w-xl">
          <ProblemAlert error={start.error} title="Could not start the chase" />
        </div>
      )}
    </section>
  );
}

const PRIMARY =
  'rounded-full bg-ink px-4 py-2 text-[13px] font-semibold text-ground hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-2 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';
