import { useQueryClient } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router';

import {
  JOB_PAGE_SIZE,
  type JobFilter,
  useGenerateDataset,
  useJobs,
  useRetryJob,
  useTrainSensing,
  useVerifyAudit,
} from '../api/admin';
import { refusingChaseId, useStartChase } from '../api/chase';
import {
  CHASE_STORY,
  isFinished,
  resetOutcome,
  REVEAL_STORY,
  revealOutcome,
  STORIES,
  STORY_STATE_KEY,
  useJob,
  useResetDemo,
  useChaseStoryState,
  useRunStory,
} from '../api/demo';
import { useStatus } from '../api/overview';
import type { DatasetRequest, JobStatus, JobType, JobView, StatusView } from '../api/types';
import { ProblemAlert } from '../components/ProblemAlert';
import { duration, keyText } from '../lib/format';
import { Users } from './AdminUsers';

/**
 * Admin (docs/18 §2 `/admin`, docs/16 §2 "Admin and jobs", #231): is the demo set up, is the
 * audit trail intact, run a demo story or reset the demo, what are the background jobs doing,
 * and who can sign in.
 */

const PERCENT = 100;

const SELECT =
  'rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink transition-colors hover:border-soft focus:border-accent focus:outline-none';
const PRIMARY =
  'rounded-full bg-ink px-4 py-1.5 text-[13px] font-semibold text-ground transition-colors hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';

const MODELS = [
  { kind: 'PRIOR', name: 'Prior model', note: 'The belief before any probe' },
  { kind: 'ANOMALY', name: 'Anomaly model', note: 'How unusual the payment is' },
  { kind: 'MULE', name: 'Mule model', note: 'Whether the payee is a mule' },
] as const;

const PROFILES: readonly { value: DatasetRequest['profile']; label: string }[] = [
  { value: 'demo', label: 'Demo' },
  { value: 'eval', label: 'Evaluation' },
  { value: 'test', label: 'Test (small)' },
];

const STATUSES: readonly JobStatus[] = ['QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED'];

/** The job types an operator starts or watches; the sweeps are listed after them. */
const TYPES: readonly JobType[] = [
  'GENERATE_DATASET',
  'TRAIN_SENSING',
  'RUN_EVALUATION',
  'RUN_LEARNING',
  'RUN_SCOUT',
  'RUN_BACKTEST',
  'DEMO_STORY',
  'DEMO_RESET',
  'LLM_NARRATIVE',
  'LLM_CASE_SUMMARY',
  'SIM_OUTREACH_CALL',
  'SIM_TICK',
  'CHASE_RETRACE',
  'MULE_SWEEP',
  'SESSION_TIMEOUT_SWEEP',
  'RETENTION_SWEEP',
  'AUDIT_VERIFY',
];

const STATUS_TONE: Readonly<Record<JobStatus, string>> = {
  QUEUED: 'text-soft',
  RUNNING: 'text-accent',
  SUCCEEDED: 'text-positive',
  FAILED: 'text-negative',
  CANCELLED: 'text-muted',
};

const WHEN = new Intl.DateTimeFormat('en-IN', {
  day: 'numeric',
  month: 'short',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
});

const COUNT = new Intl.NumberFormat('en-IN');

export function AdminPage() {
  const status = useStatus();
  return (
    <section aria-labelledby="admin-title" className="max-w-[1320px]">
      <h1 id="admin-title" className="text-[26px] font-semibold tracking-tight">
        Admin
      </h1>
      <p className="mt-1 text-[14px] text-muted">
        {status.data
          ? readiness(status.data)
          : 'Whether the demo is set up, and what the jobs are doing.'}
      </p>

      {status.isError && (
        <div className="mt-6 max-w-xl">
          <ProblemAlert error={status.error} title="Could not load the readiness" />
        </div>
      )}
      <Readiness status={status.data} />

      {/* The presenter's job first: the stories, with what prepares them beside it. */}
      <div className="mt-6 grid items-start gap-6 lg:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
        <DemoStories ready={status.data?.models_ready ?? false} />
        <div className="grid gap-6">
          <DemoReset hasDataset={status.data?.dataset_ready ?? false} />
          <Setup status={status.data} />
          <AuditChain />
        </div>
      </div>

      <Jobs />
      <Users />
    </section>
  );
}

