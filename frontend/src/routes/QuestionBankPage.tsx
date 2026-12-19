import { useState } from 'react';
import { Link } from 'react-router';

import { isNotFound } from '../api/client';
import { isFinished } from '../api/demo';
import { useActiveKbVersionId, useKbContent } from '../api/kb';
import {
  useApproveBatch,
  useBatchDecision,
  useFollowDrafting,
  useGenerateVariants,
  useRefreshQuestionBank,
  useReviewVariant,
  useVariants,
  useWaitingBatches,
  type WaitingBatch,
} from '../api/questionBank';
import type { QuestionVariantView, ReviewRequest } from '../api/types';
import { JobFollowAlert } from '../components/JobFollowAlert';
import { ProblemAlert } from '../components/ProblemAlert';
import { RoleGate } from '../components/RoleGate';
import { keyText } from '../lib/format';

/**
 * The question bank review (docs/18 §2 `/kb/questions`, docs/07 §9, #110): drafted wordings and
 * translations of the questions the phone asks, each beside the English original. An FDE
 * approves (optionally editing the question), or rejects, each one; "Approve batch" puts the
 * approved ones into a CANDIDATE KB version, which the FDE then promotes. Nothing here reaches a
 * customer until that promotion (FR-KB-05). Everyone else can read the queue.
 */

const SELECT =
  'rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink transition-colors hover:border-soft focus:border-accent focus:outline-none';
const PRIMARY =
  'rounded-full bg-ink px-4 py-1.5 text-[13px] font-semibold text-ground transition-colors hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';
const MAX_CHARS = 300;
/** The longest withdrawal reason the API takes (`ReviewRequest.reason`, docs/16 "KB"). */
const MAX_REASON_CHARS = 2000;

/** The question probes of the ACTIVE KB version: the sources the customer answers (docs/07 §9). */
function useQuestionProbes() {
  const active = useActiveKbVersionId();
  const kb = useKbContent(active.data ?? undefined);
  const probes = (kb.data?.content.sources ?? [])
    .filter((src) => src.question !== null)
    .map((src) => src.key);
  return { probes, error: active.error ?? kb.error };
}

export const LANGUAGES = [
  { code: 'hi', name: 'Hindi' },
  { code: 'te', name: 'Telugu' },
  { code: 'ta', name: 'Tamil' },
  { code: 'en', name: 'English' },
] as const;
type LanguageCode = (typeof LANGUAGES)[number]['code'];

function languageName(code: string): string {
  return LANGUAGES.find((l) => l.code === code)?.name ?? code;
}

export function QuestionBankPage() {
  return (
    <section aria-labelledby="questions-title" className="max-w-[1320px]">
      <h1 id="questions-title" className="text-[26px] font-semibold tracking-tight">
        Question bank review
      </h1>
      <p className="mt-1 max-w-[80ch] text-[14px] text-muted">
        Drafted wordings and translations of the questions the phone asks. No draft reaches a
        customer until it is approved here and the KB version holding it is promoted.
      </p>
      <RoleGate permission="fde">
        <Draft />
      </RoleGate>
      <Queue />
      <RoleGate permission="fde">
        <Batch />
        <WaitingBatches />
      </RoleGate>
    </section>
  );
}

