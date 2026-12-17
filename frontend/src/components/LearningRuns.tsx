import { useId, useState } from 'react';
import { Link } from 'react-router';

import { ApiError, isNotFound } from '../api/client';
import { isFinished } from '../api/demo';
import { type KbContent, useKbContent } from '../api/kb';
import {
  type CandidateDecision,
  type ChangedRow,
  type LearningRunSummary,
  useDecideCandidate,
  useFollowLearningRun,
  useLearningRuns,
  useRunReport,
  useStartLearningRun,
} from '../api/learning';
import { humanise, keyText, loadedText } from '../lib/format';
import { JobFollowAlert } from './JobFollowAlert';
import { ProblemAlert } from './ProblemAlert';
import { RoleGate } from './RoleGate';

/** The learning runs and their diff reports (docs/12 §2, docs/18 §2 `/learning`, #520). */

const PERCENT = 100;
/** The longest reason the API takes (`PromoteRequest.override_reason`, docs/16). */
const MAX_REASON_CHARS = 2000;
const PRIMARY =
  'rounded-full bg-ink px-4 py-1.5 text-[13px] font-semibold text-ground transition-colors hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';
const TH = 'py-2 pr-6 font-normal';
const TD = 'py-3 pr-6';
const COLUMNS = 6;

// Stored in UTC, shown in IST (docs/README), whatever the browser's zone.
const WHEN = new Intl.DateTimeFormat('en-IN', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'Asia/Kolkata',
});

function nats(value: number | null): string {
  return value === null ? 'n/a' : value.toFixed(4);
}

/** The held-out log loss, parent then candidate (docs/12 §2: lower is better). */
export function lossText(run: LearningRunSummary): string {
  const { parent, candidate } = run.held_out_log_loss;
  if (parent === null || candidate === null) return 'Not scored';
  return `${nats(parent)} → ${nats(candidate)}`;
}

/** A changed row's outcomes with their probability before and after, largest change first. */
export function outcomeChanges(
  row: ChangedRow,
  outcomes: readonly string[],
): { outcome: string; text: string }[] {
  return row.newMean
    .map((after, i) => ({
      outcome: outcomes[i] ?? `Outcome ${String(i + 1)}`,
      before: row.oldMean[i] ?? 0,
      after,
    }))
    .sort((a, b) => Math.abs(b.after - b.before) - Math.abs(a.after - a.before))
    .map((o) => ({
      outcome: o.outcome,
      text: `${(o.before * PERCENT).toFixed(1)}% → ${(o.after * PERCENT).toFixed(1)}%`,
    }));
}

export function LearningRuns() {
  const runs = useLearningRuns();
  const items = runs.data?.pages.flatMap((page) => page.items) ?? [];
  return (
    <section aria-labelledby="runs-title" className="mt-8 space-y-4">
      <div>
        <h2 id="runs-title" className="text-[20px] font-semibold">
          Learning runs
        </h2>
        <p className="mt-1 max-w-[80ch] text-[13px] text-muted">
          A run updates the KB’s likelihoods from labelled sessions and cases, as a candidate
          version. Nothing it learnt is used until an engineer promotes that version.
        </p>
      </div>
      <RoleGate permission="fde">
        <StartRun runs={items} reading={runs.isFetching || runs.isError} />
      </RoleGate>
      {runs.isPending && <p className="text-[14px] text-muted">Loading the learning runs…</p>}
      {runs.isSuccess && items.length === 0 && (
        <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
          No learning run yet.
        </p>
      )}
      {items.length > 0 && (
        <div className="overflow-x-auto rounded-md bg-surface px-8 py-5">
          <table className="w-full min-w-[860px] text-left text-[14px]">
            <caption className="sr-only">Learning runs, newest first</caption>
            <thead className="text-[12px] text-muted">
              <tr className="border-b border-line">
                <th scope="col" className={TH}>
                  Run
                </th>
                <th scope="col" className={`${TH} text-right`}>
                  Subjects
                </th>
                <th scope="col" className={`${TH} text-right`}>
                  Rows changed
                </th>
                <th scope="col" className={TH}>
                  Held-out log loss
                </th>
                <th scope="col" className={TH}>
                  Candidate
                </th>
                <th scope="col" className="py-2 font-normal">
                  <span className="sr-only">Report</span>
                </th>
              </tr>
            </thead>
            {items.map((run) => (
              <RunRows key={run.id} run={run} />
            ))}
          </table>
        </div>
      )}
      {runs.isError && (
        <ProblemAlert
          error={runs.error}
          title={items.length > 0 ? 'Could not load more runs' : 'Could not load the learning runs'}
        />
      )}
      <p role="status" className="sr-only">
        {items.length > 0 ? loadedText(items.length, 'run', runs.hasNextPage) : ''}
      </p>
      {runs.hasNextPage && (
        <button
          type="button"
          className={SECONDARY}
          disabled={runs.isFetchingNextPage}
          onClick={() => {
            void runs.fetchNextPage();
          }}
        >
          {runs.isFetchingNextPage ? 'Loading…' : 'Load more runs'}
        </button>
      )}
    </section>
  );
}

