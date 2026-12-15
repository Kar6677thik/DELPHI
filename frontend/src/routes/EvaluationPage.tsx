import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';

import { isFinished } from '../api/demo';
import {
  EVALUATION_QUERY_KEY,
  type Estimate,
  type EstimateNumber,
  type EvaluationSummary,
  type EvaluationView,
  reportUrl,
  useEvaluation,
  useEvaluations,
  useEvaluationJob,
  useRunEvaluation,
} from '../api/evaluation';
import { EvaluationCharts } from '../components/EvaluationCharts';
import { JobFollowAlert } from '../components/JobFollowAlert';
import { ProblemAlert } from '../components/ProblemAlert';
import { RoleGate } from '../components/RoleGate';
import { formatPaise } from '../components/MoneyText';

const PERCENT = 100;

type Kind = 'rupees' | 'share' | 'minutes' | 'number';

/** docs/22 §4, in its order: the metric, its row label, and how it is shown (as the report). */
export const ROWS: readonly (readonly [string, string, Kind])[] = [
  ['fraud_prevented_paise', 'Fraud ₹ prevented', 'rupees'],
  ['fraud_recall_count', 'Fraud recall (count)', 'share'],
  ['fraud_recall_amount', 'Fraud recall (₹)', 'share'],
  ['coercion_catch_rate', 'Coercion catch rate', 'share'],
  ['genuine_hold_rate', 'Genuine-hold rate', 'share'],
  ['genuine_hold_rate_vulnerable', 'Genuine-hold rate (vulnerable)', 'share'],
  ['hold_resolution_minutes_median', 'Median hold resolution time', 'minutes'],
  ['hold_resolution_minutes_p90', 'p90 hold resolution time', 'minutes'],
  ['friction_per_fraud_paise_prevented', 'Friction cost per fraud ₹ prevented', 'number'],
  ['active_probes_per_genuine_payment', 'Active probes per genuine payment', 'number'],
  ['label_coverage_held', 'Label coverage (held, 7 days)', 'share'],
  [
    'uncertainty_reduced_bits_per_investigator_minute',
    'Uncertainty reduced per investigator minute (bits)',
    'number',
  ],
  ['dd_pack_completeness', 'Due-diligence completeness', 'share'],
  ['typology_attribution_accuracy', 'Typology attribution accuracy', 'share'],
];
const HEADLINE = ['B1', 'B2', 'DELPHI'];
const ABLATIONS = ['DELPHI-myopic', 'DELPHI-no-active'];
const INFO_YIELD = 'info_yield_bits[';

/** One figure as the report shows it: "n/a" when undefined, "∞" for an unresolved hold. */
export function figure(value: EstimateNumber, kind: Kind): string {
  if (value === null) return 'n/a';
  if (value === 'inf') return '∞';
  switch (kind) {
    case 'rupees':
      return formatPaise(Math.round(value)).replace(/\.\d\d$/, '');
    case 'share':
      return `${(value * PERCENT).toFixed(1)}%`;
    case 'minutes':
      return `${value.toFixed(1)} min`;
    case 'number':
      return Number(value.toPrecision(3)).toString();
  }
}

/** A cell: the value and its 95% CI, "value [low, high]". */
export function cell(estimate: Estimate | undefined, kind: Kind): string {
  if (estimate?.value === undefined || estimate.value === null) return 'n/a';
  if (estimate.low === null || estimate.high === null) return figure(estimate.value, kind);
  return `${figure(estimate.value, kind)} [${figure(estimate.low, kind)}, ${figure(estimate.high, kind)}]`;
}

/** A cell as two lines: the value, then its 95% CI in smaller grey figures. */
function Cell({ estimate, kind }: { estimate: Estimate | undefined; kind: Kind }) {
  if (estimate?.value === undefined || estimate.value === null) {
    return <span className="text-muted">n/a</span>;
  }
  const hasCi = estimate.low !== null && estimate.high !== null;
  return (
    <>
      <span className="block text-ink">{figure(estimate.value, kind)}</span>
      {hasCi && (
        <span className="mt-0.5 block text-[12px] text-muted">
          {figure(estimate.low, kind)} – {figure(estimate.high, kind)}
        </span>
      )}
    </>
  );
}