function Draft() {
  const generate = useGenerateVariants();
  const followed = useFollowDrafting(generate.data?.job_id);
  const ended = followed.data?.status;
  // One drafting job at a time: the page follows only its latest job, so a second Draft while
  // the first may still run would leave the first one's drafts unrefreshed (#308 review). A job
  // whose progress can't be read may still be running, so Draft waits for "Check again". Only a
  // job the server no longer has (404, say after a demo reset) frees it: it can't draft any more.
  const gone = followed.isError && isNotFound(followed.error);
  const drafting =
    generate.isSuccess && !gone && (followed.data === undefined || !isFinished(followed.data));
  const questions = useQuestionProbes();
  const [chosen, setProbe] = useState<string | null>(null);
  // Only a probe the ACTIVE KB still asks: after a KB change the choice falls back to the first.
  const probe =
    chosen !== null && questions.probes.includes(chosen) ? chosen : (questions.probes[0] ?? '');
  const [languages, setLanguages] = useState<ReadonlySet<LanguageCode>>(new Set(['te']));
  return (
    <div className="mt-6 rounded-md bg-surface p-6">
      <h2 className="text-[16px] text-ink">Draft new variants</h2>
      <p className="mt-1 text-[12px] text-muted">
        The model drafts one variant per language; without a model, none are drafted.
      </p>
      <div className="mt-3 flex flex-wrap items-center gap-4">
        <label className="sr-only" htmlFor="draft-probe">
          Question
        </label>
        <select
          id="draft-probe"
          className={SELECT}
          value={probe}
          onChange={(e) => {
            setProbe(e.target.value);
          }}
        >
          {questions.probes.map((p) => (
            <option key={p} value={p}>
              {keyText(p)}
            </option>
          ))}
        </select>
        <fieldset className="flex flex-wrap gap-3 text-[13px]">
          <legend className="sr-only">Languages</legend>
          {LANGUAGES.map((l) => (
            <label key={l.code} className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={languages.has(l.code)}
                onChange={(e) => {
                  const next = new Set(languages);
                  if (e.target.checked) next.add(l.code);
                  else next.delete(l.code);
                  setLanguages(next);
                }}
              />
              {l.name}
            </label>
          ))}
        </fieldset>
        <button
          type="button"
          className={PRIMARY}
          disabled={generate.isPending || drafting || languages.size === 0 || probe === ''}
          onClick={() => {
            generate.mutate({ probe_key: probe, languages: [...languages] });
          }}
        >
          Draft
        </button>
      </div>
      {questions.error && (
        <div className="mt-3">
          <ProblemAlert error={questions.error} title="Could not load the questions" />
        </div>
      )}
      {generate.isError && (
        <div className="mt-3">
          <ProblemAlert error={generate.error} title="Could not start the drafting" />
        </div>
      )}
      {generate.isSuccess && (
        <p role="status" className="mt-3 text-[13px] text-soft">
          {ended === 'SUCCEEDED'
            ? 'Drafting ended. The drafts are below.'
            : ended === 'FAILED' || ended === 'CANCELLED'
              ? `The drafting ${ended === 'FAILED' ? 'failed' : 'was cancelled'}${
                  followed.data?.error ? `: ${followed.data.error}` : '.'
                }`
              : 'Drafting started. The drafts appear below when the job ends.'}
        </p>
      )}
      <JobFollowAlert job={followed} />
      {followed.isError && !gone && (
        <p className="mt-2 text-[12px] text-muted">
          Draft waits until this job&apos;s progress can be read, so its drafts are not missed.
        </p>
      )}
    </div>
  );
}

function Queue() {
  const pending = useVariants('PENDING_REVIEW');
  const refresh = useRefreshQuestionBank();
  // Cards whose review was refused (e.g. a 409: someone else reviewed it), kept with their
  // message until the reviewer asks for a refresh (#308 review).
  const refusals = useRefusals();
  const items = refusals.withKept(pending.data?.pages.flatMap((p) => p.items) ?? []);
  const refreshAll = () => {
    refusals.clear();
    refresh();
  };
  return (
    <div className="mt-6">
      <h2 className="text-[18px] font-semibold text-ink">Waiting for review</h2>
      {pending.isError && (
        <div className="mt-3">
          <ProblemAlert error={pending.error} title="Could not load the drafts" />
        </div>
      )}
      {pending.isPending && <p className="mt-3 text-[13px] text-muted">Loading the drafts…</p>}
      {pending.isSuccess && items.length === 0 && (
        <p className="mt-3 text-[13px] text-muted">No draft is waiting for review.</p>
      )}
      <ul className="mt-3 space-y-4">
        {items.map((v) => (
          <li key={v.id}>
            <VariantCard
              variant={v}
              refusal={refusals.refused.get(v.id)?.error}
              onRefused={refusals.keep}
              onReviewed={refusals.release}
              onRefresh={refreshAll}
            />
          </li>
        ))}
      </ul>
      {pending.hasNextPage && (
        <button
          type="button"
          className={`mt-4 ${SECONDARY}`}
          disabled={pending.isFetchingNextPage}
          onClick={() => {
            void pending.fetchNextPage();
          }}
        >
          {pending.isFetchingNextPage ? 'Loading…' : 'Load more'}
        </button>
      )}
    </div>
  );
}