/**
 * Which of the runs listed is the one that just ended. Another engineer's may be newer, and a demo
 * reset deletes the runs but keeps their jobs.
 */
function endedText(run: LearningRunSummary | undefined, reading: boolean): string {
  if (run) return `The run ended. It is the one of ${WHEN.format(new Date(run.created_at))}.`;
  return reading ? 'The run ended.' : 'The run ended, but it is not among the runs below.';
}

/** "Run learning" (`fde`): queue the job, follow it, and say how it ended. */
function StartRun({ runs, reading }: { runs: LearningRunSummary[]; reading: boolean }) {
  const start = useStartLearningRun();
  // The key of the run being asked for: a retry after a lost answer sends the same one.
  const [key, setKey] = useState(() => crypto.randomUUID());
  const job = useFollowLearningRun(start.data?.id);
  // A job the server no longer has (a demo reset deleted it) is not running either.
  const gone = job.isError && isNotFound(job.error);
  const running = start.isSuccess && !gone && (job.data === undefined || !isFinished(job.data));
  const status = job.data?.status;
  return (
    <div>
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          className={PRIMARY}
          disabled={start.isPending || running}
          onClick={() => {
            start.mutate(key, {
              onSuccess: () => {
                setKey(crypto.randomUUID());
              },
            });
          }}
        >
          Run learning
        </button>
        <p role="status" className="text-[13px] text-soft">
          {running && 'The run has started. It appears below when it ends.'}
          {status === 'SUCCEEDED' &&
            endedText(
              runs.find((r) => r.job_id === start.data?.id),
              reading,
            )}
          {status === 'CANCELLED' && 'The run was cancelled.'}
          {status === 'FAILED' && `The run failed: ${job.data?.error ?? 'no reason was given'}`}
        </p>
      </div>
      {start.isError && (
        <div className="mt-3">
          <ProblemAlert error={start.error} title="Could not start the run" />
        </div>
      )}
      <JobFollowAlert job={job} />
    </div>
  );
}

function RunRows({ run }: { run: LearningRunSummary }) {
  const [open, setOpen] = useState(false);
  const reportId = useId();
  const when = WHEN.format(new Date(run.created_at));
  return (
    <tbody className="border-b border-line last:border-0">
      <tr className="align-top">
        <th scope="row" className={`${TD} font-normal text-ink`}>
          {when}
          <span className="block text-[12px] text-muted">
            on KB version {run.base_kb_version_id}
          </span>
        </th>
        <td className={`${TD} figure text-right text-soft`}>{run.subjects}</td>
        <td className={`${TD} figure text-right text-soft`}>{run.rows_changed}</td>
        <td className={`${TD} text-soft`}>
          <span className="figure">{lossText(run)}</span>
        </td>
        <td className={`${TD} text-soft`}>
          {run.candidate_kb_version_id === null ? (
            'None: nothing new to learn'
          ) : (
            <>
              <Link
                to={`/kb?v=${String(run.candidate_kb_version_id)}`}
                className="text-accent underline-offset-2 hover:underline"
              >
                KB version {run.candidate_kb_version_id}
              </Link>
              {run.candidate_status && ` (${humanise(run.candidate_status).toLowerCase()})`}
            </>
          )}
          {run.candidate_kb_version_id !== null && (
            <RoleGate permission="fde">
              <Decide
                versionId={run.candidate_kb_version_id}
                waiting={run.candidate_status === 'CANDIDATE'}
              />
            </RoleGate>
          )}
        </td>
        <td className="py-3">
          <button
            type="button"
            aria-expanded={open}
            aria-controls={open ? reportId : undefined}
            aria-label={`Report of the run of ${when}`}
            className="text-soft underline underline-offset-4 hover:text-ink"
            onClick={() => {
              setOpen(!open);
            }}
          >
            {open ? 'Hide report' : 'Report'}
          </button>
        </td>
      </tr>
      {open && (
        <tr id={reportId}>
          <td colSpan={COLUMNS} className="pb-5">
            <Report run={run} />
          </td>
        </tr>
      )}
    </tbody>
  );
}

/**
 * Promote or reject a run's candidate (docs/12 §2). The server's guard decides whether the
 * promotion needs an override reason: its refusal (`LEARNING_GUARD`) says why, and opens the
 * field.
 */
