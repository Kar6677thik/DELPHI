import type { ChaseGraph as Graph, ChaseGraphEdge, ChaseGraphNode } from '../api/chase';
import { formatPaise } from './MoneyText';

/** How many characters of an account id stay readable (docs/10 §7: accounts are masked). */
const MASK_KEEPS = 4;

/** An account id on screen: masked to its last characters. */
export function maskAccount(id: string): string {
  return `••••${id.slice(-MASK_KEEPS)}`;
}

// The drawing's geometry, in SVG units (docs/10 §7: laid out left to right by hop depth).
const COLUMN_GAP = 220;
const ROW_GAP = 76;
const MARGIN_X = 72;
const MARGIN_Y = 48;
const MIN_RADIUS = 8;
const MAX_RADIUS = 24;
/** Transfers both ways between two accounts are drawn apart, each with its own label. */
const PAIR_OFFSET = 5;
const LABEL_GAP = 7;
/** The end of every flow whose payee is not an account: cashed out, or still in flight. */
export const OUT = 'out';

export interface PlacedNode {
  key: string;
  node: ChaseGraphNode | null;
  x: number;
  y: number;
  r: number;
}

export interface PlacedEdge {
  from: string;
  to: string;
  taintPaise: number;
  reported: boolean;
}

export interface GraphLayout {
  width: number;
  height: number;
  nodes: PlacedNode[];
  edges: PlacedEdge[];
}

/** A node's radius: its area grows with its taint now, so a node holding nothing is smallest. */
function radius(taint: number, most: number): number {
  if (most <= 0) return MIN_RADIUS;
  return MIN_RADIUS + (MAX_RADIUS - MIN_RADIUS) * Math.sqrt(Math.max(taint, 0) / most);
}

/** Lays the graph out (docs/10 §7): one column per hop, each column by taint now (most first),
 * then the flows that left the trace in a last column. Flows between the same two ends are one
 * edge, labelled with their total. */
export function layoutGraph(graph: Graph): GraphLayout {
  const byHop = new Map<number, ChaseGraphNode[]>();
  for (const node of graph.nodes) {
    const column = byHop.get(node.hop) ?? [];
    column.push(node);
    byHop.set(node.hop, column);
  }
  const hops = [...byHop.keys()].sort((a, b) => a - b);
  const hasOut = graph.edges.some((e) => e.to_account_id === null);
  const columns = hops.map((hop) =>
    (byHop.get(hop) ?? []).sort(
      (a, b) => b.taint_now_paise - a.taint_now_paise || a.account_id.localeCompare(b.account_id),
    ),
  );
  const tallest = Math.max(1, ...columns.map((c) => c.length));
  const height = MARGIN_Y * 2 + (tallest - 1) * ROW_GAP;
  const columnCount = columns.length + (hasOut ? 1 : 0);
  const width = MARGIN_X * 2 + Math.max(columnCount - 1, 0) * COLUMN_GAP;
  const most = Math.max(0, ...graph.nodes.map((n) => n.taint_now_paise));
  const centre = (count: number, index: number) => height / 2 + (index - (count - 1) / 2) * ROW_GAP;
  const nodes: PlacedNode[] = columns.flatMap((column, c) =>
    column.map((node, i) => ({
      key: node.account_id,
      node,
      x: MARGIN_X + c * COLUMN_GAP,
      y: centre(column.length, i),
      r: radius(node.taint_now_paise, most),
    })),
  );
  if (hasOut)
    nodes.push({
      key: OUT,
      node: null,
      x: MARGIN_X + columns.length * COLUMN_GAP,
      y: height / 2,
      r: MIN_RADIUS,
    });
  const known = new Set(nodes.map((n) => n.key));
  const totals = new Map<string, PlacedEdge>();
  for (const edge of graph.edges) {
    const to = edge.to_account_id ?? OUT;
    if (!known.has(edge.from_account_id) || !known.has(to)) continue;
    const key = `${edge.from_account_id}>${to}`;
    const seen = totals.get(key);
    if (seen) {
      seen.taintPaise += edge.taint_paise;
      seen.reported ||= edge.reported;
    } else
      totals.set(key, {
        from: edge.from_account_id,
        to,
        taintPaise: edge.taint_paise,
        reported: edge.reported,
      });
  }
  return { width, height, nodes, edges: [...totals.values()] };
}