/** The options, each text marked with its language (the key's label is the page's English). */
function OptionList({ options, lang }: { options: QuestionVariantView['options']; lang: string }) {
  return (
    <ul className="mt-2 space-y-0.5 text-[12px] text-soft">
      {options.map((o) => (
        <li key={o.key}>
          <span className="text-muted">{keyText(o.key)}:</span> <span lang={lang}>{o.text}</span>
        </li>
      ))}
    </ul>
  );
}

/** A refused review or withdrawal: the variant as the card or row showed it, and why. */
interface Refusal {
  variant: QuestionVariantView;
  error: Error;
}

function VariantCard({
  variant,
  refusal,
  onRefused,
  onReviewed,
  onRefresh,
}: {
  variant: QuestionVariantView;
  /** Why this card's last review was refused, kept by the queue until a refresh. */
  refusal: Error | undefined;
  /** The review was refused: the queue keeps this card, and its message, until a refresh. */
  onRefused: (variant: QuestionVariantView, error: Error) => void;
  onReviewed: (id: string) => void;
  /** "Refresh the queue": lets the kept cards go and reloads the lists. */
  onRefresh: () => void;
}) {
  const review = useReviewVariant({
    onRefused: (error) => {
      onRefused(variant, error);
    },
    onReviewed: () => {
      onReviewed(variant.id);
    },
  });
  const decide = (body: Omit<ReviewRequest, 'id'>) => {
    review.mutate({ id: variant.id, ...body });
  };
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(variant.text);
  const titleId = `variant-${variant.id}`;
  return (
    <article aria-labelledby={titleId} className="rounded-md bg-surface p-6">
      <h3 id={titleId} className="text-[14px] text-ink">
        {keyText(variant.probe_key)} · {languageName(variant.language)}
        {variant.generated_by === 'LLM' && (
          <span className="ml-2 rounded-full border border-control px-2 py-0.5 text-[11px] text-muted">
            AI-drafted
          </span>
        )}
      </h3>
      <div className="mt-3 grid gap-6 md:grid-cols-2">
        <div>
          <p className="text-[12px] text-muted">
            English original{variant.original ? ` (${variant.original.variant_id})` : ''}
          </p>
          {variant.original ? (
            <>
              <p lang="en" className="mt-1 text-[14px]">
                {variant.original.text}
              </p>
              <OptionList options={variant.original.options} lang="en" />
            </>
          ) : (
            <p className="mt-1 text-[13px] text-muted">The ACTIVE KB has no English original.</p>
          )}
        </div>
        <div>
          <p className="text-[12px] text-muted">Draft</p>
          {editing ? (
            <>
              <label className="sr-only" htmlFor={`edit-${variant.id}`}>
                Edited question
              </label>
              <textarea
                id={`edit-${variant.id}`}
                disabled={review.isPending}
                lang={variant.language}
                className="mt-1 w-full rounded-md border border-control bg-raised p-2 text-[14px]"
                rows={3}
                maxLength={MAX_CHARS}
                value={text}
                onChange={(e) => {
                  setText(e.target.value);
                }}
              />
            </>
          ) : (
            <p lang={variant.language} className="mt-1 text-[14px]">
              {variant.text}
            </p>
          )}
          <OptionList options={variant.options} lang={variant.language} />
        </div>
      </div>
      <RoleGate permission="fde">
        <div className="mt-4 flex flex-wrap gap-3">
          <button
            type="button"
            className={PRIMARY}
            disabled={review.isPending || text.trim() === ''}
            onClick={() => {
              decide({
                decision: 'APPROVE',
                edited_text: editing && text !== variant.text ? text : null,
              });
            }}
          >
            {editing ? 'Approve with edit' : 'Approve'}
          </button>
          {!editing && (
            <button
              type="button"
              className={SECONDARY}
              disabled={review.isPending}
              onClick={() => {
                setEditing(true);
              }}
            >
              Edit
            </button>
          )}
          <button
            type="button"
            className={SECONDARY}
            disabled={review.isPending}
            onClick={() => {
              decide({ decision: 'REJECT', edited_text: null });
            }}
          >
            Reject
          </button>
        </div>
      </RoleGate>
      {refusal !== undefined && !review.isPending && (
        <div className="mt-3">
          {/* The queue keeps a refused card, so this stays until the reviewer refreshes. */}
          <ProblemAlert error={refusal} title="Could not record the review" />
          <button type="button" className={`mt-2 ${SECONDARY}`} onClick={onRefresh}>
            Refresh the queue
          </button>
        </div>
      )}
    </article>
  );
}

