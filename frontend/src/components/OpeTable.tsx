import { type OpeEstimate, type OpeView, useOpe } from '../api/learning';
import { ProblemAlert } from './ProblemAlert';

// Stored in UTC, shown in IST (docs/README), whatever the browser's zone.
const WHEN = new Intl.DateTimeFormat('en-IN', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'Asia/Kolkata',
});

/** The policies' names as docs/12 §3 writes them; the logged one is what actually ran. */
const POLICY_NAMES: Record<string, string> = {
  logged: 'Logged policy (what ran)',
};

function bits(value: number): string {
  return `${value >= 0 ? '+' : '−'}${Math.abs(value).toFixed(3)} bits`;
}

/**
 * docs/12 §3: an estimate is a number only with enough support and enough data. Otherwise the
 * row says which: "Unsupported by logged data" or "insufficient data".
 */
export function estimateText(e: OpeEstimate, config: OpeView['config']): string {
  if (e.status === 'UNSUPPORTED') return 'Unsupported by logged data';
  if (e.status === 'INSUFFICIENT_DATA') {
    return `Insufficient data (ESS ${e.ess.toFixed(1)}, needs ${String(config?.min_ess ?? '')})`;
  }
  return e.value === null ? '—' : bits(e.value);
}

function interval(e: OpeEstimate): string {
  if (e.status !== 'OK' || e.ci_low === null || e.ci_high === null) return '—';
  return `${bits(e.ci_low)} to ${bits(e.ci_high)}`;
}

/**
 * The off-policy evaluation table on `/learning` (docs/18 §2, docs/12 §3, FR-LRN-03): what each
 * target policy would have gained on the first active probe, estimated from the logged sessions.
 * The worker computes it in each learning run; the page only reads the newest.
 */
export function OpeTable() {
  const ope = useOpe();
  return (
    <section aria-labelledby="ope-title" className="mt-10 space-y-3">
      <h2 id="ope-title" className="text-[20px] font-semibold">
        Off-policy evaluation
      </h2>
      <p className="max-w-3xl text-[13px] text-muted">
        What each probe-choosing policy would have learnt from a session’s first question, in bits
        of information about the true answer, estimated from the sessions already run.
      </p>
      {ope.isPending ? (
        <p className="text-[14px] text-muted">Loading the evaluation…</p>
      ) : ope.isError ? (
        <ProblemAlert error={ope.error} title="Could not load the off-policy evaluation" />
      ) : ope.data.learning_run_id === null ? (
        <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
          No learning run has built this table yet. Each run builds it.
        </p>
      ) : (
        <Table data={ope.data} />
      )}
    </section>
  );
}

function Table({ data }: { data: OpeView }) {
  const coverage = data.config?.min_support_coverage ?? 0;
  return (
    <div className="space-y-3">
      <div className="overflow-x-auto rounded-md bg-surface px-4 py-5 sm:px-8">
        <table className="w-full text-left text-[14px]">
          <caption className="sr-only">Off-policy evaluation of the first active probe</caption>
          <thead className="text-[12px] text-muted">
            <tr className="border-b border-line">
              <th scope="col" className="py-2 pr-6 font-normal">
                Policy
              </th>
              <th scope="col" className="py-2 pr-6 font-normal">
                Estimated gain
              </th>
              <th scope="col" className="py-2 pr-6 font-normal">
                95% interval
              </th>
              <th scope="col" className="py-2 pr-6 text-right font-normal">
                Effective sample size
              </th>
              <th scope="col" className="py-2 text-right font-normal">
                Support coverage
              </th>
            </tr>
          </thead>
          <tbody>
            {data.estimates.map((e) => (
              <tr key={e.policy} className="border-b border-line last:border-0">
                <th scope="row" className="py-3 pr-6 font-normal">
                  {POLICY_NAMES[e.policy] ?? e.policy}
                </th>
                <td className={`py-3 pr-6 ${e.status === 'OK' ? 'figure text-ink' : 'text-muted'}`}>
                  {estimateText(e, data.config)}
                </td>
                <td className="figure py-3 pr-6 text-soft">{interval(e)}</td>
                <td className="figure py-3 pr-6 text-right text-soft">{e.ess.toFixed(1)}</td>
                <td className="figure py-3 text-right text-soft">
                  {`${String(Math.round(e.support_coverage * 100))}%`}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-[13px] text-muted">
        {data.computed_at &&
          `Built by the learning run of ${WHEN.format(new Date(data.computed_at))} IST, `}
        from {data.rounds} labelled sessions’ first active probes ({data.left_out} left out: no
        exploration, not finished, or a label the session’s belief lacks
        {data.rebuild_mismatch > 0 &&
          `; ${String(data.rebuild_mismatch)} whose rebuilt exploration set disagreed with its log`}
        ). A policy is unsupported below {Math.round(coverage * 100)}% support coverage.
      </p>
      {data.pending_targets.length > 0 && (
        <p className="text-[13px] text-muted">
          Not in this table yet: {data.pending_targets.join(', ')}.
        </p>
      )}
    </div>
  );
}