/** A node's fill by its mule score (docs/10 §7): from the quiet surface (0) to the alarm colour
 * (1). An account not scored yet stays the control grey. */
export function muleFill(pMule: number | null): string {
  if (pMule === null) return 'var(--color-control)';
  const share = Math.round(Math.min(Math.max(pMule, 0), 1) * 100);
  return `color-mix(in srgb, var(--color-negative) ${String(share)}%, var(--color-raised))`;
}

function nodeLabel(node: ChaseGraphNode): string {
  const score = node.p_mule === null ? 'not scored' : `mule score ${node.p_mule.toFixed(2)}`;
  const where = node.internal ? 'this bank' : `bank ${node.bank_code}`;
  return `${maskAccount(node.account_id)}, hop ${String(node.hop)}, ${where}, holds ${formatPaise(
    node.taint_now_paise,
  )} of the traced money, ${score}`;
}

/** The Chase graph (docs/10 §7): accounts sized by their taint now, filled by their mule score,
 * with a solid border at this bank and a dashed one at another; edges labelled with the taint
 * they carried. The candidates table below carries the same accounts as text. */
export function ChaseGraph({ graph }: { graph: Graph }) {
  if (graph.nodes.length === 0) return null;
  const layout = layoutGraph(graph);
  const at = new Map(layout.nodes.map((n) => [n.key, n]));
  const keys = new Set(layout.edges.map((e) => `${e.from}>${e.to}`));
  return (
    <section aria-labelledby="graph-title">
      <h2 id="graph-title" className="text-[16px] font-semibold">
        Where the money went
      </h2>
      <p className="mt-1 text-[12px] text-muted">
        Left to right by hop. Larger: holds more of the traced money now. Redder: higher mule score.
        Solid border: this bank; dashed: another bank.
      </p>
      <div className="mt-3 overflow-x-auto rounded-md bg-surface px-4 py-3">
        <svg
          role="img"
          aria-labelledby="graph-title graph-summary"
          width={layout.width}
          height={layout.height}
          viewBox={`0 0 ${String(layout.width)} ${String(layout.height)}`}
          className="block"
        >
          <desc id="graph-summary">
            {`${String(graph.nodes.length)} accounts and ${String(layout.edges.length)} flows of traced money.`}
          </desc>
          <defs>
            <marker
              id="chase-arrow"
              viewBox="0 0 8 8"
              refX="7"
              refY="4"
              markerWidth="6"
              markerHeight="6"
              orient="auto-start-reverse"
            >
              <path d="M0,0 L8,4 L0,8 z" fill="var(--color-muted)" />
            </marker>
          </defs>
          {layout.edges.map((edge) => {
            const paired = keys.has(`${edge.to}>${edge.from}`);
            const from = at.get(edge.from);
            const to = at.get(edge.to);
            if (!from || !to) return null;
            const dx = to.x - from.x;
            const dy = to.y - from.y;
            const length = Math.hypot(dx, dy) || 1;
            // The normal to the edge's direction: the reverse edge's points the other way, so a
            // pair of transfers between two accounts sits on two sides of the line between them.
            const nx = -dy / length;
            const ny = dx / length;
            const shift = paired ? PAIR_OFFSET : 0;
            const x1 = from.x + (dx / length) * from.r + nx * shift;
            const y1 = from.y + (dy / length) * from.r + ny * shift;
            const x2 = to.x - (dx / length) * (to.r + 2) + nx * shift;
            const y2 = to.y - (dy / length) * (to.r + 2) + ny * shift;
            const labelX = (x1 + x2) / 2 + (paired ? nx * LABEL_GAP : 0);
            const labelY = (y1 + y2) / 2 + (paired ? ny * LABEL_GAP : -LABEL_GAP + 1);
            return (
              <g key={`${edge.from}>${edge.to}`}>
                <line
                  x1={x1}
                  y1={y1}
                  x2={x2}
                  y2={y2}
                  stroke={edge.reported ? 'var(--color-warning)' : 'var(--color-muted)'}
                  strokeWidth={1.5}
                  markerEnd="url(#chase-arrow)"
                />
                <text
                  x={labelX}
                  y={labelY}
                  textAnchor="middle"
                  className="figure fill-[var(--color-soft)] text-[11px]"
                >
                  {formatPaise(edge.taintPaise)}
                </text>
              </g>
            );
          })}
          {layout.nodes.map((placed) => (
            <g key={placed.key}>
              <title>
                {placed.node ? nodeLabel(placed.node) : 'Cashed out, or still in flight'}
              </title>
              <circle
                cx={placed.x}
                cy={placed.y}
                r={placed.r}
                fill={placed.node ? muleFill(placed.node.p_mule) : 'var(--color-ground)'}
                stroke={placed.node?.internal ? 'var(--color-accent)' : 'var(--color-soft)'}
                strokeWidth={2}
                strokeDasharray={placed.node?.internal ? undefined : '4 3'}
              />
              <text
                x={placed.x}
                y={placed.y + placed.r + 14}
                textAnchor="middle"
                className="fill-[var(--color-muted)] text-[11px]"
              >
                {placed.node
                  ? `${maskAccount(placed.node.account_id)} · ${placed.node.bank_code}`
                  : 'Out'}
              </text>
            </g>
          ))}
        </svg>
      </div>
      {/* The drawing's text alternative (WCAG 2.2 AA, docs/18 §5): every flow, reported or
          onward, with its masked ends and amount. */}
      <ul aria-label="Flows of traced money" className="sr-only">
        {layout.edges.map((edge) => (
          <li key={`${edge.from}>${edge.to}`}>{flowText(edge)}</li>
        ))}
      </ul>
    </section>
  );
}