function Decide({ versionId, waiting }: { versionId: number; waiting: boolean }) {
  const decide = useDecideCandidate(versionId);
  const [asked, setAsked] = useState<CandidateDecision['action'] | null>(null);
  const [reason, setReason] = useState('');
  const [needsReason, setNeedsReason] = useState(false);
  const stop = () => {
    setAsked(null);
    setNeedsReason(false);
    setReason('');
  };
  const send = (action: CandidateDecision['action']) => {
    decide.mutate(
      action === 'promote'
        ? { action, overrideReason: needsReason ? reason.trim() : null }
        : { action },
      {
        onSuccess: stop,
        onError: (error) => {
          if (error instanceof ApiError && error.problem?.code === 'LEARNING_GUARD') {
            setNeedsReason(true);
          }
        },
      },
    );
  };
  // Someone else's decision can come first: the buttons go with the re-read, the refusal stays.
  return (
    <div className="mt-2">
      {waiting && asked === null && (
        <div className="flex gap-2">
          {(['promote', 'reject'] as const).map((action) => (
            <button
              key={action}
              type="button"
              aria-label={`${humanise(action)} version ${String(versionId)}`}
              className={action === 'promote' ? PRIMARY : SECONDARY}
              onClick={() => {
                decide.reset();
                setAsked(action);
              }}
            >
              {humanise(action)}
            </button>
          ))}
        </div>
      )}
      {waiting && asked !== null && (
        <div role="group" aria-label="Confirm" className="space-y-2 text-[13px]">
          <p>
            {asked === 'promote'
              ? `The version in use is retired, and version ${String(versionId)} decides every later session.`
              : `Version ${String(versionId)} can no longer be promoted. A newer candidate that was built on it keeps what it learnt.`}
          </p>
          {needsReason && asked === 'promote' && (
            <label className="block text-[12px] text-muted">
              Why promote it anyway?
              <input
                value={reason}
                maxLength={MAX_REASON_CHARS}
                disabled={decide.isPending}
                onChange={(event) => {
                  setReason(event.target.value);
                }}
                className="mt-1 block w-full rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink"
              />
            </label>
          )}
          <div className="flex gap-2">
            <button
              type="button"
              className={PRIMARY}
              disabled={
                decide.isPending || (asked === 'promote' && needsReason && reason.trim() === '')
              }
              onClick={() => {
                send(asked);
              }}
            >
              Yes, {asked} it
            </button>
            <button
              type="button"
              className={SECONDARY}
              disabled={decide.isPending}
              onClick={() => {
                decide.reset();
                stop();
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      {decide.isError && (
        <div className="mt-2">
          <ProblemAlert
            error={decide.error}
            title={`Could not ${decide.variables.action} version ${String(versionId)}`}
          />
        </div>
      )}
    </div>
  );
}

/** A run's diff report: what it read, the rows that changed most, and the bias note. */
function Report({ run }: { run: LearningRunSummary }) {
  const report = useRunReport(run.id);
  const kb = useKbContent(run.base_kb_version_id);
  if (report.isPending) return <p className="text-[13px] text-muted">Loading the report…</p>;
  if (report.isError) {
    return <ProblemAlert error={report.error} title="Could not load the report" />;
  }
  const { skipped, rowsChanged, topRows, selectionBiasNote } = report.data;
  const { parent, candidate } = run.held_out_log_loss;
  return (
    <div className="space-y-3 text-[13px] text-soft">
      <p>
        {run.observations} observations from {run.subjects} labelled subjects changed {rowsChanged}{' '}
        likelihood rows. {run.held_out} subjects were held out, and {skipped} taught nothing.
      </p>
      <p>
        {parent === null || candidate === null
          ? 'No held-out subject could be scored, so nothing says whether the candidate is better.'
          : `Held-out log loss: ${nats(parent)} nats with version ${String(run.parent_kb_version_id)}, ${nats(candidate)} with the candidate. Lower is better.`}
      </p>
      {topRows.length > 0 && (
        <table className="w-full text-left">
          <caption className="py-1 text-left text-[12px] text-muted">
            {topRows.length < rowsChanged
              ? `The ${String(topRows.length)} rows that changed most`
              : 'The rows that changed, the largest change first'}
          </caption>
          <thead className="text-[12px] text-muted">
            <tr className="border-b border-line">
              <th scope="col" className={TH}>
                Source
              </th>
              <th scope="col" className={TH}>
                Hypothesis
              </th>
              <th scope="col" className={TH}>
                Chance of each outcome
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Change (bits)
              </th>
              <th scope="col" className="py-2 text-right font-normal">
                Observations
              </th>
            </tr>
          </thead>
          <tbody>
            {topRows.map((row) => (
              <ReportRow key={`${row.source}/${row.hypothesis}`} row={row} kb={kb.data?.content} />
            ))}
          </tbody>
        </table>
      )}
      {selectionBiasNote !== '' && (
        <p className="max-w-[90ch] text-[12px] text-muted">{selectionBiasNote}</p>
      )}
    </div>
  );
}

function ReportRow({ row, kb }: { row: ChangedRow; kb: KbContent | undefined }) {
  const outcomes = kb?.sources.find((s) => s.key === row.source)?.outcomes ?? [];
  return (
    <tr className="border-b border-line align-top last:border-0">
      <th scope="row" className={`${TD} font-normal text-ink`}>
        {keyText(row.source)}
      </th>
      <td className={TD}>
        {kb?.hypotheses.find((h) => h.key === row.hypothesis)?.name ?? keyText(row.hypothesis)}
      </td>
      <td className={TD}>
        <ul>
          {outcomeChanges(row, outcomes).map((o) => (
            <li key={o.outcome}>
              {keyText(o.outcome)}: <span className="figure">{o.text}</span>
            </li>
          ))}
        </ul>
      </td>
      <td className={`${TD} figure text-right`}>{row.klBits.toFixed(3)}</td>
      <td className="figure py-3 text-right">{row.observations}</td>
    </tr>
  );
}
