import { useEffect, useState } from 'react';
import { useParams } from 'react-router';

import {
  type Approval,
  useApproveLiens,
  useChase,
  useCloseChase,
  useReleaseLien,
  type ChaseCandidate,
  type ChaseLien,
  type ChaseView,
} from '../api/chase';
import { ApiError } from '../api/client';
import { ChaseGraph, OnwardFeed, maskAccount } from '../components/ChaseGraph';
import { MoneyText, formatPaise } from '../components/MoneyText';
import { ProblemAlert } from '../components/ProblemAlert';
import { RoleGate } from '../components/RoleGate';
import { humanise } from '../lib/format';

const SECOND_MS = 1_000;
const SECONDS_PER_MINUTE = 60;

export { maskAccount };

/** The golden-hour timer (docs/10 §7): the time left, or that it has ended. */
export function goldenHourLabel(endsAt: string, now: number): string {
  const seconds = Math.ceil((Date.parse(endsAt) - now) / SECOND_MS);
  if (seconds <= 0) return 'Golden hour ended';
  const minutes = Math.floor(seconds / SECONDS_PER_MINUTE);
  const rest = String(seconds % SECONDS_PER_MINUTE).padStart(2, '0');
  return `${String(minutes)} min ${rest} s left`;
}

/** Money recovered within the golden hour (docs/10 §6 `golden_hour_recovery_ratio`): every lien
 * placed by the deadline, including one released since; a lien placed later does not count. */
export function recoveredPaise(liens: readonly ChaseLien[], goldenHourEndsAt: string): number {
  const deadline = Date.parse(goldenHourEndsAt);
  return liens
    .filter((l) => l.placed_at !== null && Date.parse(l.placed_at) <= deadline)
    .reduce((sum, l) => sum + l.amount_paise, 0);
}

/** An account the mule sweep has not scored yet (docs/10 §4): it is ranked with the fallback
 * score, so its recommendation is not one the screen can stand behind. */
function unscored(candidate: ChaseCandidate): boolean {
  return candidate.p_mule === null || candidate.recommended === null;
}

/** What "Approve selected" starts with (docs/10 §5 step 1): the recommended candidates that
 * have a mule score, best first, up to the most one approval may take. */
export function defaultSelection(
  free: readonly ChaseCandidate[],
  maxPerRound: number,
): ReadonlySet<string> {
  return new Set(
    free
      .filter((c) => c.recommended === true && !unscored(c))
      .slice(0, maxPerRound)
      .map((c) => c.id),
  );
}

/** A candidate's state: its lien's status once it has one, else what the scoring says. */
export function candidateStatus(candidate: ChaseCandidate, lien: ChaseLien | undefined): string {
  if (lien) return humanise(lien.status);
  if (unscored(candidate)) return 'Not scored';
  return candidate.recommended ? 'Recommended' : 'Not recommended';
}

/** Whether two approvals name the same candidates, in any order. */
export function sameCandidates(a: readonly string[], b: readonly string[]): boolean {
  const set = new Set(a);
  return set.size === new Set(b).size && b.every((id) => set.has(id));
}

function useNow(intervalMs: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => {
      setNow(Date.now());
    }, intervalMs);
    return () => {
      clearInterval(id);
    };
  }, [intervalMs]);
  return now;
}

function probability(p: number | null): string {
  return p === null ? '—' : p.toFixed(2);
}

function muleScore(p: number | null): string {
  return p === null ? 'Not scored' : p.toFixed(2);
}

function Money({ paise }: { paise: number | null }) {
  return paise === null ? <>—</> : <MoneyText paise={paise} />;
}

/** The longest release reason the API takes (`ReleaseLien.reason`, docs/16). */
const MAX_REASON_CHARS = 500;

/**
 * Whether a failed action still has something to say. Once the re-read shows the action done, a
 * lost answer does not (it went through); a refusal does: someone else did it first (409).
 */
function stillFailed(error: Error | null, done: boolean): error is Error {
  return error !== null && (!done || error instanceof ApiError);
}

