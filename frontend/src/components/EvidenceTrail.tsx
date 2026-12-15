/**
 * The evidence trail (docs/08 §6, docs/18 §3): how each observation moved the belief in the
 * hypothesis DELPHI ends on. One row per step, the prior first: what was observed, then that
 * one hypothesis's probability as a thin bar in its KB colour, with the signed change from the
 * step before. One series in one hue, so a reader follows a single story (the coached answer
 * pulling it back, the spell-breaker taking it to the lead) instead of a stacked bar per step.
 */
import { forDark, type HypothesisStyles, percent } from './HypothesisBar';

export interface TrailStep {
  /** What was observed ("Call status"), or the prior. */
  observation: string;
  /** Its outcome in words ("On a call, unknown number"); none for the prior. */
  outcome?: string;
  probs: Readonly<Record<string, number>>;
}

const FALLBACK = '#8A8C92';

/** The change in percentage points, signed; a change under half a point is "0". */
export function pointsChange(now: number, before: number): string {
  const points = Math.round((now - before) * 100);
  if (points === 0) return '0';
  return points > 0 ? `+${String(points)}` : `−${String(-points)}`;
}

export function EvidenceTrail({
  steps,
  focus,
  styles,
}: {
  steps: readonly TrailStep[];
  /** The hypothesis the trail follows: the one DELPHI leans to at the end. */
  focus: string;
  styles: HypothesisStyles;
}) {
  const style = styles[focus];
  const name = style?.name ?? focus;
  const color = forDark(style?.color ?? FALLBACK);
  return (
    <table className="w-full text-left text-[14px]">
      <caption className="sr-only">
        The probability of {name} after each observation, and how much each one moved it
      </caption>
      <thead className="text-[12px] text-muted">
        <tr className="border-b border-line">
          <th scope="col" className="py-2 pr-4 font-normal">
            Observation
          </th>
          <th scope="col" className="w-[42%] py-2 pr-4 font-normal">
            {name}
          </th>
          <th scope="col" className="py-2 text-right font-normal">
            Change
          </th>
        </tr>
      </thead>
      <tbody>
        {steps.map((step, i) => {
          const share = step.probs[focus] ?? 0;
          const before = i > 0 ? (steps[i - 1]?.probs[focus] ?? 0) : null;
          const change = before === null ? null : pointsChange(share, before);
          return (
            <tr key={`${String(i)}-${step.observation}`} className="border-b border-rule">
              <th scope="row" className="py-3 pr-4 align-top font-normal">
                <span className="block text-ink">{step.observation}</span>
                {step.outcome && (
                  <span className="mt-0.5 block text-[13px] text-muted">{step.outcome}</span>
                )}
              </th>
              <td className="py-3 pr-4 align-top">
                <div className="flex items-center gap-3">
                  <div className="h-1.5 flex-1 rounded-full bg-raised" aria-hidden="true">
                    <div
                      className="h-1.5 rounded-full"
                      style={{
                        width: `${String(Math.round(share * 1000) / 10)}%`,
                        background: color,
                      }}
                    />
                  </div>
                  <span className="figure w-12 text-right text-ink">{percent(share)}</span>
                </div>
              </td>
              <td className="figure py-3 text-right align-top text-soft">
                {change === null ? <span className="text-muted">—</span> : change}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