/** Sorted as the API lists the variants: oldest first, then by id. */
function byCreation(a: QuestionVariantView, b: QuestionVariantView): number {
  return a.created_at.localeCompare(b.created_at) || a.id.localeCompare(b.id);
}

/**
 * Rows whose action was refused, kept by id with their message until the user refreshes: any
 * other refresh (another row's action, a `job.updated`) would otherwise drop a row the server no
 * longer lists, message and all (#308 review, #450). Kept by id, not on the row: the row may
 * have left the list before its answer came.
 */
function useRefusals() {
  const [refused, setRefused] = useState<ReadonlyMap<string, Refusal>>(new Map());
  return {
    refused,
    /** The listed variants, plus the refused ones the list has dropped, in the list's order. */
    withKept: (listed: readonly QuestionVariantView[]): QuestionVariantView[] => {
      const ids = new Set(listed.map((v) => v.id));
      const kept = [...refused.values()].map((r) => r.variant).filter((v) => !ids.has(v.id));
      return [...listed, ...kept].sort(byCreation);
    },
    keep: (variant: QuestionVariantView, error: Error): void => {
      setRefused((m) => new Map(m).set(variant.id, { variant, error }));
    },
    release: (id: string): void => {
      setRefused((m) => {
        const next = new Map(m);
        next.delete(id);
        return next;
      });
    },
    clear: (): void => {
      setRefused(new Map());
    },
  };
}

/**
 * An approved variant that no KB version holds yet. An FDE can take the approval back, with a
 * reason the API requires (docs/07 §9, #374): it becomes REJECTED and leaves the batch. A 409
 * (batched or withdrawn meanwhile) keeps the row, and its message, until the list is refreshed
 * (#450).
 */