function readiness(status: StatusView): string {
  if (!status.dataset_ready) return 'The demo has no dataset yet: generate one to start.';
  if (!status.models_ready) return 'The dataset is ready; the sensing models are still training.';
  if (status.models_below_gate.length > 0) {
    return 'DELPHI is running, with a model below its quality gate.';
  }
  return 'DELPHI is set up: the dataset and every sensing model are ready.';
}

function Cell({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0 px-6 py-5 first:pl-0 sm:border-l sm:border-line sm:first:border-l-0">
      <dt className="text-[12px] text-muted">{label}</dt>
      <dd className="mt-2 text-[17px] leading-tight">{children}</dd>
    </div>
  );
}

function Readiness({ status }: { status: StatusView | undefined }) {
  const seeding =
    status && !status.dataset_ready && status.seed_progress !== null
      ? ` ${(status.seed_progress * PERCENT).toFixed(0)}%`
      : '';
  return (
    <dl
      aria-label="Readiness"
      className="mt-6 grid grid-cols-2 rounded-md bg-surface px-8 md:grid-cols-4"
    >
      <Cell label="Dataset">
        {!status ? (
          <span className="text-muted">—</span>
        ) : status.dataset_ready ? (
          <span className="text-positive">Ready</span>
        ) : (
          <span className="text-warning">Not ready{seeding}</span>
        )}
      </Cell>
      {MODELS.map((m) => {
        const model = status?.models[m.kind];
        const belowGate = status?.models_below_gate.includes(m.kind) ?? false;
        return (
          <Cell key={m.kind} label={m.name}>
            {!status ? (
              <span className="text-muted">—</span>
            ) : model ? (
              <>
                <span className={belowGate ? 'text-warning' : 'text-ink'}>
                  v<span className="figure">{model.version}</span>
                </span>
                <span className={`ml-2 text-[12px] ${belowGate ? 'text-warning' : 'text-muted'}`}>
                  {belowGate ? 'below its gate' : 'gate passed'}
                </span>
              </>
            ) : (
              <span className="text-warning">Not trained</span>
            )}
            <span className="mt-1 block text-[12px] text-muted">{m.note}</span>
          </Cell>
        );
      })}
    </dl>
  );
}

function Card({
  id,
  title,
  note,
  action,
  children,
}: {
  id: string;
  title: string;
  note?: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section aria-labelledby={id} className="min-w-0 rounded-md bg-surface p-8">
      <div className="flex flex-wrap items-baseline justify-between gap-4">
        <h2 id={id} className="text-[18px] font-semibold text-ink">
          {title}
        </h2>
        {action}
      </div>
      {note && <p className="mt-1 max-w-[70ch] text-[13px] text-muted">{note}</p>}
      <div className="mt-5">{children}</div>
    </section>
  );
}

function Started({ job }: { job: JobView | undefined }) {
  if (!job) return null;
  return (
    <p role="status" className="mt-3 text-[13px] text-soft">
      Queued: {keyText(job.type)}. Follow it in the jobs below.
    </p>
  );
}