const PRIMARY =
  'rounded-full bg-ink px-4 py-2 text-[13px] font-semibold text-ground hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-2 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';
const TH = 'py-2 pr-6 font-normal';
const TD = 'py-3 pr-6';

/** The Chase screen (docs/10 §7, docs/18 §2 `/chase/:id`). */
export function ChasePage() {
  const { id = '' } = useParams();
  const chase = useChase(id);
  return (
    <section aria-labelledby="chase-title" className="max-w-[1320px]">
      <h1 id="chase-title" className="text-[26px] font-semibold tracking-tight">
        Chase
      </h1>
      <p className="mt-1 text-[14px] text-muted">
        Stolen money traced through the accounts it reached, and the liens that hold it.
      </p>
      {chase.isPending && <p className="mt-4 text-[14px] text-muted">Loading the chase…</p>}
      {chase.isError && (
        <div className="mt-4 max-w-xl">
          <ProblemAlert
            error={chase.error}
            title={chase.data ? 'Could not refresh the chase' : 'Could not load the chase'}
          />
        </div>
      )}
      {/* Kept through a failed refresh, so an unanswered approval keeps its key and message.
          Keyed by operation: a selection or a message never carries over to another one. */}
      {chase.data && <ChaseDetail key={chase.data.id} chase={chase.data} />}
    </section>
  );
}

function ChaseDetail({ chase }: { chase: ChaseView }) {
  const now = useNow(SECOND_MS);
  const open = chase.status === 'OPEN';
  const recovered = recoveredPaise(chase.liens, chase.golden_hour_ends_at);
  return (
    <div className="mt-6 space-y-6">
      <div className="grid gap-4 md:grid-cols-3">
        <div className="rounded-md bg-surface px-6 py-4">
          <p className="text-[12px] text-muted">Status</p>
          <p className="mt-1 text-[18px] text-ink">{humanise(chase.status)}</p>
        </div>
        <div className="rounded-md bg-surface px-6 py-4">
          <p className="text-[12px] text-muted">Golden hour</p>
          <p role="timer" className="figure mt-1 text-[18px] text-ink">
            {goldenHourLabel(chase.golden_hour_ends_at, now)}
          </p>
        </div>
        <div className="rounded-md bg-surface px-6 py-4">
          <p id="recovered-label" className="text-[12px] text-muted">
            Recovered within the golden hour
          </p>
          <p className="figure mt-1 text-[18px] text-ink">
            <MoneyText paise={recovered} />{' '}
            <span className="text-[14px] text-muted">
              of <MoneyText paise={chase.reported_loss_paise} />
            </span>
          </p>
          <div
            role="meter"
            aria-labelledby="recovered-label"
            aria-valuemin={0}
            aria-valuemax={chase.reported_loss_paise}
            aria-valuenow={recovered}
            aria-valuetext={`${formatPaise(recovered)} of ${formatPaise(chase.reported_loss_paise)}`}
            className="mt-2 h-1.5 overflow-hidden rounded-full bg-raised"
          >
            <div
              className="h-full bg-positive"
              style={{
                width: `${String(
                  chase.reported_loss_paise > 0
                    ? Math.min((recovered / chase.reported_loss_paise) * 100, 100)
                    : 0,
                )}%`,
              }}
            />
          </div>
        </div>
      </div>
      <RoleGate permission="chase:write">
        <CloseChase chase={chase} open={open} />
      </RoleGate>
      <ChaseGraph graph={chase.graph} />
      <Candidates chase={chase} open={open} />
      <Liens chase={chase} />
      <OnwardFeed graph={chase.graph} />
    </div>
  );
}