function ResultsTable({
  run,
  policies,
  caption,
}: {
  run: EvaluationView;
  policies: readonly string[];
  caption: string;
}) {
  const shown = policies.filter((p) => p in run.metrics);
  if (shown.length === 0) return null;
  return (
    <div className="overflow-x-auto rounded-md bg-surface px-8 py-5">
      <table className="w-full min-w-[760px] text-left text-[14px]">
        <caption className="sr-only">{caption}</caption>
        <thead className="text-[12px] text-muted">
          <tr className="border-b border-line">
            <th scope="col" className="py-2 pr-6 font-normal">
              Metric
            </th>
            {shown.map((p) => (
              <th
                key={p}
                scope="col"
                className={`py-2 pr-6 text-right ${p === 'DELPHI' ? 'font-semibold text-ink' : 'font-normal'}`}
              >
                {p}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {ROWS.map(([key, label, kind]) => (
            <tr key={key} className="border-b border-line last:border-0">
              <th scope="row" className="py-3 pr-6 align-top font-normal text-ink">
                {label}
              </th>
              {shown.map((p) => (
                <td key={p} className="figure py-3 pr-6 text-right align-top whitespace-nowrap">
                  <Cell estimate={run.metrics[p]?.[key]} kind={kind} />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ProbeYields({ run }: { run: EvaluationView }) {
  const delphi = run.metrics.DELPHI ?? {};
  const yields = Object.keys(delphi)
    .filter((k) => k.startsWith(INFO_YIELD))
    .sort();
  if (yields.length === 0) return null;
  return (
    <section aria-labelledby="yield-title">
      <h2 id="yield-title" className="text-[16px] font-semibold">
        Information yield per probe (DELPHI)
      </h2>
      <div className="mt-3 overflow-x-auto rounded-md bg-surface px-8 py-5">
        <table className="w-full text-left text-[14px]">
          <caption className="sr-only">Bits of information each probe yielded</caption>
          <thead className="text-[12px] text-muted">
            <tr className="border-b border-line">
              <th scope="col" className="py-2 pr-6 font-normal">
                Probe
              </th>
              <th scope="col" className="py-2 text-right font-normal">
                Bits
              </th>
            </tr>
          </thead>
          <tbody>
            {yields.map((k) => (
              <tr key={k} className="border-b border-line last:border-0">
                <th scope="row" className="py-3 pr-6 font-mono font-normal text-soft">
                  {k.slice(INFO_YIELD.length, -1)}
                </th>
                <td className="figure py-3 text-right text-ink">{cell(delphi[k], 'number')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function RunDetail({ id }: { id: string }) {
  const run = useEvaluation(id);
  if (run.isPending) return <p className="text-[14px] text-muted">Loading the results…</p>;
  if (run.isError) return <ProblemAlert error={run.error} title="Could not load the results" />;
  const data = run.data;
  return (
    <div className="space-y-6">
      <p className="text-[13px] text-muted">
        The <span className="text-soft">{data.profile}</span> profile (dataset seed{' '}
        {data.dataset_seed}), replay seed {data.seed}. Each cell is the value and its 95%
        cluster-bootstrap CI over customers.{' '}
        <a
          href={reportUrl(data.id)}
          className="text-ink underline decoration-control underline-offset-4 hover:decoration-soft"
        >
          Download the report (markdown)
        </a>
      </p>
      <ResultsTable run={data} policies={HEADLINE} caption="Results: B1, B2 and DELPHI" />
      {ABLATIONS.some((p) => p in data.metrics) && (
        <section aria-labelledby="ablations-title" className="space-y-3">
          <h2 id="ablations-title" className="text-[16px] font-semibold">
            Ablations
          </h2>
          <ResultsTable run={data} policies={ABLATIONS} caption="Results: DELPHI's ablations" />
        </section>
      )}
      <EvaluationCharts run={data} policies={[...HEADLINE, ...ABLATIONS]} />
      <ProbeYields run={data} />
      <section
        aria-labelledby="caveats-title"
        className="rounded-md border border-control px-6 py-4 text-[13px] text-soft"
      >
        <h2 id="caveats-title" className="font-semibold text-ink">
          Caveats
        </h2>
        <ul className="mt-2 list-disc space-y-1 pl-5">
          <li>The data is synthetic, and fraud is oversampled.</li>
          <li>
            The customers answer from response models that perturb KB v1, so the KB is roughly right
            by construction; a real deployment must elicit it.
          </li>
          <li>The engine assumes the observations are independent given the hypothesis.</li>
        </ul>
      </section>
    </div>
  );
}

/** The admin's run button: queues a `test` run and follows its job until it finishes. */
function RunButton({ onDone }: { onDone: (evaluationId: string) => void }) {
  const run = useRunEvaluation();
  const [jobId, setJobId] = useState<string | null>(null);
  const job = useEvaluationJob(jobId);
  const finished = job.data !== undefined && isFinished(job.data);
  const result = job.data?.status === 'SUCCEEDED' ? job.data.result : null;
  const evaluationId =
    result && typeof result.evaluation_id === 'string' ? result.evaluation_id : '';
  // The latest onDone, so the run is reported once, when it finishes: the parent's callback
  // changes on every render, and picking an older run must not bring the new one back (#331).
  const report = useRef(onDone);
  useEffect(() => {
    report.current = onDone;
  });
  const client = useQueryClient();
  useEffect(() => {
    if (!evaluationId) return;
    // The list did not have the new run when the request was sent.
    void client.invalidateQueries({ queryKey: EVALUATION_QUERY_KEY });
    report.current(evaluationId);
  }, [evaluationId, client]);
  const running = run.isPending || (jobId !== null && !finished);
  return (
    <div className="flex flex-col items-end gap-2">
      <button
        type="button"
        disabled={running}
        className="rounded-full bg-ink px-4 py-2 text-[13px] font-semibold text-ground hover:bg-soft disabled:opacity-50"
        onClick={() => {
          setJobId(null);
          run.mutate(
            { profile: 'test' },
            {
              onSuccess: (queued) => {
                setJobId(queued.id);
              },
            },
          );
        }}
      >
        {running ? 'Running the evaluation…' : 'Run an evaluation (test profile)'}
      </button>
      {run.isError && <ProblemAlert error={run.error} title="Could not start the evaluation" />}
      {/* The run's outcome is unknown while its job can't be read: the button stays disabled,
          so no second run is queued, and this says why. */}
      <JobFollowAlert job={job} />
      {job.data?.status === 'FAILED' && (
        <p role="alert" className="text-[13px] text-negative">
          The evaluation failed: {job.data.error ?? 'no reason recorded'}.
        </p>
      )}
    </div>
  );
}

/** A run in the selector: when it ran, on which profile, with which policies. */
function runLabel(r: EvaluationSummary): string {
  return `${new Date(r.created_at).toLocaleString()} · ${r.profile} · ${r.policies.join(', ')}`;
}

/** The evaluation page (docs/22 §6, docs/18 §2 `/evaluation`). */
export function EvaluationPage() {
  const runs = useEvaluations();
  // The chosen run is kept by id, so loading older runs leaves it chosen (#342).
  const [chosen, setChosen] = useState<string | null>(null);
  const items = runs.data?.pages.flatMap((page) => page.items) ?? [];
  const latest = items[0]?.id;
  const shown = chosen ?? latest;
  return (
    <section aria-labelledby="evaluation-title" className="max-w-[1320px]">
      <div className="flex flex-wrap items-end gap-x-6 gap-y-3">
        <div className="min-w-0">
          <h1 id="evaluation-title" className="text-[26px] font-semibold tracking-tight">
            Evaluation
          </h1>
          <p className="mt-1 text-[14px] text-muted">
            DELPHI against the bank’s rules (B1) and a score with fixed friction (B2), on the same
            simulated payments.
          </p>
        </div>
        <div className="ml-auto">
          <RoleGate permission="admin">
            <RunButton
              onDone={(id) => {
                setChosen(id);
              }}
            />
          </RoleGate>
        </div>
      </div>
      <div className="mt-6 space-y-6">
        {runs.isPending && <p className="text-[14px] text-muted">Loading the evaluations…</p>}
        {runs.isError && items.length === 0 && (
          <ProblemAlert error={runs.error} title="Could not load the evaluations" />
        )}
        {runs.isSuccess && items.length === 0 && (
          <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
            No evaluation has run yet. An admin can run one.
          </p>
        )}
        {/* Shown on loaded runs, not on success: when a later page fails, the loaded runs and
            Load older runs stay, so the choice holds and the page can be asked for again. */}
        {(items.length > 1 || runs.hasNextPage) && (
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-[13px] text-muted">
              Run
              <select
                value={shown}
                onChange={(e) => {
                  setChosen(e.target.value);
                }}
                className="rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink"
              >
                {items.map((r) => (
                  <option key={r.id} value={r.id}>
                    {runLabel(r)}
                  </option>
                ))}
              </select>
            </label>
            {runs.hasNextPage && (
              <button
                type="button"
                className="rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50"
                // Not while the list refetches: fetching the next page would cancel the refetch
                // and append to a stale first page, missing a newer run (#453 review).
                disabled={runs.isFetching}
                onClick={() => {
                  void runs.fetchNextPage();
                }}
              >
                {runs.isFetchingNextPage ? 'Loading…' : 'Load older runs'}
              </button>
            )}
          </div>
        )}
        {runs.isError && items.length > 0 && (
          <ProblemAlert error={runs.error} title="Could not load older runs" />
        )}
        {shown && <RunDetail id={shown} />}
      </div>
    </section>
  );
}