function Setup({ status }: { status: StatusView | undefined }) {
  const [profile, setProfile] = useState<DatasetRequest['profile']>('demo');
  const generate = useGenerateDataset();
  const train = useTrainSensing();
  const hasDataset = status?.dataset_ready ?? false;
  return (
    <Card
      id="setup-title"
      title="Set up the demo"
      note="Generating the dataset makes the simulated bank: its customers, payees and history. The sensing models train on it."
    >
      <div className="space-y-6">
        <div>
          <h3 className="text-[14px] text-ink">The dataset</h3>
          <div className="mt-2 flex flex-wrap items-center gap-3">
            <label className="sr-only" htmlFor="dataset-profile">
              Profile
            </label>
            <select
              id="dataset-profile"
              className={SELECT}
              value={profile}
              onChange={(e) => {
                setProfile(e.target.value as DatasetRequest['profile']);
              }}
            >
              {PROFILES.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
            <button
              type="button"
              className={hasDataset ? SECONDARY : PRIMARY}
              disabled={generate.isPending}
              onClick={() => {
                generate.mutate({ profile });
              }}
            >
              Generate the dataset
            </button>
          </div>
          {hasDataset && (
            <p className="mt-2 text-[12px] text-muted">
              The bank already holds a dataset, so the server will refuse another.
            </p>
          )}
          {generate.isError && (
            <div className="mt-3">
              <ProblemAlert error={generate.error} title="Could not generate the dataset" />
            </div>
          )}
          <Started job={generate.data} />
        </div>
        <div>
          <h3 className="text-[14px] text-ink">The sensing models</h3>
          <p className="mt-1 text-[12px] text-muted">
            A model that fails its quality gate is kept aside; the active one stays.
          </p>
          <button
            type="button"
            className={`mt-2 ${SECONDARY}`}
            disabled={train.isPending || !hasDataset}
            onClick={() => {
              train.mutate(undefined);
            }}
          >
            Retrain the models
          </button>
          {train.isError && (
            <div className="mt-3">
              <ProblemAlert error={train.error} title="Could not start the training" />
            </div>
          )}
          <Started job={train.data} />
        </div>
      </div>
    </Card>
  );
}

function DemoStories({ ready }: { ready: boolean }) {
  const run = useRunStory();
  return (
    <Card
      id="stories-title"
      title="Demo stories"
      note="Autoplay plays the story on the server: the simulated customer answers, and the Guardian monitor shows it live. On the phone, you are the customer."
    >
      <ul className="divide-y divide-line">
        {STORIES.map((story) => (
          <li
            key={story.name}
            className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3 py-4 first:pt-0 last:pb-0"
          >
            <div className="min-w-0">
              <h3 className="text-[14px] text-ink">{story.title}</h3>
              <p className="mt-1 text-[12px] text-muted">{story.note}</p>
            </div>
            <div className="flex flex-wrap gap-3">
              <button
                type="button"
                className={PRIMARY}
                disabled={run.isPending || !ready}
                onClick={() => {
                  run.mutate({ story: story.name, mode: 'autoplay' });
                }}
              >
                Autoplay
              </button>
              <Link to={`/phone?story=${story.name}`} className={SECONDARY}>
                Play on the phone
              </Link>
            </div>
          </li>
        ))}
        <ChaseStory ready={ready} />
        <RevealStory ready={ready} />
      </ul>
      {!ready && (
        <p className="mt-4 text-[12px] text-muted">
          The stories run once the dataset and the sensing models are ready.
        </p>
      )}
      {run.isError && (
        <div className="mt-4">
          <ProblemAlert error={run.error} title="Could not start the story" />
        </div>
      )}
      {run.data && (
        <p role="status" className="mt-4 text-[13px] text-soft">
          Queued: the story plays in a few seconds. Watch it on the{' '}
          <Link to="/guardian" className="text-accent underline-offset-2 hover:underline">
            Guardian monitor
          </Link>
          .
        </p>
      )}
    </Card>
  );
}

/**
 * S-3 (docs/10 §8, #116): staging only sets the scene (Ravi's released payment, Ring-7's
 * onward moves, his complaint). Nothing chases on its own: the investigator starts the chase.
 */
function ChaseStory({ ready }: { ready: boolean }) {
  const run = useRunStory();
  const job = useJob(run.data?.id ?? null);
  // The bank's complaints, not this page's state (#403): right after leaving and coming back,
  // after a reset from anywhere, and after a retried job.
  const state = useChaseStoryState();
  // Above the error branch (#408): a failed read swaps "Start chase" for "Try again", and the
  // recovered read mounts it again. The start in flight and its key stay here, so a second
  // click replays the first request instead of starting a second chase.
  const start = useStartChase();
  // Read only on a click, never while rendering (react-hooks/refs).
  const keys = useRef(new Map<string, string>());
  const keyFor = (complaintId: string): string => {
    const known = keys.current.get(complaintId);
    if (known !== undefined) return known;
    const made = crypto.randomUUID();
    keys.current.set(complaintId, made);
    return made;
  };
  // The chase to open. After a refused start, the one the refusal names (#448): the complaint's
  // newest chase can be a CLOSED one while an older one is still OPEN (from before #442). The
  // list's chase only when the refusal names none.
  const chaseToOpen =
    state.kind === 'chased'
      ? ((start.variables?.complaintId === state.complaint.id
          ? refusingChaseId(start.error)
          : null) ?? state.operationId)
      : null;
  const staging = run.isPending || (job.data !== undefined && !isFinished(job.data));
  // A finished job that staged nothing: it failed (or was cancelled).
  const failed =
    job.data && isFinished(job.data) && job.data.status !== 'SUCCEEDED' ? job.data : null;
  return (
    <li className="py-4 first:pt-0 last:pb-0">
      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <div className="min-w-0">
          <h3 className="text-[14px] text-ink">{CHASE_STORY.title}</h3>
          <p className="mt-1 text-[12px] text-muted">{CHASE_STORY.note}</p>
        </div>
        <div className="flex flex-wrap gap-3">
          <button
            type="button"
            className={state.kind === 'none' ? PRIMARY : SECONDARY}
            // Once per seed (docs/14 §10): staged already, it waits for a demo reset.
            disabled={staging || !ready || state.kind !== 'none'}
            onClick={() => {
              run.mutate({ story: CHASE_STORY.name, mode: 'autoplay' });
            }}
          >
            {staging ? 'Staging…' : 'Stage the story'}
          </button>
          {state.kind === 'staged' && (
            <StartChase
              key={state.complaint.id}
              complaintId={state.complaint.id}
              keyFor={keyFor}
              start={start}
            />
          )}
          {chaseToOpen !== null && (
            <Link to={`/chase/${encodeURIComponent(chaseToOpen)}`} className={PRIMARY}>
              Open the chase
            </Link>
          )}
        </div>
      </div>
      <p role="status" className="mt-2 text-[12px] text-soft">
        {state.kind === 'staged'
          ? 'Staged: Ravi’s complaint is filed. Start the chase when ready.'
          : ''}
        {state.kind === 'chased'
          ? 'Ravi’s complaint is being chased. Reset the demo to stage it again.'
          : ''}
      </p>
      {state.kind === 'error' && (
        <div className="mt-2 flex flex-wrap items-start gap-3">
          <ProblemAlert error={state.error} title="Could not read whether S-3 is staged" />
          <button type="button" className={SECONDARY} onClick={state.retry}>
            Try again
          </button>
        </div>
      )}
      {run.isError && (
        <div className="mt-2">
          <ProblemAlert error={run.error} title="Could not stage the story" />
        </div>
      )}
      {failed && (
        <p role="alert" className="mt-2 text-[12px] text-negative">
          The story did not stage: {failed.error ?? failed.status.toLowerCase()}.
        </p>
      )}
    </li>
  );
}

/** What each S-4 step did, and what the presenter does next (docs/11 §7). */
const REVEAL_DONE = {
  VICTIMS: 'The victims are paying. Once their sessions end, run Scout on the Scout page.',
  SHADOW:
    'Sessions for the shadow are under way. Promote the draft as a second user once the shadow minimum is met.',
  FRESH: 'A fresh collect-refund payment is under way: the promoted typology should explain it.',
} as const;

/**
 * S-4 (docs/11 §7, docs/14 §10, #119): each run plays the step the KB's state calls for, so the
 * one button follows the story through Scout, shadow and promotion.
 */
function RevealStory({ ready }: { ready: boolean }) {
  const run = useRunStory();
  const job = useJob(run.data?.id ?? null);
  const running = run.isPending || (job.data !== undefined && !isFinished(job.data));
  const outcome = revealOutcome(job.data);
  const failed =
    job.data && isFinished(job.data) && job.data.status !== 'SUCCEEDED' ? job.data : null;
  return (
    <li className="py-4 first:pt-0 last:pb-0">
      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <div className="min-w-0">
          <h3 className="text-[14px] text-ink">{REVEAL_STORY.title}</h3>
          <p className="mt-1 text-[12px] text-muted">{REVEAL_STORY.note}</p>
        </div>
        <button
          type="button"
          className={PRIMARY}
          disabled={running || !ready}
          onClick={() => {
            run.mutate({ story: REVEAL_STORY.name, mode: 'autoplay' });
          }}
        >
          {running ? 'Running…' : 'Run the next step'}
        </button>
      </div>
      <p role="status" className="mt-2 text-[12px] text-soft">
        {outcome
          ? `${keyText(outcome.step)}: ${String(outcome.sessions)} ${outcome.sessions === 1 ? 'session' : 'sessions'} started. ${REVEAL_DONE[outcome.step]}`
          : ''}
      </p>
      {run.isError && (
        <div className="mt-2">
          <ProblemAlert error={run.error} title="Could not run the story" />
        </div>
      )}
      {failed && (
        <p role="alert" className="mt-2 text-[12px] text-negative">
          The step did not run: {failed.error ?? failed.status.toLowerCase()}.
        </p>
      )}
    </li>
  );
}

/**
 * One key per staged complaint, so a retried click starts one chase, not two (docs/16 §1). The
 * server also refuses a second OPEN chase for a complaint (409, docs/10 §1): the row then reads
 * the complaints again, and offers "Open the chase": the chase the refusal names (#448).
 */
function StartChase({
  complaintId,
  keyFor,
  start,
}: {
  complaintId: string;
  /** The complaint's idempotency key, made on its first click and kept by the S-3 row. */
  keyFor: (complaintId: string) => string;
  start: ReturnType<typeof useStartChase>;
}) {
  const navigate = useNavigate();
  const client = useQueryClient();
  // The row holds one start for every complaint it shows: after a reset and a new S-3, its last
  // attempt (pending or failed) belongs to the old complaint, not this one (#442 review).
  const mine = start.variables?.complaintId === complaintId;
  return (
    <>
      <button
        type="button"
        className={PRIMARY}
        disabled={mine && start.isPending}
        onClick={() => {
          start.mutate(
            { complaintId, key: keyFor(complaintId) },
            {
              onSuccess: (chase) => {
                void navigate(`/chase/${encodeURIComponent(chase.id)}`);
              },
              onError: () => {
                void client.invalidateQueries({ queryKey: STORY_STATE_KEY });
              },
            },
          );
        }}
      >
        {mine && start.isPending ? 'Starting…' : 'Start chase'}
      </button>
      {mine && start.isError && (
        <div className="basis-full">
          <ProblemAlert error={start.error} title="Could not start the chase" />
        </div>
      )}
    </>
  );
}

/**
 * The demo reset (docs/14 §10, #101): back to the moment after the seed, so a story can run
 * again. It deletes every session, case and payment made since, so it asks first.
 */
function DemoReset({ hasDataset }: { hasDataset: boolean }) {
  const reset = useResetDemo();
  const [confirming, setConfirming] = useState(false);
  const job = useJob(reset.data?.id ?? null);
  const outcome = resetOutcome(job.data);
  const running = reset.isPending || (job.data !== undefined && !isFinished(job.data));
  return (
    <Card
      id="reset-title"
      title="Reset the demo"
      note="Back to right after the seed: every session, case and payment made since is deleted, balances are restored and KB v1 is active again."
    >
      {confirming ? (
        <div
          role="group"
          aria-label="Confirm the reset"
          className="flex flex-wrap items-center gap-3"
        >
          <p className="text-[13px] text-ink">Delete everything since the seed?</p>
          <button
            type="button"
            className={PRIMARY}
            onClick={() => {
              setConfirming(false);
              reset.mutate();
            }}
          >
            Yes, reset
          </button>
          <button
            type="button"
            className={SECONDARY}
            onClick={() => {
              setConfirming(false);
            }}
          >
            Keep it
          </button>
        </div>
      ) : (
        <button
          type="button"
          className={SECONDARY}
          disabled={!hasDataset || running}
          onClick={() => {
            setConfirming(true);
          }}
        >
          {running ? 'Resetting…' : 'Reset the demo'}
        </button>
      )}
      {!hasDataset && (
        <p className="mt-3 text-[12px] text-muted">There is no dataset to reset yet.</p>
      )}
      {reset.isError && (
        <div className="mt-4">
          <ProblemAlert error={reset.error} title="Could not reset the demo" />
        </div>
      )}
      {(job.data?.status === 'FAILED' || job.data?.status === 'CANCELLED') && (
        <p role="alert" className="mt-4 text-[13px] text-negative">
          The reset failed{job.data.error ? `: ${job.data.error}` : '.'}
        </p>
      )}
      {outcome?.skipped && (
        <p role="status" className="mt-4 text-[13px] text-soft">
          Another reset was already running, so this one did nothing.
        </p>
      )}
      {outcome && !outcome.skipped && (
        <div role="status" className="mt-4 space-y-2 text-[13px]">
          <p className="text-positive">
            The demo is back to the seed: {COUNT.format(outcome.rowsDeleted)} rows removed,{' '}
            {COUNT.format(outcome.accountsRestored)} accounts restored.
          </p>
          {outcome.restartNeeded && (
            <p className="rounded-md bg-warning-bg px-3 py-2 text-warning">
              The active KB changed. Restart the api and the worker so they load KB v1.
            </p>
          )}
        </div>
      )}
    </Card>
  );
}

function AuditChain() {
  const verify = useVerifyAudit();
  const result = verify.data;
  return (
    <Card
      id="audit-title"
      title="Audit chain"
      note="Every state change writes an audit entry hashed with the one before it, so an edited or deleted entry breaks the chain. Checking reads every entry."
    >
      <div className="flex flex-wrap items-end gap-x-8 gap-y-4">
        <div aria-live="polite" className="min-w-0">
          {result ? (
            result.ok ? (
              <>
                <p className="text-[24px] leading-none text-positive">Intact</p>
                <p className="mt-2 text-[13px] text-muted">
                  <span className="figure text-soft">{COUNT.format(result.checked)}</span> entries
                  checked
                </p>
              </>
            ) : (
              <>
                <p className="text-[24px] leading-none text-negative">Broken</p>
                <p className="mt-2 text-[13px] text-muted">
                  First bad entry:{' '}
                  <span className="figure text-negative">#{result.first_bad_id ?? '?'}</span>, after{' '}
                  <span className="figure">{COUNT.format(result.checked)}</span> checked
                </p>
              </>
            )
          ) : (
            <p className="text-[24px] leading-none text-muted">Not checked</p>
          )}
        </div>
        <button
          type="button"
          className={SECONDARY}
          disabled={verify.isPending}
          onClick={() => {
            verify.mutate();
          }}
        >
          {verify.isPending ? 'Checking…' : result ? 'Check again' : 'Check the chain'}
        </button>
      </div>
      {verify.isError && (
        <div className="mt-4">
          <ProblemAlert error={verify.error} title="Could not check the chain" />
        </div>
      )}
    </Card>
  );
}

function Jobs() {
  const [filter, setFilter] = useState<JobFilter>({});
  const [limit, setLimit] = useState(JOB_PAGE_SIZE);
  const jobs = useJobs(filter, limit);
  const retry = useRetryJob();
  const items = jobs.data?.items ?? [];
  return (
    <div className="mt-6">
      <Card
        id="jobs-title"
        title="Jobs"
        note="The background work: generating, training, evaluating, sweeping. A job is tried up to three times; a failed one can be retried."
        action={
          <div className="flex flex-wrap gap-3">
            <label className="sr-only" htmlFor="job-status">
              Status
            </label>
            <select
              id="job-status"
              className={SELECT}
              value={filter.status ?? ''}
              onChange={(e) => {
                const value = e.target.value as JobStatus | '';
                setFilter((f) => ({ ...f, status: value || undefined }));
                setLimit(JOB_PAGE_SIZE);
              }}
            >
              <option value="">Any status</option>
              {STATUSES.map((s) => (
                <option key={s} value={s}>
                  {keyText(s)}
                </option>
              ))}
            </select>
            <label className="sr-only" htmlFor="job-type">
              Type
            </label>
            <select
              id="job-type"
              className={SELECT}
              value={filter.type ?? ''}
              onChange={(e) => {
                const value = e.target.value as JobType | '';
                setFilter((f) => ({ ...f, type: value || undefined }));
                setLimit(JOB_PAGE_SIZE);
              }}
            >
              <option value="">Any type</option>
              {TYPES.map((t) => (
                <option key={t} value={t}>
                  {keyText(t)}
                </option>
              ))}
            </select>
          </div>
        }
      >
        {jobs.isPending && <p className="text-[14px] text-muted">Loading the jobs…</p>}
        {jobs.isError && <ProblemAlert error={jobs.error} title="Could not load the jobs" />}
        {retry.isError && (
          <div className="mb-4">
            <ProblemAlert error={retry.error} title="Could not retry the job" />
          </div>
        )}
        {jobs.isSuccess && items.length === 0 && (
          <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
            No jobs match.
          </p>
        )}
        {items.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-left text-[14px]">
              <caption className="sr-only">Jobs, newest first</caption>
              <thead className="text-[12px] text-muted">
                <tr className="border-b border-line">
                  {['Job', 'Status', 'Progress', 'Tries', 'Queued', 'Took', ''].map((h, i) => (
                    <th key={i} scope="col" className="py-2 pr-6 font-normal">
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {items.map((job) => (
                  <JobRow
                    key={job.id}
                    job={job}
                    retrying={retry.isPending && retry.variables === job.id}
                    onRetry={() => {
                      retry.mutate(job.id);
                    }}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
        {jobs.data?.next_cursor && (
          <button
            type="button"
            className={`mt-5 ${SECONDARY}`}
            disabled={jobs.isFetching}
            onClick={() => {
              setLimit((n) => n + JOB_PAGE_SIZE);
            }}
          >
            Show more
          </button>
        )}
      </Card>
    </div>
  );
}

interface KindOutcome {
  kind: string;
  reason: string | null;
}

/** A TRAIN_SENSING result's kinds that kept their previous model (#477): `not_trained` (refused
 * or nothing to learn from, with the reason) and `skipped` (no trainer). */
function untrainedKinds(result: JobView['result']): KindOutcome[] {
  if (!result) return [];
  const notTrained = Array.isArray(result.not_trained) ? (result.not_trained as unknown[]) : [];
  const skipped = Array.isArray(result.skipped) ? (result.skipped as unknown[]) : [];
  return [
    ...notTrained.flatMap((entry) => {
      if (typeof entry !== 'object' || entry === null) return [];
      const { kind, reason } = entry as { kind?: unknown; reason?: unknown };
      return typeof kind === 'string'
        ? [{ kind, reason: typeof reason === 'string' ? reason : null }]
        : [];
    }),
    ...skipped.flatMap((kind) =>
      typeof kind === 'string' ? [{ kind, reason: 'no trainer for this kind yet' }] : [],
    ),
  ];
}

function JobRow({
  job,
  retrying,
  onRetry,
}: {
  job: JobView;
  retrying: boolean;
  onRetry: () => void;
}) {
  const took = job.finished_at
    ? (Date.parse(job.finished_at) - Date.parse(job.created_at)) / 1000
    : null;
  const progress = Math.min(Math.max(job.progress, 0), 1);
  return (
    <tr className="border-b border-line align-top last:border-0">
      <td className="py-3 pr-6">
        <span className="text-ink">{keyText(job.type)}</span>
        {job.error && (
          <span className="mt-1 block max-w-[52ch] text-[12px] break-words text-negative">
            {job.error}
          </span>
        )}
        {untrainedKinds(job.result).map(({ kind, reason }) => (
          <span key={kind} className="mt-1 block max-w-[52ch] text-[12px] break-words text-warning">
            {keyText(kind)} not trained{reason ? `: ${reason.replace(/\.$/, '')}` : ''}. Its
            previous model stays.
          </span>
        ))}
      </td>
      <td className={`py-3 pr-6 whitespace-nowrap ${STATUS_TONE[job.status]}`}>
        {job.status === 'RUNNING' && (
          <span aria-hidden className="relative mr-2 inline-flex size-2 align-middle">
            <span className="absolute inline-flex size-full animate-ping rounded-full bg-accent opacity-60" />
            <span className="relative inline-flex size-2 rounded-full bg-accent" />
          </span>
        )}
        {keyText(job.status)}
      </td>
      <td className="py-3 pr-6">
        <div className="flex items-center gap-3">
          <div className="h-1 w-24 rounded-full bg-raised">
            <div
              className={`h-full rounded-full transition-[width] duration-500 ${
                job.status === 'FAILED'
                  ? 'bg-negative'
                  : job.status === 'SUCCEEDED'
                    ? 'bg-positive'
                    : 'bg-accent'
              }`}
              style={{ width: `${String(progress * PERCENT)}%` }}
            />
          </div>
          <span className="figure text-[12px] text-muted">{(progress * PERCENT).toFixed(0)}%</span>
        </div>
      </td>
      <td className="figure py-3 pr-6 text-soft">{job.attempts}</td>
      <td className="py-3 pr-6 whitespace-nowrap text-soft">
        {WHEN.format(new Date(job.created_at))}
      </td>
      <td className="py-3 pr-6 whitespace-nowrap text-soft">
        {took !== null && took < 1 ? 'under 1 s' : duration(took)}
      </td>
      <td className="py-3 text-right">
        {job.status === 'FAILED' && (
          <button
            type="button"
            className={SECONDARY}
            disabled={retrying}
            aria-label={`Retry ${keyText(job.type)}`}
            onClick={onRetry}
          >
            Retry
          </button>
        )}
      </td>
    </tr>
  );
}