/** One flow in words, for the graph's text alternative. */
export function flowText(edge: PlacedEdge): string {
  const to = edge.to === OUT ? 'cashed out or in flight' : maskAccount(edge.to);
  const kind = edge.reported ? 'Reported payment' : 'Onward transfer';
  return `${kind}: ${maskAccount(edge.from)} to ${to}, ${formatPaise(edge.taintPaise)}`;
}

/** The onward transfers, newest first (docs/10 §7): the live feed of the mule network moving
 * the money on. Every re-trace re-reads it. */
export function onwardTransfers(graph: Graph): ChaseGraphEdge[] {
  return graph.edges.filter((e) => !e.reported).sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
}

const FEED_SHOWS = 20;
const TIME = new Intl.DateTimeFormat('en-IN', {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
  timeZone: 'UTC',
});

/** The live feed (docs/10 §7): the onward transfers the last trace found, newest first. */
export function OnwardFeed({ graph }: { graph: Graph }) {
  if (graph.nodes.length === 0) return null;
  const transfers = onwardTransfers(graph);
  return (
    <section aria-labelledby="feed-title">
      <h2 id="feed-title" className="text-[16px] font-semibold">
        Onward transfers
      </h2>
      {transfers.length === 0 ? (
        <p className="mt-3 rounded-md border border-dashed border-control px-4 py-3 text-[13px] text-muted">
          No traced money has moved on from the reported payees yet.
        </p>
      ) : (
        <ol
          aria-labelledby="feed-title"
          className="mt-3 divide-y divide-[var(--color-line)] rounded-md bg-surface px-6 py-2 text-[13px]"
        >
          {transfers.slice(0, FEED_SHOWS).map((t) => (
            <li key={t.payment_id} className="flex flex-wrap items-baseline gap-x-4 py-2">
              <time dateTime={t.at} className="figure text-muted">
                {TIME.format(Date.parse(t.at))} UTC
              </time>
              <span className="font-mono text-soft">
                {maskAccount(t.from_account_id)} →{' '}
                {t.to_account_id === null
                  ? t.in_flight
                    ? 'in flight'
                    : 'cashed out'
                  : maskAccount(t.to_account_id)}
              </span>
              <span className="figure ml-auto text-ink">{formatPaise(t.taint_paise)}</span>
            </li>
          ))}
        </ol>
      )}
      {transfers.length > FEED_SHOWS && (
        <p className="mt-2 text-[12px] text-muted">
          {`The ${String(FEED_SHOWS)} newest of ${String(transfers.length)} onward transfers.`}
        </p>
      )}
    </section>
  );
}