function WaitingVariant({
  variant,
  refusal,
  onRefused,
  onWithdrawn,
  onRefresh,
}: {
  variant: QuestionVariantView;
  /** Why this row's last withdrawal was refused, kept by the batch card until a refresh. */
  refusal: Error | undefined;
  onRefused: (variant: QuestionVariantView, error: Error) => void;
  onWithdrawn: (id: string) => void;
  /** "Refresh the list": lets the kept rows go and reloads the lists. */
  onRefresh: () => void;
}) {
  const withdraw = useReviewVariant({
    onRefused: (error) => {
      onRefused(variant, error);
    },
    onReviewed: () => {
      onWithdrawn(variant.id);
    },
  });
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState('');
  const label = `${keyText(variant.probe_key)} · ${languageName(variant.language)}`;
  const reasonId = `withdraw-${variant.id}`;
  return (
    <li aria-label={label} className="py-3">
      <p className="text-[12px] text-muted">{label}</p>
      <p lang={variant.language} className="mt-1 text-[14px]">
        {variant.text}
      </p>
      {/* Batch, and so this row, renders only with `fde`. */}
      {asking ? (
        <div className="mt-2">
          <label className="text-[12px] text-muted" htmlFor={reasonId}>
            Why is the approval taken back?
          </label>
          <textarea
            id={reasonId}
            disabled={withdraw.isPending}
            className="mt-1 w-full rounded-md border border-control bg-raised p-2 text-[14px]"
            rows={2}
            maxLength={MAX_REASON_CHARS}
            value={reason}
            onChange={(e) => {
              setReason(e.target.value);
            }}
          />
          <div className="mt-2 flex flex-wrap gap-3">
            <button
              type="button"
              className={PRIMARY}
              disabled={withdraw.isPending || reason.trim() === ''}
              onClick={() => {
                withdraw.mutate({
                  id: variant.id,
                  decision: 'WITHDRAW',
                  edited_text: null,
                  reason: reason.trim(),
                });
              }}
            >
              Withdraw the approval
            </button>
            <button
              type="button"
              className={SECONDARY}
              disabled={withdraw.isPending}
              onClick={() => {
                setAsking(false);
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          className={`mt-2 ${SECONDARY}`}
          onClick={() => {
            setAsking(true);
          }}
        >
          Withdraw
        </button>
      )}
      {refusal !== undefined && !withdraw.isPending && (
        <div className="mt-2">
          <ProblemAlert error={refusal} title="Could not withdraw the approval" />
          <button type="button" className={`mt-2 ${SECONDARY}`} onClick={onRefresh}>
            Refresh the list
          </button>
        </div>
      )}
    </li>
  );
}

function Batch() {
  // What the batch would take, counted by the server (`included=false`), not page 1 filtered here.
  const approved = useVariants('APPROVED', false);
  const batch = useApproveBatch();
  const refresh = useRefreshQuestionBank();
  const refusals = useRefusals();
  // A count only from the server's current answer: not "0" while loading, nor a cached count
  // after a failed re-read (TanStack Query keeps the old data then).
  const waiting = approved.isError ? undefined : approved.data?.pages.flatMap((p) => p.items);
  const more = approved.hasNextPage;
  // The rows: the waiting variants, plus refused withdrawals the list has dropped. Only `waiting`
  // is counted and sent to "Approve batch": a kept row is no longer the server's.
  const rows = refusals.withKept(waiting ?? []);
  const refreshAll = () => {
    refusals.clear();
    refresh();
  };
  return (
    <div className="mt-8 rounded-md bg-surface p-6">
      <h2 className="text-[16px] text-ink">Approve batch</h2>
      <p className="mt-1 text-[12px] text-muted">
        {waiting === undefined
          ? approved.isError
            ? 'The approved variants could not be counted.'
            : 'Counting the approved variants…'
          : more
            ? `More than ${String(waiting.length)} approved variants are waiting for a KB version.`
            : waiting.length === 1
              ? '1 approved variant is waiting for a KB version.'
              : `${String(waiting.length)} approved variants are waiting for a KB version.`}{' '}
        The batch becomes a candidate KB version, promoted below.
      </p>
      {rows.length > 0 && (
        <ul aria-label="Approved, waiting for a batch" className="mt-3 divide-y divide-line">
          {rows.map((v) => (
            <WaitingVariant
              key={v.id}
              variant={v}
              refusal={refusals.refused.get(v.id)?.error}
              onRefused={refusals.keep}
              onWithdrawn={refusals.release}
              onRefresh={refreshAll}
            />
          ))}
        </ul>
      )}
      {waiting !== undefined && more && (
        <button
          type="button"
          className={`mt-3 ${SECONDARY}`}
          disabled={approved.isFetchingNextPage}
          onClick={() => {
            void approved.fetchNextPage();
          }}
        >
          {approved.isFetchingNextPage ? 'Loading…' : 'Load more'}
        </button>
      )}
      {approved.isError && (
        <div className="mt-3">
          <ProblemAlert error={approved.error} title="Could not load the approved variants" />
          <button
            type="button"
            className={`mt-2 ${SECONDARY}`}
            disabled={approved.isFetching}
            onClick={() => {
              void approved.refetch();
            }}
          >
            Try again
          </button>
        </div>
      )}
      <button
        type="button"
        className={`mt-3 ${PRIMARY}`}
        disabled={batch.isPending || waiting === undefined || waiting.length === 0}
        onClick={() => {
          batch.mutate((waiting ?? []).map((v) => v.id));
        }}
      >
        Approve batch
      </button>
      {batch.isError && (
        <div className="mt-3">
          <ProblemAlert error={batch.error} title="Could not make the KB version" />
          {waiting?.length === 0 && (
            <p className="mt-2 text-[13px] text-soft">
              No approved variant is waiting now, so the batch may have gone through before the
              error. Look for a new CANDIDATE on the KB page.
            </p>
          )}
        </div>
      )}
      {batch.isSuccess && (
        <p role="status" className="mt-3 text-[13px] text-soft">
          Candidate KB version {batch.data.kb_version_id} holds{' '}
          {batch.data.variant_count === 1
            ? '1 variant'
            : `${String(batch.data.variant_count)} variants`}
          .
        </p>
      )}
    </div>
  );
}

function variantCountText(count: number): string {
  return count === 1 ? '1 approved variant' : `${String(count)} approved variants`;
}

/** The batches nobody has promoted or rejected yet (#522), found again after a reload. */
function WaitingBatches() {
  const waiting = useWaitingBatches();
  // Kept here: a promoted batch leaves the list, and its row with it.
  const [done, setDone] = useState<string | null>(null);
  const batches = waiting.data?.batches ?? [];
  return (
    <>
      <p role="status" className="mt-3 text-[13px] text-soft">
        {done}
      </p>
      {waiting.isError && (
        <div className="mt-3">
          <ProblemAlert error={waiting.error} title="Could not look for batches to promote" />
          <button
            type="button"
            className={`mt-2 ${SECONDARY}`}
            disabled={waiting.isFetching}
            onClick={() => {
              void waiting.refetch();
            }}
          >
            Try again
          </button>
        </div>
      )}
      {batches.length > 0 && (
        <section aria-labelledby="promote-title" className="mt-5 rounded-md bg-surface p-6">
          <h2 id="promote-title" className="text-[16px] text-ink">
            Promote a batch
          </h2>
          <ul className="mt-3 divide-y divide-line">
            {batches.map((batch) => (
              <BatchToPromote
                key={batch.versionId}
                batch={batch}
                activeId={waiting.data?.activeId ?? null}
                onDone={setDone}
              />
            ))}
          </ul>
        </section>
      )}
    </>
  );
}

/**
 * One batch's version: promote it, after a confirmation that says what changes, while the version
 * it was built on is still in use. Otherwise the API would refuse it (`KB_STALE_PARENT`), so the
 * way on is to reject it, which sends its variants back to wait for a new batch (docs/07 §9).
 */
function BatchToPromote({
  batch,
  activeId,
  onDone,
}: {
  batch: WaitingBatch;
  activeId: number | null;
  onDone: (text: string) => void;
}) {
  const decide = useBatchDecision(batch.versionId);
  const [confirming, setConfirming] = useState(false);
  const name = `KB version ${String(batch.versionId)}`;
  const variants = variantCountText(batch.variantCount);
  const stale = activeId !== null && batch.parentId !== activeId;
  const send = (action: 'promote' | 'reject') => {
    decide
      .mutateAsync(action)
      .then(() => {
        onDone(
          action === 'promote'
            ? `${name} is in use: new sessions can ask its ${variants}.`
            : `${name} is rejected: its ${variants} can go into a new batch.`,
        );
      })
      .catch(() => undefined) // shown from decide.error
      .finally(() => {
        setConfirming(false);
      });
  };
  return (
    <li aria-label={name} className="py-3 first:pt-0 last:pb-0">
      <p className="text-[13px] text-soft">
        <Link
          to={`/kb?v=${String(batch.versionId)}`}
          className="text-accent underline-offset-2 hover:underline"
        >
          {name}
        </Link>{' '}
        adds {variants}.
        {stale &&
          ` It was built on version ${String(batch.parentId)}, but version ${String(activeId)} is in use now, so it cannot be promoted. Reject it, then approve the batch again.`}
      </p>
      {stale ? (
        <button
          type="button"
          className={`mt-2 ${SECONDARY}`}
          disabled={decide.isPending}
          onClick={() => {
            send('reject');
          }}
        >
          Reject version {batch.versionId}
        </button>
      ) : confirming ? (
        <div role="group" aria-label="Confirm" className="mt-2 space-y-2 text-[13px]">
          <p>
            {activeId === null ? 'The version in use' : `Version ${String(activeId)}`} is retired,
            and every later session can ask the new wording.
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              className={PRIMARY}
              disabled={decide.isPending}
              onClick={() => {
                send('promote');
              }}
            >
              Yes, promote it
            </button>
            <button
              type="button"
              className={SECONDARY}
              disabled={decide.isPending}
              onClick={() => {
                setConfirming(false);
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          className={`mt-2 ${PRIMARY}`}
          disabled={decide.isPending}
          onClick={() => {
            decide.reset();
            setConfirming(true);
          }}
        >
          Promote version {batch.versionId}
        </button>
      )}
      {decide.isError && (
        <div className="mt-3">
          <ProblemAlert
            error={decide.error}
            title={decide.variables === 'reject' ? 'Could not reject it' : 'Could not promote it'}
          />
        </div>
      )}
    </li>
  );
}
