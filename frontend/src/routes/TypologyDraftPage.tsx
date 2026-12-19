import { useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router';

import { useMe } from '../api/auth';
import { ApiError } from '../api/client';
import { useKbContent, useKbVersions } from '../api/kb';
import {
  type DraftAction,
  useBacktest,
  useDraft,
  useDraftAction,
  useFollowJob,
  useSaveDraft,
  useShadowReport,
} from '../api/scout';
import type { DraftIssue, DraftPatch, DraftView, LikelihoodRow, LossCell } from '../api/types';
import { JobFollowAlert } from '../components/JobFollowAlert';
import { ProblemAlert } from '../components/ProblemAlert';
import { RoleGate } from '../components/RoleGate';
import { humanise, keyText } from '../lib/format';
import { useHasPermission } from '../lib/session';

/**
 * The typology draft editor (docs/18 §2 `/scout/drafts/:id`, docs/11 §3–4, #118): the draft's
 * name, key, description, colour and open mass share, its likelihood rows (weights per outcome,
 * normalised live, with the elicitation helper's confidence → ESS), the KB issues it has, and
 * its backtest. Saving sends the ETag; the server validates ACTIVE + the draft and refuses a
 * draft that breaks a KB rule. Shadow evaluation and promotion are #119's.
 */

const INPUT =
  'w-full rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink focus:border-accent focus:outline-none';
const PRIMARY =
  'rounded-full bg-ink px-4 py-1.5 text-[13px] font-semibold text-ground transition-colors hover:bg-soft disabled:opacity-50';
const SECONDARY =
  'rounded-full border border-control px-4 py-1.5 text-[13px] text-soft transition-colors hover:border-soft hover:text-ink disabled:opacity-50';
const PERCENT = 100;

/** docs/11 §3: the elicitation helper's confidence levels; their ESS comes from the ACTIVE KB. */
const CONFIDENCE_LEVELS = [
  { level: 'LOW', label: 'Low' },
  { level: 'MEDIUM', label: 'Medium' },
  { level: 'HIGH', label: 'High' },
] as const;

export interface Confidence {
  label: string;
  ess: number;
}

/** `config.elicitation.confidence_ess` of a stored KB version, in Low → High order. */
export function confidencePresets(content: unknown): Confidence[] {
  if (typeof content !== 'object' || content === null) return [];
  const config = (content as { config?: { elicitation?: { confidence_ess?: unknown } } }).config;
  const map = config?.elicitation?.confidence_ess;
  if (typeof map !== 'object' || map === null) return [];
  const values = map as Record<string, unknown>;
  return CONFIDENCE_LEVELS.flatMap(({ level, label }) => {
    const ess = values[level];
    return typeof ess === 'number' ? [{ label, ess }] : [];
  });
}

/** `config.scout.lookback_days` of a stored KB version: how far back a backtest replays. */
export function lookbackDays(content: unknown): number | null {
  if (typeof content !== 'object' || content === null) return null;
  const config = (content as { config?: { scout?: { lookback_days?: unknown } } }).config;
  const days = config?.scout?.lookback_days;
  return typeof days === 'number' ? days : null;
}

/** A source the KB in use has switched off, with its row for each of its hypotheses. */
export interface DisabledSource {
  key: string;
  rows: Record<string, LikelihoodRow>;
}

/**
 * The sources a stored KB version has disabled (`enabled: false`), each with every hypothesis's
 * row for it, which a draft that enables the source keeps (docs/11 §3, #525).
 */
export function disabledSources(content: unknown): DisabledSource[] {
  if (typeof content !== 'object' || content === null) return [];
  const kb = content as { sources?: unknown; hypotheses?: unknown };
  const sources = typeof kb.sources === 'object' && kb.sources !== null ? kb.sources : {};
  const hyps = typeof kb.hypotheses === 'object' && kb.hypotheses !== null ? kb.hypotheses : {};
  return Object.entries(sources as Record<string, unknown>)
    .filter(
      ([, s]) =>
        typeof s === 'object' && s !== null && (s as { enabled?: unknown }).enabled === false,
    )
    .map(([key]) => {
      const rows: Record<string, LikelihoodRow> = {};
      for (const [h, hyp] of Object.entries(hyps as Record<string, unknown>)) {
        const row = (hyp as { likelihoods?: Record<string, unknown> } | null)?.likelihoods?.[key];
        if (isRow(row)) rows[h] = row;
      }
      return { key, rows };
    });
}

/** The hypothesis a draft's loss block is copied from until edited (docs/11 §3). */
const DEFAULT_LOSS_FROM = 'APP_INVESTMENT';

/** `hypotheses.APP_INVESTMENT.loss` of a stored KB version. */
export function defaultLoss(content: unknown): LossBlock | null {
  if (typeof content !== 'object' || content === null) return null;
  const hyps = (content as { hypotheses?: Record<string, { loss?: unknown } | null> }).hypotheses;
  return readLoss(hyps?.[DEFAULT_LOSS_FROM]?.loss);
}

const EDITABLE = new Set(['CANDIDATE', 'DRAFT', 'BACKTESTED']);
/** What the colour picker shows before anyone picks one; never sent unless picked. */
const PICKER_PLACEHOLDER = '#808080';

interface Spec {
  name: string;
  key: string;
  description: string;
  /** null: no colour stored, and none picked here. */
  color: string | null;
  /** null: none stored, so the server's default applies (docs/11 §3). */
  open_mass_share: number | null;
  likelihoods: Record<string, LikelihoodRow>;
  /**
   * The sources the KB in use has disabled that this draft enables (docs/11 §3). The new
   * typology's row for each is its row in `likelihoods`.
   */
  enabled: string[];
  f3_stages: F3Stage[];
  contexts: Context[];
  /** null: none stored, so the server copies APP_INVESTMENT's block (docs/11 §3). */
  loss: LossBlock | null;
}

type F3Stage = NonNullable<DraftPatch['f3_stages']>[number];
type Context = NonNullable<DraftPatch['contexts']>[number];
/** decision profile → decision → cell (docs/07 §8). */
export type LossBlock = Record<string, Record<string, LossCell>>;

/** The F3 stages and contexts a typology can name, in the KB model's order (docs/07). */
const F3_STAGES: readonly F3Stage[] = [
  'INITIAL_ACCESS',
  'POSITIONING',
  'EXECUTION',
  'MONETIZATION',
];
const CONTEXTS: readonly Context[] = ['OUTBOUND_PAYMENT', 'ACCOUNT_REVIEW'];
/** A draft that names no contexts takes this one (the server's default, docs/11 §3). */
const DEFAULT_CONTEXTS: readonly Context[] = ['OUTBOUND_PAYMENT'];

function isCell(value: unknown): LossCell | null {
  // The KB serves a cell as an object; its YAML form is [base_inr, rate, vulnerability_scaled].
  const [base, rate, scaled] = Array.isArray(value)
    ? (value as unknown[])
    : typeof value === 'object' && value !== null
      ? [
          (value as LossCell).base_inr,
          (value as LossCell).rate,
          (value as LossCell).vulnerability_scaled,
        ]
      : [];
  return typeof base === 'number' && typeof rate === 'number' && typeof scaled === 'boolean'
    ? { base_inr: base, rate, vulnerability_scaled: scaled }
    : null;
}

/** A stored loss block, read leniently: a profile or cell that isn't one is left out. */
export function readLoss(value: unknown): LossBlock | null {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return null;
  const block: LossBlock = {};
  for (const [profile, decisions] of Object.entries(value as Record<string, unknown>)) {
    if (typeof decisions !== 'object' || decisions === null) continue;
    const cells: Record<string, LossCell> = {};
    for (const [decision, cell] of Object.entries(decisions as Record<string, unknown>)) {
      const read = isCell(cell);
      if (read) cells[decision] = read;
    }
    if (Object.keys(cells).length > 0) block[profile] = cells;
  }
  return block;
}

function members<T extends string>(value: unknown, allowed: readonly T[]): T[] | null {
  if (!Array.isArray(value)) return null;
  return allowed.filter((a) => value.includes(a));
}

function str(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function isRow(value: unknown): value is LikelihoodRow {
  if (typeof value !== 'object' || value === null) return false;
  const r = value as Record<string, unknown>;
  return (
    Array.isArray(r.probs) &&
    r.probs.every((p) => typeof p === 'number') &&
    typeof r.ess === 'number'
  );
}

/** The editable part of a stored spec, read leniently (docs/11 §3: stored specs may grow). */
export function readSpec(spec: Record<string, unknown>): Spec {
  const rows =
    typeof spec.likelihoods === 'object' && spec.likelihoods !== null ? spec.likelihoods : {};
  const likelihoods: Record<string, LikelihoodRow> = {};
  for (const [source, row] of Object.entries(rows)) if (isRow(row)) likelihoods[source] = row;
  const key = str(spec.key);
  const enabling =
    typeof spec.enabled_sources === 'object' && spec.enabled_sources !== null
      ? (spec.enabled_sources as Record<string, unknown>)
      : {};
  for (const [source, byHypothesis] of Object.entries(enabling)) {
    // The server takes this row over `likelihoods` for the new typology: show that one.
    const own = (byHypothesis as Record<string, unknown> | null)?.[key];
    if (isRow(own)) likelihoods[source] = own;
  }
  return {
    name: str(spec.name),
    key: str(spec.key),
    description: str(spec.description),
    color: str(spec.color) || null,
    open_mass_share: typeof spec.open_mass_share === 'number' ? spec.open_mass_share : null,
    likelihoods,
    enabled: Object.keys(enabling),
    f3_stages: members(spec.f3_stages, F3_STAGES) ?? [],
    contexts: members(spec.contexts, CONTEXTS) ?? [...DEFAULT_CONTEXTS],
    loss: spec.loss == null ? null : readLoss(spec.loss),
  };
}

/** Weights → probabilities; all-zero weights give a uniform row. */
export function normalise(weights: readonly number[]): number[] {
  const clean = weights.map((w) => (Number.isFinite(w) && w > 0 ? w : 0));
  const total = clean.reduce((a, b) => a + b, 0);
  return total > 0 ? clean.map((w) => w / total) : clean.map(() => 1 / clean.length);
}

function pct(p: number): string {
  return `${(p * PERCENT).toFixed(p > 0 && p < 0.01 ? 1 : 0)}%`;
}

interface ActiveKb {
  outcomes: Record<string, string[]>;
  confidence: Confidence[];
  lookbackDays: number | null;
  disabled: DisabledSource[];
  /** The KB in use has been read, so `disabled` is what it has switched off. */
  loaded: boolean;
  /** APP_INVESTMENT's loss block, which a draft with none takes (docs/11 §3). */
  defaultLoss: LossBlock | null;
}

/** What the editor reads from the ACTIVE KB: each source's outcomes and the config it shows. */
function useActiveKb(): ActiveKb {
  const versions = useKbVersions();
  const activeId = versions.data?.items.find((v) => v.status === 'ACTIVE')?.id;
  const kb = useKbContent(activeId);
  return useMemo(
    () => ({
      outcomes: Object.fromEntries(
        (kb.data?.content.sources ?? []).map((s) => [s.key, s.outcomes]),
      ),
      confidence: confidencePresets(kb.data?.version.content),
      lookbackDays: lookbackDays(kb.data?.version.content),
      disabled: disabledSources(kb.data?.version.content),
      loaded: kb.data !== undefined,
      defaultLoss: defaultLoss(kb.data?.version.content),
    }),
    [kb.data],
  );
}

export function TypologyDraftPage() {
  const { id = '' } = useParams();
  const draft = useDraft(id);
  return (
    <section aria-labelledby="draft-title" className="max-w-[1320px]">
      <p className="text-[13px]">
        <Link to="/scout" className="text-accent underline-offset-2 hover:underline">
          Typology Scout
        </Link>
      </p>
      {draft.isPending && <p className="mt-3 text-[13px] text-muted">Loading the draft…</p>}
      {draft.isError && draft.data === undefined && (
        <>
          <h1 id="draft-title" className="mt-2 text-[26px] font-semibold tracking-tight">
            Typology draft
          </h1>
          <div className="mt-3">
            <ProblemAlert error={draft.error} title="Could not load the draft" />
          </div>
        </>
      )}
      {/* Keyed on the draft alone: a server-side version bump (a backtest, someone's save)
          must not remount the editor and wipe unsaved edits. Nor may a failed re-read: the
          query keeps its data in error, and the editor stays with it (#309 review). */}
      {draft.data !== undefined && (
        <>
          {draft.isError && (
            <div className="mt-3">
              <ProblemAlert
                error={draft.error}
                title="Could not refresh the draft; this is the last version read"
              />
            </div>
          )}
          <Editor key={draft.data.id} draft={draft.data} />
        </>
      )}
    </section>
  );
}

function Editor({ draft }: { draft: DraftView }) {
  // Unsaved edits, with the revision they started from. None: the form shows the draft as the
  // server has it now. Every save bumps the revision; a backtest bumps only the version, so
  // edits over a revision that hasn't moved still save, with the server's current version.
  const [local, setLocal] = useState<{ revision: number; spec: Spec } | null>(null);
  const stored = useMemo(() => readSpec(draft.spec), [draft.spec]);
  const spec = local?.spec ?? stored;
  const kb = useActiveKb();
  const save = useSaveDraft(draft.id);
  const canWrite = useHasPermission('fde');
  const conflict = save.error instanceof ApiError ? save.error.status : null;
  const editable = EDITABLE.has(draft.status) && conflict !== 409;
  const changedOnServer = local !== null && local.revision !== draft.revision;
  // A Scout run can supersede an open candidate without a new revision: the form turns
  // read-only, and edits still on it are named as unsaved, with a way back to the record.
  const lockedWithEdits = local !== null && !EDITABLE.has(draft.status);
  const reload = () => {
    setLocal(null);
    save.reset();
  };
  const edit = (next: (s: Spec) => Spec) => {
    setLocal((l) => ({ revision: l?.revision ?? draft.revision, spec: next(l?.spec ?? stored) }));
  };
  const set = (patch: Partial<Spec>) => {
    edit((s) => ({ ...s, ...patch }));
  };
  const setRow = (source: string, row: LikelihoodRow) => {
    edit((s) => ({ ...s, likelihoods: { ...s.likelihoods, [source]: row } }));
  };
  const patch = (): DraftPatch => ({
    name: spec.name,
    key: spec.key,
    description: spec.description,
    // No colour nobody chose. A cleared open mass share is sent as null: the server's default.
    ...(spec.color !== null && { color: spec.color }),
    open_mass_share: spec.open_mass_share,
    f3_stages: spec.f3_stages,
    contexts: spec.contexts,
    // null keeps (or puts back) APP_INVESTMENT's block, as the server copies it.
    loss: spec.loss,
    likelihoods: Object.fromEntries(
      Object.entries(spec.likelihoods).map(([source, row]) => [
        source,
        { probs: normalise(row.probs), ess: row.ess },
      ]),
    ),
    // Sent once the KB in use is read (before, a save keeps what is stored), so a source
    // switched off again is no longer enabled. Each enabled source keeps the KB's rows for the
    // other hypotheses; the new typology's is its likelihood row.
    ...(kb.loaded && {
      enabled_sources: Object.fromEntries(
        kb.disabled
          .filter((s) => spec.enabled.includes(s.key) && s.key in spec.likelihoods)
          .map((s) => {
            const own = spec.likelihoods[s.key] as LikelihoodRow;
            const row = { probs: normalise(own.probs), ess: own.ess };
            return [s.key, { ...s.rows, [spec.key]: row }];
          }),
      ),
    }),
  });
  const enable = (source: DisabledSource, on: boolean) => {
    edit((s) => {
      const enabled = on ? [...s.enabled, source.key] : s.enabled.filter((k) => k !== source.key);
      if (!on || source.key in s.likelihoods) return { ...s, enabled };
      // No row yet: start the new typology's from even odds, worth what the KB's rows are.
      const outcomes = kb.outcomes[source.key]?.length ?? 2;
      const ess = Object.values(source.rows)[0]?.ess ?? kb.confidence[0]?.ess ?? 1;
      const start = { probs: Array.from({ length: outcomes }, () => 1), ess };
      return { ...s, enabled, likelihoods: { ...s.likelihoods, [source.key]: start } };
    });
  };
  const saveErrors =
    save.error instanceof ApiError ? (save.error.problem?.errors ?? []) : ([] as DraftIssue[]);
  return (
    <>
      <h1 id="draft-title" className="mt-2 text-[26px] font-semibold tracking-tight">
        {stored.name || 'Unnamed typology draft'}
      </h1>
      <p className="mt-1 text-[13px] text-muted">
        {humanise(draft.status)}
        {draft.rolled_back && ' · rolled back'} · revision{' '}
        <span className="figure">{draft.revision}</span>
        {draft.editors.length > 0 && ` · edited by ${String(draft.editors.length)}`}
      </p>

      {draft.status === 'SUPERSEDED' && (
        <p className="mt-3 rounded-md border border-control px-4 py-3 text-[13px] text-soft">
          A newer Scout run superseded this candidate. It is kept for the audit trail and can't be
          edited.
        </p>
      )}
      {draft.rolled_back && (
        <p className="mt-3 rounded-md border border-warning/40 px-4 py-3 text-[13px] text-soft">
          The KB version this draft became was rolled back, so ACTIVE no longer has this typology
          and this draft&apos;s assignment of its cluster was removed.
        </p>
      )}
      {lockedWithEdits && (
        <div className="mt-3 rounded-md border border-warning/40 px-4 py-3 text-[13px]">
          <p className="text-ink">
            This draft is {humanise(draft.status).toLowerCase()} now and can't be edited. The form
            still shows your unsaved edits, which were not saved.
          </p>
          <button type="button" className={`mt-2 ${SECONDARY}`} onClick={reload}>
            Discard your edits and show the draft as stored
          </button>
        </div>
      )}
      {changedOnServer && conflict === null && !lockedWithEdits && (
        <div className="mt-3 rounded-md border border-warning/40 px-4 py-3 text-[13px]">
          <p className="text-ink">
            This draft changed on the server (now revision {draft.revision}) while you were editing.
            Your edits are kept until you reload; saving them now would be refused.
          </p>
          <button type="button" className={`mt-2 ${SECONDARY}`} onClick={reload}>
            Reload the draft (discards your edits)
          </button>
        </div>
      )}

      <Issues issues={draft.issues} />

      <form
        aria-label="Draft"
        className="mt-6 grid gap-6 lg:grid-cols-[minmax(0,360px)_minmax(0,1fr)]"
        onSubmit={(e) => {
          e.preventDefault();
          save.mutate(
            { version: draft.version, patch: patch() },
            {
              onSuccess: () => {
                setLocal(null); // the saved draft is the server's now (useSaveDraft caches it)
              },
            },
          );
        }}
      >
        <fieldset
          disabled={!editable || !canWrite || save.isPending}
          className="space-y-4 rounded-md bg-surface p-6"
        >
          <legend className="sr-only">Typology</legend>
          <Field label="Display name" id="draft-name">
            <input
              id="draft-name"
              className={INPUT}
              value={spec.name}
              onChange={(e) => {
                set({ name: e.target.value });
              }}
            />
          </Field>
          <Field label="Key (UPPER_SNAKE_CASE)" id="draft-key">
            <input
              id="draft-key"
              className={`${INPUT} font-mono`}
              value={spec.key}
              onChange={(e) => {
                set({ key: e.target.value.toUpperCase() });
              }}
            />
          </Field>
          <Field label="Description" id="draft-description">
            <textarea
              id="draft-description"
              className={INPUT}
              rows={3}
              value={spec.description}
              onChange={(e) => {
                set({ description: e.target.value });
              }}
            />
          </Field>
          <Field label="Colour" id="draft-color">
            <div className="flex items-center gap-3">
              <input
                id="draft-color"
                type="color"
                className="h-8 w-16 rounded border border-control bg-raised"
                value={
                  spec.color !== null && /^#[0-9a-fA-F]{6}$/.test(spec.color)
                    ? spec.color
                    : PICKER_PLACEHOLDER
                }
                onChange={(e) => {
                  set({ color: e.target.value.toUpperCase() });
                }}
              />
              {spec.color === null && (
                <span className="text-[12px] text-muted">None chosen yet</span>
              )}
            </div>
          </Field>
          <Field label="Open mass share" id="draft-open-mass">
            <input
              id="draft-open-mass"
              type="number"
              min={0}
              max={1}
              // Any share from 0 to 1, as the API takes (a 0.05 step made 0.33 invalid and
              // blocked Save); the spin buttons then step by 1, so it is typed in.
              step="any"
              placeholder="Server default"
              className={`${INPUT} figure`}
              value={spec.open_mass_share ?? ''}
              onChange={(e) => {
                set({
                  open_mass_share: e.target.value === '' ? null : Number(e.target.value),
                });
              }}
            />
          </Field>
          <Choices
            legend="F3 stages"
            options={F3_STAGES}
            chosen={spec.f3_stages}
            onChange={(f3_stages) => {
              set({ f3_stages });
            }}
          />
          <Choices
            legend="Contexts"
            options={CONTEXTS}
            chosen={spec.contexts}
            onChange={(contexts) => {
              set({ contexts });
            }}
          />
        </fieldset>

        <fieldset
          disabled={!editable || !canWrite || save.isPending}
          className="min-w-0 rounded-md bg-surface p-6"
        >
          <legend className="text-[16px] text-ink">Likelihood rows</legend>
          <p className="mt-1 text-[12px] text-muted">
            Weights per outcome, shown normalised. Confidence sets how much evidence the row is
            worth (ESS).
          </p>
          {Object.keys(spec.likelihoods).length === 0 && (
            <p className="mt-3 text-[13px] text-muted">The cluster observed no source.</p>
          )}
          <div className="mt-3 space-y-5">
            {Object.entries(spec.likelihoods).map(([source, row]) => (
              <RowEditor
                key={source}
                source={source}
                row={row}
                outcomes={kb.outcomes[source]}
                confidence={kb.confidence}
                onChange={(next) => {
                  setRow(source, next);
                }}
              />
            ))}
          </div>
        </fieldset>

        <LossEditor
          disabled={!editable || !canWrite || save.isPending}
          loss={spec.loss}
          fallback={kb.defaultLoss}
          loaded={kb.loaded}
          onChange={(loss) => {
            set({ loss });
          }}
        />

        <fieldset
          disabled={!editable || !canWrite || save.isPending}
          className="min-w-0 rounded-md bg-surface p-6 lg:col-start-2"
        >
          <legend className="text-[16px] text-ink">Sources to enable</legend>
          <p className="mt-1 max-w-[70ch] text-[12px] text-muted">
            Sources the KB in use has switched off. Enabling one switches it on for every
            hypothesis: the others keep the KB&apos;s rows for it, and this typology&apos;s row is
            set under Likelihood rows.
          </p>
          {kb.disabled.length === 0 ? (
            <p className="mt-3 text-[13px] text-muted">The KB in use has no source switched off.</p>
          ) : (
            <ul className="mt-3 space-y-2">
              {kb.disabled.map((source) => (
                <li key={source.key}>
                  <label className="flex items-center gap-2 text-[13px] text-ink">
                    <input
                      type="checkbox"
                      checked={spec.enabled.includes(source.key)}
                      disabled={spec.key === ''}
                      onChange={(e) => {
                        enable(source, e.target.checked);
                      }}
                    />
                    Enable {keyText(source.key)} in this draft
                  </label>
                </li>
              ))}
            </ul>
          )}
          {spec.key === '' && kb.disabled.length > 0 && (
            <p className="mt-2 text-[12px] text-muted">Give the typology a key first.</p>
          )}
        </fieldset>

        <RoleGate permission="fde">
          <div className="flex flex-wrap items-center gap-3 lg:col-span-2">
            <button
              type="submit"
              className={PRIMARY}
              disabled={!editable || save.isPending || changedOnServer}
            >
              Save as revision {draft.revision + 1}
            </button>
            {!editable && draft.status !== 'SUPERSEDED' && (
              <p className="text-[12px] text-muted">
                A {humanise(draft.status).toLowerCase()} draft can't be edited.
              </p>
            )}
            {save.isSuccess && (
              <p role="status" className="text-[13px] text-soft">
                Saved as revision {save.data.revision}.
              </p>
            )}
          </div>
        </RoleGate>
      </form>
      {save.isError && (
        <div className="mt-3 space-y-2">
          {conflict === 412 ? (
            <div className="rounded-md border border-warning/40 px-4 py-3 text-[13px]">
              <p className="text-ink">
                Someone saved this draft after you started editing, so yours wasn't saved. Reload to
                see their version, then make your change again.
              </p>
              <button type="button" className={`mt-2 ${SECONDARY}`} onClick={reload}>
                Reload the draft (discards your edits)
              </button>
            </div>
          ) : conflict === 409 ? (
            <p className="rounded-md border border-warning/40 px-4 py-3 text-[13px] text-ink">
              This draft can no longer be edited (it is {humanise(draft.status).toLowerCase()} now),
              so nothing was saved. The form is read-only.
            </p>
          ) : (
            <ProblemAlert error={save.error} title="Could not save the draft" />
          )}
          {saveErrors.length > 0 && <Issues issues={saveErrors} title="What the KB rules refuse" />}
        </div>
      )}

      {/* Keyed on the revision: a save starts the section afresh, so an earlier revision's
          backtest status never shows beside this revision's button (#309 review). */}
      <Backtest key={draft.revision} draft={draft} lookbackDays={kb.lookbackDays} />
      <Lifecycle draft={draft} />
    </>
  );
}

function Field({ label, id, children }: { label: string; id: string; children: React.ReactNode }) {
  return (
    <div>
      <label htmlFor={id} className="block text-[12px] text-muted">
        {label}
      </label>
      <div className="mt-1">{children}</div>
    </div>
  );
}

function Issues({
  issues,
  title = 'KB issues to fix before a backtest',
}: {
  issues: DraftIssue[];
  title?: string;
}) {
  if (issues.length === 0) return null;
  return (
    <div className="mt-4 rounded-md border border-warning/40 p-4 text-[13px]">
      <p className="text-ink">{title}</p>
      <ul className="mt-2 space-y-1 text-soft">
        {issues.map((i) => (
          <li key={`${i.path}-${i.code}`}>
            <span className="font-mono text-[12px] text-muted">{i.path}</span> {i.message}
          </li>
        ))}
      </ul>
    </div>
  );
}

function RowEditor({
  source,
  row,
  outcomes,
  confidence,
  onChange,
}: {
  source: string;
  row: LikelihoodRow;
  outcomes: string[] | undefined;
  confidence: readonly Confidence[];
  onChange: (row: LikelihoodRow) => void;
}) {
  const probs = normalise(row.probs);
  const known = confidence.some((c) => c.ess === row.ess);
  const titleId = `row-${source}`;
  return (
    <div role="group" aria-labelledby={titleId}>
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h3 id={titleId} className="text-[14px] text-ink">
          {keyText(source)}
        </h3>
        <label className="flex items-center gap-2 text-[12px] text-muted">
          Confidence
          <select
            className="rounded-md border border-control bg-raised px-2 py-1 text-[12px] text-ink"
            value={String(row.ess)}
            onChange={(e) => {
              onChange({ ...row, ess: Number(e.target.value) });
            }}
          >
            {!known && (
              <option value={String(row.ess)}>Empirical (ESS {figureEss(row.ess)})</option>
            )}
            {confidence.map((c) => (
              <option key={c.ess} value={String(c.ess)}>
                {c.label} (ESS {c.ess})
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="mt-2 grid grid-cols-[repeat(auto-fill,minmax(140px,1fr))] gap-3">
        {row.probs.map((w, i) => {
          const outcome = outcomes?.[i] ?? `Outcome ${String(i + 1)}`;
          const inputId = `${source}-${String(i)}`;
          return (
            <div key={inputId}>
              <label htmlFor={inputId} className="block text-[12px] text-muted">
                {keyText(outcome)}
              </label>
              <div className="mt-1 flex items-center gap-2">
                <input
                  id={inputId}
                  type="number"
                  min={0}
                  step="any"
                  className={`${INPUT} figure`}
                  value={w}
                  onChange={(e) => {
                    const next = [...row.probs];
                    next[i] = Number(e.target.value);
                    onChange({ ...row, probs: next });
                  }}
                />
                <output htmlFor={inputId} className="figure w-12 text-right text-[12px] text-soft">
                  {pct(probs[i] ?? 0)}
                </output>
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function figureEss(ess: number): string {
  return Number.isInteger(ess) ? String(ess) : ess.toFixed(1);
}

interface Report {
  attributed: number;
  attributed_labelled: number;
  attributed_labelled_precision: number | null;
  genuine_disturbed: number;
  decision_changes: Record<string, number>;
  unexplained_rate: { before: number | null; after: number | null };
  sessions: number;
  cases: number;
  skipped: number;
  limitations: string[];
}

function rate(p: number | null): string {
  return p === null ? '—' : pct(p);
}

function Backtest({ draft, lookbackDays }: { draft: DraftView; lookbackDays: number | null }) {
  const backtest = useBacktest(draft.id);
  const followed = useFollowJob(backtest.data?.job_id);
  const status = followed.data?.status ?? backtest.data?.status;
  // A job that ended without replaying (the draft moved on, or no ACTIVE KB) says why.
  // Why a finished job left no new report: it skipped (the draft moved on, or no ACTIVE KB), or
  // it replayed but its guarded write found the draft changed meanwhile (`written: false`).
  const noReport = noReportReason(followed.data?.result ?? null);
  // A reused job's SUCCEEDED (from the POST) proves no report until its result has been read,
  // unless the draft already holds this revision's report (#309 review).
  const confirmed = followed.data !== undefined || draft.backtested_revision === draft.revision;
  const report = draft.backtest_report as Report | null;
  const stale = report !== null && draft.backtested_revision !== draft.revision;
  const canRun =
    (draft.status === 'DRAFT' || draft.status === 'BACKTESTED') && draft.issues.length === 0;
  return (
    <section aria-labelledby="backtest-title" className="mt-8 rounded-md bg-surface p-6">
      <div className="flex flex-wrap items-baseline justify-between gap-4">
        <h2 id="backtest-title" className="text-[18px] font-semibold text-ink">
          Backtest
        </h2>
        <RoleGate permission="fde">
          <button
            type="button"
            className={SECONDARY}
            disabled={!canRun || backtest.isPending}
            onClick={() => {
              backtest.mutate(undefined);
            }}
          >
            Backtest revision {draft.revision}
          </button>
        </RoleGate>
      </div>
      <p className="mt-1 max-w-[80ch] text-[12px] text-muted">
        Replays the last {lookbackDays === null ? 'few' : String(lookbackDays)} days' sessions and
        cases under the ACTIVE knowledge base and under it plus this draft. There is no pass mark:
        you judge the result.
        {!canRun && ' A draft must be saved, and have no KB issues, before a backtest.'}
      </p>
      {backtest.isSuccess && (
        <p role="status" className="mt-3 text-[13px] text-soft">
          {backtestMessage(backtest.data.created, status, noReport, confirmed)}
        </p>
      )}
      {backtest.isError && (
        <div className="mt-3">
          <ProblemAlert error={backtest.error} title="Could not start the backtest" />
        </div>
      )}
      <JobFollowAlert job={followed} />
      {report === null ? (
        <p className="mt-4 text-[13px] text-muted">Not backtested yet.</p>
      ) : (
        <div className="mt-4">
          {stale && (
            <p className="mb-3 text-[13px] text-warning">
              This report is for revision {draft.backtested_revision}; the draft has changed since.
            </p>
          )}
          <dl className="grid grid-cols-2 gap-4 text-[13px] md:grid-cols-4">
            <Stat label="Queue items it now explains" value={String(report.attributed)} />
            <Stat
              label="Of those labelled, fraud"
              value={`${rate(report.attributed_labelled_precision)} of ${String(report.attributed_labelled)}`}
            />
            <Stat label="Genuine payments disturbed" value={String(report.genuine_disturbed)} />
            <Stat
              label="Unexplained rate"
              value={`${rate(report.unexplained_rate.before)} → ${rate(report.unexplained_rate.after)}`}
            />
          </dl>
          <table className="mt-5 text-left text-[13px]">
            <caption className="text-left text-[12px] text-muted">
              Decisions, ACTIVE → with the draft ({report.sessions} sessions, {report.cases} cases
              {report.skipped > 0 && `, ${String(report.skipped)} skipped`})
            </caption>
            <thead className="text-[12px] text-muted">
              <tr>
                <th scope="col" className="py-1 pr-6 font-normal">
                  Change
                </th>
                <th scope="col" className="py-1 font-normal">
                  Items
                </th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(report.decision_changes).map(([change, n]) => (
                <tr key={change} className="border-t border-line">
                  <td className="py-1 pr-6">{change.split('→').map(humanise).join(' → ')}</td>
                  <td className="figure py-1">{n}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {report.limitations.map((l) => (
            <p key={l} className="mt-3 text-[12px] text-muted">
              {l}
            </p>
          ))}
        </div>
      )}
    </section>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-[12px] text-muted">{label}</dt>
      <dd className="figure mt-1 text-[17px]">{value}</dd>
    </div>
  );
}

/**
 * What the backtest button's answer means: a new run, or one of this revision already; and a
 * job that ended without replaying (`skipped`), which wrote no report.
 */
/**
 * Why a RUN_BACKTEST job that ended SUCCEEDED wrote no report, or null when it wrote one (or
 * found one this revision already had, `already_backtested`).
 */
export function noReportReason(result: Record<string, unknown> | null): string | null {
  if (result === null) return null;
  if (typeof result.skipped === 'string') return `it did not run (${result.skipped})`;
  if (result.written === false && result.already_backtested !== true)
    return 'the draft changed while it replayed, so its report was not kept';
  return null;
}

export function backtestMessage(
  created: boolean,
  status: string | undefined,
  noReport: string | null = null,
  confirmed = true,
): string {
  if (status === 'SUCCEEDED' && noReport !== null)
    return `The backtest ended without a new report: ${noReport}.`;
  if (status === 'SUCCEEDED' && !confirmed)
    return 'The backtest has ended. Checking whether it left a new report…';
  if (status === 'SUCCEEDED') return 'The backtest ended. Its report is below.';
  if (status === 'FAILED' || status === 'CANCELLED')
    return 'The backtest did not finish. Asking again starts a new one.';
  if (created) return 'Backtest started. The report appears here when it ends.';
  return status === 'RUNNING'
    ? 'This revision is being backtested already. The report appears here when it ends.'
    : 'A backtest of this revision is queued already. The report appears here when it ends.';
}

/** Where the draft stands on the way to ACTIVE (docs/11 §5–6), in words. */
export function lifecycleNote(draft: DraftView): string {
  const version = draft.shadow_kb_version_id;
  switch (draft.status) {
    case 'IN_SHADOW':
      return `In shadow as KB version ${String(version)}: every new session is also evaluated under it, without changing any decision. Promotion needs enough shadow evaluations and an approver who has never edited this draft.`;
    case 'PROMOTED':
      // A later rollback retires the version without changing the draft: the KB page says
      // which version is in use now.
      return `Promoted as KB version ${String(version)}.`;
    case 'REJECTED': {
      const reason = draft.rejected_reason ?? 'no reason recorded';
      return `Rejected: ${reason}${/[.!?]$/.test(reason) ? '' : '.'}`;
    }
    case 'SUPERSEDED':
      return 'A later Scout run replaced this candidate.';
    default:
      return draft.status === 'BACKTESTED' && draft.backtested_revision === draft.revision
        ? 'Backtested. In shadow, it is evaluated beside the knowledge base in use on live sessions, without changing any decision.'
        : 'A draft enters shadow once its current revision is backtested.';
  }
}

const REJECTABLE = new Set(['CANDIDATE', 'DRAFT', 'BACKTESTED', 'IN_SHADOW']);
const ACTION_FAILED: Record<DraftAction, string> = {
  shadow: 'Could not put the draft in shadow',
  rebase: 'Could not recreate the shadow on the current ACTIVE',
  promote: 'Could not promote the draft',
  reject: 'Could not reject the draft',
};

/**
 * The parent the draft's shadow version was built on, when that is no longer the version in use
 * (a promotion or a rollback since): promotion refuses it, and it is recreated on the current
 * ACTIVE instead (docs/07 §1, #352). `undefined` while the versions load or when it is current.
 */
export function staleShadowParent(
  draft: DraftView,
  versions: readonly { id: number; status: string; parent_id: number | null }[] | undefined,
): number | undefined {
  if (draft.status !== 'IN_SHADOW' || versions === undefined) return undefined;
  const active = versions.find((v) => v.status === 'ACTIVE');
  const shadow = versions.find((v) => v.id === draft.shadow_kb_version_id);
  if (active === undefined || shadow?.parent_id == null) return undefined;
  return shadow.parent_id === active.id ? undefined : shadow.parent_id;
}

/** What a promotion or a rejection will do, asked before it is sent (#349 review). */
export function confirmText(
  draft: DraftView,
  action: 'promote' | 'reject',
  activeId: number | undefined,
): string {
  const shadow = `KB version ${String(draft.shadow_kb_version_id)}`;
  if (action === 'promote') {
    const retired =
      activeId === undefined ? 'The version in use' : `KB version ${String(activeId)}`;
    return `${retired} is retired, and ${shadow} decides every later session.`;
  }
  return draft.status === 'IN_SHADOW'
    ? `The draft is rejected for good, and its shadow, ${shadow}, with it.`
    : 'The draft is rejected for good.';
}

function Lifecycle({ draft }: { draft: DraftView }) {
  const act = useDraftAction(draft.id);
  const me = useMe();
  const versions = useKbVersions();
  const [reason, setReason] = useState('');
  const [confirming, setConfirming] = useState<'promote' | 'reject' | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const canShadow = draft.status === 'BACKTESTED' && draft.backtested_revision === draft.revision;
  const edited = me.data !== undefined && draft.editors.includes(me.data.id);
  const activeId = versions.data?.items.find((v) => v.status === 'ACTIVE')?.id;
  const staleParent = staleShadowParent(draft, versions.data?.items);
  const failed = act.variables?.action;
  const send = (action: DraftAction) => {
    if (action === 'reject' && reason.trim() === '') return; // cleared after confirming opened
    act.mutate(
      {
        action,
        reason: action === 'reject' ? reason.trim() : undefined,
        // The revision this page shows is the one shadowed, or a 412 (#362).
        version: action === 'shadow' ? draft.version : undefined,
      },
      {
        onSuccess: () => {
          // The button pressed may be gone now: keep the focus in the section.
          heading.current?.focus();
        },
        onSettled: () => {
          setConfirming(null);
        },
      },
    );
  };
  return (
    <section aria-labelledby="lifecycle-title" className="mt-8 rounded-md bg-surface p-6">
      <h2
        id="lifecycle-title"
        ref={heading}
        tabIndex={-1}
        className="text-[18px] font-semibold text-ink focus:outline-none"
      >
        Shadow and promotion
      </h2>
      <p className="mt-1 max-w-[80ch] text-[13px] text-soft">
        {/* Announced: another engineer's promotion or rejection changes it (#361). */}
        <span role="status">{lifecycleNote(draft)}</span>
        {draft.shadow_kb_version_id !== null && (
          <>
            {' '}
            <Link
              to={`/kb?v=${String(draft.shadow_kb_version_id)}`}
              className="text-accent underline-offset-2 hover:underline"
            >
              See KB version {draft.shadow_kb_version_id}
            </Link>
          </>
        )}
      </p>
      {draft.shadow_kb_version_id !== null && <ShadowProgress draft={draft} />}
      <RoleGate permission="fde">
        {confirming !== null ? (
          <div role="group" aria-label="Confirm" className="mt-4 space-y-2 text-[13px]">
            <p>{confirmText(draft, confirming, activeId)}</p>
            <div className="flex gap-2">
              <button
                type="button"
                className={PRIMARY}
                disabled={act.isPending || (confirming === 'reject' && reason.trim() === '')}
                onClick={() => {
                  send(confirming);
                }}
              >
                {confirming === 'promote' ? 'Yes, promote it' : 'Yes, reject it'}
              </button>
              <button
                type="button"
                className={SECONDARY}
                disabled={act.isPending}
                onClick={() => {
                  setConfirming(null);
                }}
              >
                Cancel
              </button>
            </div>
          </div>
        ) : (
          <>
            {canShadow && (
              <div className="mt-4">
                <button
                  type="button"
                  className={PRIMARY}
                  disabled={act.isPending}
                  onClick={() => {
                    send('shadow');
                  }}
                >
                  Put revision {draft.revision} in shadow
                </button>
              </div>
            )}
            {staleParent !== undefined && (
              <div className="mt-4">
                <p className="mb-2 max-w-[80ch] text-[13px] text-soft">
                  KB version {draft.shadow_kb_version_id} was built on version {staleParent}, but
                  version {activeId} is in use now, so it cannot be promoted. Recreating it applies
                  this revision to version {activeId} as a new shadow version, whose shadow
                  evaluations start from none.
                </p>
                <button
                  type="button"
                  className={PRIMARY}
                  disabled={act.isPending}
                  onClick={() => {
                    send('rebase');
                  }}
                >
                  Recreate on current ACTIVE
                </button>
              </div>
            )}
            {draft.status === 'IN_SHADOW' && (
              <div className="mt-4">
                <button
                  type="button"
                  className={staleParent === undefined ? PRIMARY : SECONDARY}
                  disabled={act.isPending || edited || staleParent !== undefined}
                  onClick={() => {
                    act.reset();
                    setConfirming('promote');
                  }}
                >
                  Promote to the KB in use
                </button>
                {edited && (
                  <p className="mt-2 text-[12px] text-muted">
                    You edited this draft, so another engineer approves its promotion (four-eyes).
                  </p>
                )}
              </div>
            )}
            {REJECTABLE.has(draft.status) && (
              <div className="mt-4 flex flex-wrap items-end gap-3">
                <label className="text-[12px] text-muted">
                  Reason for rejecting
                  <input
                    value={reason}
                    maxLength={2000}
                    onChange={(e) => {
                      setReason(e.target.value);
                    }}
                    className="mt-1 block w-[36ch] rounded-md border border-control bg-raised px-3 py-1.5 text-[13px] text-ink"
                  />
                </label>
                <button
                  type="button"
                  className={SECONDARY}
                  disabled={act.isPending || reason.trim() === ''}
                  onClick={() => {
                    act.reset();
                    setConfirming('reject');
                  }}
                >
                  Reject the draft
                </button>
              </div>
            )}
          </>
        )}
      </RoleGate>
      {act.isError && failed !== undefined && (
        <div className="mt-3 max-w-xl">
          <ProblemAlert error={act.error} title={ACTION_FAILED[failed]} />
        </div>
      )}
    </section>
  );
}

/** The share of the evaluations that agree, as a whole percentage. */
function agreement(rate: number | null): string {
  return rate === null ? '—' : `${String(Math.round(rate * 100))}%`;
}

/**
 * docs/11 §5–6 (#525): how far the shadow has got. A promotion needs `minimum_sessions` Guardian
 * sessions evaluated (cases don't count); the report says how many there are, how often the
 * shadow agrees with the KB in use, and what it decides differently.
 */
function ShadowProgress({ draft }: { draft: DraftView }) {
  const report = useShadowReport(draft.id, draft.shadow_kb_version_id);
  if (report.isPending) {
    return <p className="mt-4 text-[13px] text-muted">Loading the shadow report…</p>;
  }
  if (report.isError) {
    return (
      <div className="mt-4 max-w-xl">
        <ProblemAlert error={report.error} title="Could not load the shadow report" />
      </div>
    );
  }
  const r = report.data;
  const sessions = r.evaluations_by_subject.GUARDIAN_SESSION ?? 0;
  const cases = r.evaluations_by_subject.CASE ?? 0;
  const minimum = r.minimum_sessions;
  const enough = minimum !== null && sessions >= minimum;
  return (
    <div aria-label="Shadow progress" role="group" className="mt-4 space-y-3 text-[13px]">
      <p className="text-ink">
        <span className="figure">{sessions}</span>
        {minimum !== null ? (
          <>
            {' '}
            of <span className="figure">{minimum}</span> Guardian sessions evaluated in shadow
          </>
        ) : (
          ' Guardian sessions evaluated in shadow'
        )}
        {cases > 0 && ` (and ${String(cases)} case updates, which don't count)`}.{' '}
        {minimum !== null &&
          (enough
            ? 'Enough to promote.'
            : `${String(minimum - sessions)} more before it can be promoted.`)}
      </p>
      {minimum !== null && (
        <progress
          aria-label="Shadow sessions against the minimum"
          className="h-2 w-full max-w-md"
          max={minimum}
          value={Math.min(sessions, minimum)}
        />
      )}
      <dl className="grid max-w-2xl grid-cols-2 gap-3 md:grid-cols-3">
        <div>
          <dt className="text-[12px] text-muted">Agrees with the KB in use</dt>
          <dd className="figure text-ink">{agreement(r.agreement_rate)}</dd>
        </div>
        <div>
          <dt className="text-[12px] text-muted">Explained by the new typology</dt>
          <dd className="figure text-ink">{r.attributed_to_new}</dd>
        </div>
        <div>
          <dt className="text-[12px] text-muted">Decided differently</dt>
          <dd className="figure text-ink">{r.evaluations - r.agreeing}</dd>
        </div>
      </dl>
      {r.shadow_only_sources.length > 0 && (
        <p className="max-w-[80ch] text-muted">
          Enabled only in the shadow, so never asked yet:{' '}
          {r.shadow_only_sources.map(keyText).join(', ')}. Their effect is not in these figures.
        </p>
      )}
      {r.disagreements.length > 0 && (
        <details>
          <summary className="cursor-pointer text-soft">
            The latest {r.disagreements.length} decided differently
          </summary>
          <ul className="mt-2 space-y-1">
            {r.disagreements.map((d) => (
              <li key={`${d.subject_type}-${d.subject_id}`} className="text-soft">
                {humanise(d.subject_type)} {d.subject_id}: the shadow would{' '}
                {decisionWord(d.shadow_decision)}
                {d.would_select_first !== null && `, asking ${keyText(d.would_select_first)} first`}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function decisionWord(decision: string): string {
  return humanise(decision).toLowerCase();
}

/** Checkboxes for a set of KB keys, kept in the options' order. */
function Choices<T extends string>({
  legend,
  options,
  chosen,
  onChange,
}: {
  legend: string;
  options: readonly T[];
  chosen: readonly T[];
  onChange: (chosen: T[]) => void;
}) {
  return (
    <fieldset>
      <legend className="text-[12px] text-muted">{legend}</legend>
      <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1">
        {options.map((option) => (
          <label key={option} className="flex items-center gap-2 text-[13px] text-ink">
            <input
              type="checkbox"
              checked={chosen.includes(option)}
              onChange={(e) => {
                onChange(
                  options.filter((o) => (o === option ? e.target.checked : chosen.includes(o))),
                );
              }}
            />
            {keyText(option)}
          </label>
        ))}
      </div>
    </fieldset>
  );
}

/**
 * The loss block (docs/11 §3, docs/07 §8): per decision profile and decision, the base in rupees,
 * the rate of the amount, and whether the customer's vulnerability scales it. Until edited it is
 * APP_INVESTMENT's, as the server copies it; an edit stores the whole block.
 */
function LossEditor({
  disabled,
  loss,
  fallback,
  loaded,
  onChange,
}: {
  disabled: boolean;
  /** The KB in use has been read, so a missing fallback is missing, not loading. */
  loaded: boolean;
  loss: LossBlock | null;
  fallback: LossBlock | null;
  onChange: (loss: LossBlock | null) => void;
}) {
  const shown = loss ?? fallback;
  const setCell = (profile: string, decision: string, cell: Partial<LossCell>) => {
    const from = loss ?? fallback ?? {};
    const current = from[profile]?.[decision];
    if (current === undefined) return;
    onChange({
      ...from,
      [profile]: { ...from[profile], [decision]: { ...current, ...cell } },
    });
  };
  return (
    <fieldset disabled={disabled} className="min-w-0 rounded-md bg-surface p-6 lg:col-span-2">
      <legend className="text-[16px] text-ink">Loss block</legend>
      <p className="mt-1 max-w-[80ch] text-[12px] text-muted">
        {loss === null
          ? `${keyText(DEFAULT_LOSS_FROM)}'s, as the server copies it until you edit a cell.`
          : "This draft's own. A cell's loss is its base plus its rate times the amount, scaled by the customer's vulnerability where ticked."}
      </p>
      {loss !== null && (
        <button
          type="button"
          className={`mt-2 ${SECONDARY}`}
          onClick={() => {
            onChange(null);
          }}
        >
          Use {keyText(DEFAULT_LOSS_FROM)}&apos;s block again
        </button>
      )}
      {shown === null ? (
        <p className="mt-3 text-[13px] text-muted">
          {loaded
            ? `The KB in use has no ${keyText(DEFAULT_LOSS_FROM)} to copy, so this draft has no loss block (its issues say so).`
            : 'Loading the loss block…'}
        </p>
      ) : (
        <div className="mt-3 grid gap-6 md:grid-cols-2">
          {Object.entries(shown).map(([profile, decisions]) => (
            <table key={profile} className="w-full text-left text-[13px]">
              <caption className="text-left text-[14px] text-ink">{keyText(profile)}</caption>
              <thead className="text-[12px] text-muted">
                <tr>
                  <th scope="col" className="py-1 pr-3 font-normal">
                    Decision
                  </th>
                  <th scope="col" className="py-1 pr-3 font-normal">
                    Base (₹)
                  </th>
                  <th scope="col" className="py-1 pr-3 font-normal">
                    Rate
                  </th>
                  <th scope="col" className="py-1 font-normal">
                    Vulnerability
                  </th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(decisions).map(([decision, cell]) => {
                  const name = `${keyText(profile)}, ${keyText(decision)}`;
                  return (
                    <tr key={decision}>
                      <th scope="row" className="py-1 pr-3 font-normal">
                        {keyText(decision)}
                      </th>
                      <td className="py-1 pr-3">
                        <input
                          type="number"
                          min={0}
                          step="any"
                          aria-label={`${name}: base`}
                          className={`${INPUT} figure w-24`}
                          value={cell.base_inr}
                          onChange={(e) => {
                            setCell(profile, decision, { base_inr: Number(e.target.value) });
                          }}
                        />
                      </td>
                      <td className="py-1 pr-3">
                        <input
                          type="number"
                          min={0}
                          step="any"
                          aria-label={`${name}: rate`}
                          className={`${INPUT} figure w-24`}
                          value={cell.rate}
                          onChange={(e) => {
                            setCell(profile, decision, { rate: Number(e.target.value) });
                          }}
                        />
                      </td>
                      <td className="py-1">
                        <input
                          type="checkbox"
                          aria-label={`${name}: scaled by vulnerability`}
                          checked={cell.vulnerability_scaled}
                          onChange={(e) => {
                            setCell(profile, decision, { vulnerability_scaled: e.target.checked });
                          }}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ))}
        </div>
      )}
    </fieldset>
  );
}