/** Close by hand, at any time (docs/10 §5 step 7), after a confirmation that says what stops. */
function CloseChase({ chase, open }: { chase: ChaseView; open: boolean }) {
  const close = useCloseChase(chase.id);
  // The key of the close being confirmed: a retry after a lost answer sends the same one.
  const [key, setKey] = useState<string | null>(null);
  return (
    <div>
      {open && key === null && (
        <button
          type="button"
          className={SECONDARY}
          onClick={() => {
            close.reset();
            setKey(crypto.randomUUID());
          }}
        >
          Close the chase
        </button>
      )}
      {open && key !== null && (
        <div role="group" aria-label="Confirm the close" className="space-y-2 text-[13px]">
          <p>
            The money is no longer traced and no more liens can be approved. Liens already placed
            stay, and a ticket already sent is still answered. A closed chase cannot be reopened.
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              className={PRIMARY}
              disabled={close.isPending}
              onClick={() => {
                close.mutate(key);
              }}
            >
              {close.isPending ? 'Closing…' : 'Yes, close it'}
            </button>
            <button
              type="button"
              className={SECONDARY}
              disabled={close.isPending}
              onClick={() => {
                close.reset();
                setKey(null);
              }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      <p role="status" className="sr-only">
        {close.isSuccess ? 'The chase is closed.' : ''}
      </p>
      {stillFailed(close.error, !open) && (
        <div className="mt-3 max-w-xl">
          <ProblemAlert error={close.error} title="Could not close the chase" />
        </div>
      )}
    </div>
  );
}

function Candidates({ chase, open }: { chase: ChaseView; open: boolean }) {
  const approve = useApproveLiens(chase.id);
  const liens = new Map(chase.liens.map((l) => [l.candidate_id, l]));
  const free = chase.candidates.filter((c) => !liens.has(c.id));
  // docs/10 §5 step 1: the recommended candidates are selected until the investigator changes it.
  const [picked, setPicked] = useState<ReadonlySet<string> | null>(null);
  // The approval last sent and not yet answered with success: sending the same candidates again
  // reuses its key, so a response lost on the way is not taken for a second approval.
  const [last, setLast] = useState<Approval | null>(null);
  // An approval whose answer was lost but which committed: the re-read shows its liens. It
  // succeeded, so its error goes and the selection starts again from the default.
  const committed =
    approve.isError && last !== null && last.candidateIds.every((id) => liens.has(id));
  const chosen = (committed ? null : picked) ?? defaultSelection(free, chase.max_liens_per_round);
  const selected = free.filter((c) => chosen.has(c.id));
  const toggle = (id: string) => {
    if (committed) {
      // The unanswered approval went through: settle it, so the selection below (the default
      // it restarted from) is the investigator's to change, and a new approval gets a new key.
      approve.reset();
      setLast(null);
    }
    const next = new Set(selected.map((c) => c.id));
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPicked(next);
  };
  if (chase.candidates.length === 0) {
    return (
      <p className="rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
        No account still holds enough of the traced money to freeze.
      </p>
    );
  }
  return (
    <section aria-labelledby="candidates-title">
      <div className="flex flex-wrap items-end gap-4">
        <h2 id="candidates-title" className="text-[16px] font-semibold">
          Freeze candidates
        </h2>
        <RoleGate permission="chase:write">
          {open && free.length > 0 && (
            <button
              type="button"
              disabled={selected.length === 0 || approve.isPending}
              className={`ml-auto ${PRIMARY}`}
              onClick={() => {
                const ids = selected.map((c) => c.id);
                const same = last !== null && sameCandidates(last.candidateIds, ids);
                const approval = same ? last : { candidateIds: ids, key: crypto.randomUUID() };
                setLast(approval);
                approve.mutate(approval, {
                  onSuccess: () => {
                    setPicked(null);
                    setLast(null);
                  },
                });
              }}
            >
              {approve.isPending ? 'Approving…' : `Approve selected (${String(selected.length)})`}
            </button>
          )}
        </RoleGate>
      </div>
      <p role="status" className="sr-only">
        {approve.isPending ? 'Approving the selected liens…' : ''}
        {approve.isSuccess ? 'The selected liens are approved.' : ''}
      </p>
      {approve.isError && !committed && (
        <div className="mt-3 max-w-xl">
          <ProblemAlert error={approve.error} title="Could not approve the liens" />
        </div>
      )}
      <div className="mt-3 overflow-x-auto rounded-md bg-surface px-8 py-5">
        <table className="w-full min-w-[1060px] text-left text-[14px]">
          <caption className="sr-only">Freeze candidates, highest net value first</caption>
          <thead className="text-[12px] text-muted">
            <tr className="border-b border-line">
              <RoleGate permission="chase:write">
                <th scope="col" className={TH}>
                  <span className="sr-only">Select</span>
                </th>
              </RoleGate>
              <th scope="col" className={TH}>
                Account
              </th>
              <th scope="col" className={TH}>
                Bank
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Hop
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Traced now
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Still there
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Mule score
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Expected recovery
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Wrongful cost
              </th>
              <th scope="col" className={`${TH} text-right`}>
                Net
              </th>
              <th scope="col" className="py-2 font-normal">
                Status
              </th>
            </tr>
          </thead>
          <tbody>
            {chase.candidates.map((c) => {
              const lien = liens.get(c.id);
              const account = maskAccount(c.account_id);
              return (
                <tr key={c.id} className="border-b border-line last:border-0">
                  <RoleGate permission="chase:write">
                    <td className={TD}>
                      {open && !lien && (
                        <label className="-m-1 inline-flex size-6 cursor-pointer items-center justify-center">
                          <input
                            type="checkbox"
                            aria-label={`Select account ${account}`}
                            className="size-4 accent-[var(--color-accent)]"
                            checked={selected.some((s) => s.id === c.id)}
                            // An approval in flight takes the selection it was sent with.
                            disabled={approve.isPending}
                            onChange={() => {
                              toggle(c.id);
                            }}
                          />
                        </label>
                      )}
                    </td>
                  </RoleGate>
                  <th scope="row" className={`${TD} font-mono font-normal text-ink`}>
                    {account}
                  </th>
                  <td className={`${TD} text-soft`}>{c.bank_code}</td>
                  <td className={`${TD} figure text-right text-soft`}>{c.hop}</td>
                  <td className={`${TD} figure text-right text-ink`}>
                    <MoneyText paise={c.taint_paise} />
                  </td>
                  <td className={`${TD} figure text-right text-soft`}>
                    {probability(c.p_present)}
                  </td>
                  <td className={`${TD} figure text-right text-soft`}>{muleScore(c.p_mule)}</td>
                  <td className={`${TD} figure text-right text-soft`}>
                    <Money paise={c.erv_paise} />
                  </td>
                  <td className={`${TD} figure text-right text-soft`}>
                    <Money paise={c.wrongful_cost_paise} />
                  </td>
                  <td
                    className={`${TD} figure text-right ${
                      c.net_paise !== null && c.net_paise < 0 ? 'text-negative' : 'text-ink'
                    }`}
                  >
                    <Money paise={c.net_paise} />
                  </td>
                  <td className="py-3 text-soft">{candidateStatus(c, lien)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Liens({ chase }: { chase: ChaseView }) {
  const tickets = new Map(chase.tickets.map((t) => [t.lien_id, t]));
  const release = useReleaseLien(chase.id);
  // The lien being released. Kept after an answer, so a refusal still names its lien.
  const [asked, setAsked] = useState<ChaseLien | null>(null);
  const current = chase.liens.find((l) => l.id === asked?.id);
  return (
    <section aria-labelledby="liens-title">
      <h2 id="liens-title" className="text-[16px] font-semibold">
        Liens and tickets
      </h2>
      {chase.liens.length === 0 ? (
        <p className="mt-3 rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
          No lien yet. A lien exists only once an investigator approves a candidate.
        </p>
      ) : (
        <div className="mt-3 overflow-x-auto rounded-md bg-surface px-8 py-5">
          <table className="w-full min-w-[720px] text-left text-[14px]">
            <caption className="sr-only">Liens, with the ticket sent to another bank</caption>
            <thead className="text-[12px] text-muted">
              <tr className="border-b border-line">
                <th scope="col" className={TH}>
                  Account
                </th>
                <th scope="col" className={TH}>
                  Bank
                </th>
                <th scope="col" className={`${TH} text-right`}>
                  Lien
                </th>
                <th scope="col" className={TH}>
                  Status
                </th>
                <th scope="col" className={TH}>
                  Ticket
                </th>
                <RoleGate permission="chase:write">
                  <th scope="col" className="py-2 font-normal">
                    <span className="sr-only">Action</span>
                  </th>
                </RoleGate>
              </tr>
            </thead>
            <tbody>
              {chase.liens.map((lien) => {
                const ticket = tickets.get(lien.id);
                return (
                  <tr key={lien.id} className="border-b border-line last:border-0">
                    <th scope="row" className={`${TD} font-mono font-normal text-ink`}>
                      {maskAccount(lien.account_id)}
                    </th>
                    <td className={`${TD} text-soft`}>{lien.bank_code}</td>
                    <td className={`${TD} figure text-right text-ink`}>
                      <MoneyText paise={lien.amount_paise} />
                    </td>
                    <td className={`${TD} text-soft`}>{humanise(lien.status)}</td>
                    <td className={`${TD} text-soft`}>
                      {ticket ? humanise(ticket.status) : 'None (this bank)'}
                    </td>
                    <RoleGate permission="chase:write">
                      <td className="py-3">
                        {lien.status === 'PLACED' && (
                          <button
                            type="button"
                            aria-label={`Release the lien on ${maskAccount(lien.account_id)}`}
                            className="text-soft underline underline-offset-4 hover:text-ink disabled:opacity-50"
                            disabled={release.isPending}
                            onClick={() => {
                              release.reset();
                              setAsked(lien);
                            }}
                          >
                            Release
                          </button>
                        )}
                      </td>
                    </RoleGate>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <RoleGate permission="chase:write">
        {current?.status === 'PLACED' && (
          <ReleaseForm
            key={current.id}
            lien={current}
            pending={release.isPending}
            onRelease={(reason, key) => {
              release.mutate({ lienId: current.id, reason, key });
            }}
            onCancel={() => {
              release.reset();
              setAsked(null);
            }}
          />
        )}
        <p role="status" className="sr-only">
          {release.isSuccess && asked
            ? `The lien on ${maskAccount(asked.account_id)} is released.`
            : ''}
        </p>
        {asked && stillFailed(release.error, current?.status !== 'PLACED') && (
          <div className="mt-3 max-w-xl">
            <ProblemAlert
              error={release.error}
              title={`Could not release the lien on ${maskAccount(asked.account_id)}`}
            />
          </div>
        )}
      </RoleGate>
    </section>
  );
}

/** The reason a release needs (docs/05 §6), and its confirmation: what the release lets go. */
function ReleaseForm({
  lien,
  pending,
  onRelease,
  onCancel,
}: {
  lien: ChaseLien;
  pending: boolean;
  onRelease: (reason: string, key: string) => void;
  onCancel: () => void;
}) {
  const [reason, setReason] = useState('');
  // One key per reason: the same request again reuses it, a changed one is a new request.
  const [key, setKey] = useState(() => crypto.randomUUID());
  const account = maskAccount(lien.account_id);
  return (
    <form
      aria-label={`Release the lien on ${account}`}
      className="mt-3 space-y-3 rounded-md bg-surface px-8 py-5 text-[13px]"
      onSubmit={(event) => {
        event.preventDefault();
        if (reason.trim() !== '') onRelease(reason.trim(), key);
      }}
    >
      <p>
        <MoneyText paise={lien.amount_paise} /> on {account} can move again. A released lien cannot
        be placed again in this chase.
      </p>
      <label className="block text-[12px] text-muted">
        Why is the lien released?
        <input
          value={reason}
          maxLength={MAX_REASON_CHARS}
          disabled={pending}
          onChange={(event) => {
            setReason(event.target.value);
            setKey(crypto.randomUUID());
          }}
          className="mt-1 block w-full max-w-[60ch] rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink"
        />
      </label>
      <div className="flex gap-2">
        <button type="submit" className={PRIMARY} disabled={pending || reason.trim() === ''}>
          {pending ? 'Releasing…' : 'Yes, release it'}
        </button>
        <button type="button" className={SECONDARY} disabled={pending} onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}
