import { useState } from 'react';
import { useNavigate } from 'react-router';

import { type NewReview, useOpenReview } from '../api/cases';
import { ProblemAlert } from './ProblemAlert';

/** The longest reason the API takes (`OpenReview.reason`, docs/16). */
const MAX_REASON_CHARS = 500;
const UUID = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

const PRIMARY =
  'rounded-full bg-ink px-4 py-1.5 text-[13px] font-semibold text-ground transition-colors hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';
const INPUT =
  'mt-1 block w-full max-w-[60ch] rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink focus:border-accent focus:outline-none';

/** "Open an account review" (docs/09 §1, last row; #518): the account, and why. */
export function OpenReviewForm() {
  const open = useOpenReview();
  const navigate = useNavigate();
  const [shown, setShown] = useState(false);
  const [accountId, setAccountId] = useState('');
  const [reason, setReason] = useState('');
  // The last request sent: the same one again reuses its key, whatever spaces were typed since.
  const [last, setLast] = useState<NewReview | null>(null);
  const account = accountId.trim();
  const malformed = account !== '' && !UUID.test(account);
  const ready = UUID.test(account) && reason.trim() !== '';

  if (!shown) {
    return (
      <button
        type="button"
        className={`mt-4 ${SECONDARY}`}
        onClick={() => {
          setShown(true);
        }}
      >
        Open an account review
      </button>
    );
  }
  return (
    <form
      aria-labelledby="open-review-title"
      className="mt-4 space-y-3 rounded-md bg-surface px-8 py-5"
      onSubmit={(event) => {
        event.preventDefault();
        if (!ready) return;
        const body = { accountId: account, reason: reason.trim() };
        const same = last?.accountId === body.accountId && last.reason === body.reason;
        const request = same ? last : { ...body, key: crypto.randomUUID() };
        setLast(request);
        open.mutate(request, {
          onSuccess: ({ detail }) => {
            void navigate(`/cases/${detail.id}`);
          },
        });
      }}
    >
      <h2 id="open-review-title" className="text-[16px] font-semibold">
        Open an account review
      </h2>
      <label className="block text-[12px] text-muted">
        Account id (an account of this bank)
        <input
          value={accountId}
          disabled={open.isPending}
          aria-invalid={malformed}
          aria-describedby={malformed ? 'open-review-account-error' : undefined}
          spellCheck={false}
          autoComplete="off"
          onChange={(event) => {
            setAccountId(event.target.value);
            open.reset(); // a refusal was about what it said before
          }}
          className={`${INPUT} font-mono`}
        />
      </label>
      {malformed && (
        <p id="open-review-account-error" className="text-[12px] text-negative">
          This is not a whole account id, such as 01930000-0000-7000-8000-000000000001.
        </p>
      )}
      <label className="block text-[12px] text-muted">
        Why does it need a review?
        <textarea
          value={reason}
          rows={2}
          maxLength={MAX_REASON_CHARS}
          disabled={open.isPending}
          onChange={(event) => {
            setReason(event.target.value);
            open.reset();
          }}
          className={INPUT}
        />
      </label>
      <div className="flex gap-2">
        <button type="submit" className={PRIMARY} disabled={!ready || open.isPending}>
          {open.isPending ? 'Opening…' : 'Open the review'}
        </button>
        <button
          type="button"
          className={SECONDARY}
          disabled={open.isPending}
          onClick={() => {
            open.reset();
            setShown(false);
          }}
        >
          Cancel
        </button>
      </div>
      {open.isError && <ProblemAlert error={open.error} title="Could not open the review" />}
    </form>
  );
}
