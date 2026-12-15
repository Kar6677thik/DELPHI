import { expect, test } from '@playwright/test';

import { finishedJob, POLL_MS, resetToSeed } from './demo';
import { ADMIN, ADMIN_PASSWORD, signIn } from './session';

// E2E-S4 (docs/21 §4, docs/11 §7, #119), its first half: the admin runs S-4's first step from
// /admin (the 15 victims' collect-refund payments), the Guardian decides their sessions, and the
// FDE runs the Scout, which must find them as one cluster. The rest of the journey (edit the
// draft, backtest, shadow, promote as a second user, the fresh payment) follows once the
// victims' sessions reach the Scout queue: TD-6 / #359. Until then it is a known failure, marked
// `test.fail` as ENG-S4 is strict `xfail` (the owner's decision on #36): the day the Scout finds
// the cluster, this turns red, and the mark comes off. Each session's P(UNEXPLAINED) is logged,
// so a run shows how far it is (first CI run: 6 of 15 queued, no cluster).
// The stack needs the demo dataset with its personas and trained models (ci.yml e2e job).

/** docs/14 §6: the collect-refund victims S-4's first step pays from. */
const VICTIMS = 15;
/** docs/11 §2: HDBSCAN's `min_cluster_size`; docs/11 §7 asks for one cluster of ≥ 10. */
const CLUSTER_AT_LEAST = 10;
/** The 15 sessions, one every 2 s, each answered by the simulated customer. */
const DECIDED_WITHIN_MS = 3 * 60_000;
const TERMINAL = new Set(['DECIDED', 'CANCELLED_BY_CUSTOMER']);

interface Session {
  id: string;
  status: string;
  decision: string | null;
  posterior: Record<string, number> | null;
  unexplained: boolean;
  probe_runs: { probe_key: string; outcome: string | null }[];
}

interface Cluster {
  size: number;
  member_refs: Record<string, string>[];
}

test('E2E-S4: the victims’ sessions are queued and the Scout clusters them', async ({
  page,
  baseURL,
}) => {
  test.fail(true, 'TD-6 / #359: too few victims reach the Scout queue for a cluster');
  test.setTimeout(8 * 60_000);
  await signIn(page, ADMIN, ADMIN_PASSWORD);
  await resetToSeed(page, baseURL);

  await page.goto('/admin');
  const card = page.getByRole('region', { name: 'Demo stories' });
  const reveal = card.getByRole('listitem').filter({ hasText: 'S-4 The reveal' });
  const queued = page.waitForResponse(
    (r) => r.url().endsWith('/admin/demo/scenarios/S4/run') && r.request().method() === 'POST',
  );
  await reveal.getByRole('button', { name: 'Run the next step' }).click();
  const job = await finishedJob(page.request, ((await (await queued).json()) as { id: string }).id);
  await expect(reveal.getByText(`Victims: ${String(VICTIMS)} sessions started.`)).toBeVisible();
  const ids = (job.result?.session_ids ?? []) as string[];
  expect(ids).toHaveLength(VICTIMS);

  const sessions: Session[] = [];
  await expect
    .poll(
      async () => {
        sessions.length = 0;
        for (const id of ids) {
          sessions.push(
            (await (await page.request.get(`/api/v1/guardian/sessions/${id}`)).json()) as Session,
          );
        }
        return sessions.filter((s) => TERMINAL.has(s.status)).length;
      },
      {
        timeout: DECIDED_WITHIN_MS,
        intervals: [5 * POLL_MS],
        message: 'the victims’ sessions end',
      },
    )
    .toBe(VICTIMS);
  const unexplained = sessions.map((s) => s.posterior?.UNEXPLAINED ?? 0);
  console.log(
    `S-4 sessions: P(UNEXPLAINED) ${unexplained.map((p) => p.toFixed(3)).join(' ')};`,
    `queued for the Scout ${String(sessions.filter((s) => s.unexplained).length)} of ${String(VICTIMS)};`,
    `decisions ${sessions.map((s) => s.decision ?? s.status).join(' ')}`,
  );
  // What the Scout clusters on (docs/11 §2): each queued session's observed probe outcomes.
  for (const s of sessions.filter((x) => x.unexplained)) {
    const seen = s.probe_runs.filter((r) => r.outcome !== null);
    console.log(
      `S-4 queued ${s.id}: ${seen.map((r) => `${r.probe_key}=${r.outcome ?? ''}`).join(' ')}`,
    );
  }

  await page.goto('/scout');
  await page.getByRole('button', { name: 'Run the Scout now' }).click();
  await expect(page.getByText('The run ended. Its clusters are below.')).toBeVisible({
    timeout: 2 * 60_000,
  });
  const clusters = (
    (await (await page.request.get('/api/v1/scout/clusters')).json()) as { items: Cluster[] }
  ).items;
  const victims = new Set(ids);
  const best = Math.max(
    0,
    ...clusters.map((c) => c.member_refs.filter((m) => victims.has(m.subject_id ?? '')).length),
  );
  console.log(
    `S-4 Scout: ${String(clusters.length)} clusters; most victims in one: ${String(best)}`,
  );
  expect(best).toBeGreaterThanOrEqual(CLUSTER_AT_LEAST);
});
