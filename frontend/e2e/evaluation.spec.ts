import AxeBuilder from '@axe-core/playwright';
import { expect, test } from '@playwright/test';

import { ADMIN, ADMIN_PASSWORD, signIn } from './session';

// E2E-S5 (docs/21 §4, #125): the admin runs an evaluation on the `test` profile, and the
// results table renders three policies. The run generates `test` in memory and leaves the bank
// alone (docs/22 §1 step 8), so it runs on the demo-seeded stack.
/** The worker polls its queue, then generates `test`, trains sensing and replays five policies. */
const RESULTS_WITHIN_MS = 3 * 60_000;

test('E2E-S5: the admin runs an evaluation and the results show three policies', async ({
  page,
}) => {
  test.setTimeout(RESULTS_WITHIN_MS + 60_000);
  await signIn(page, ADMIN, ADMIN_PASSWORD);
  await page.goto('/evaluation');
  await expect(page.getByRole('heading', { name: 'Evaluation' })).toBeVisible();

  // A run an earlier test left on the stack shows first: note its report link, so the results
  // below are proved to be this run's (the link names the run shown).
  const download = page.getByRole('link', { name: 'Download the report (markdown)' });
  await expect(page.getByText(/^Loading/)).toHaveCount(0);
  const before = (await download.count()) > 0 ? await download.getAttribute('href') : null;
  const run = page.getByRole('button', { name: 'Run an evaluation (test profile)' });
  await run.click();
  // Wait for this run, not one an earlier run left on the stack: the button says it is running
  // until the job finishes.
  await expect(page.getByRole('button', { name: 'Running the evaluation…' })).toBeVisible();
  await expect(run).toBeVisible({ timeout: RESULTS_WITHIN_MS });
  await expect(page.getByRole('alert')).toHaveCount(0);
  const results = page.getByRole('table', { name: 'Results: B1, B2 and DELPHI' });
  await expect(results).toBeVisible();
  await expect(results.getByRole('columnheader')).toHaveText(['Metric', 'B1', 'B2', 'DELPHI']);
  // Every metric row has a cell per policy, each a figure or "n/a".
  const recall = results.getByRole('row', { name: /^Fraud recall \(count\)/ });
  await expect(recall.getByRole('cell')).toHaveCount(3);
  await expect(recall.getByRole('cell').first()).toHaveText(/^(\d+\.\d%|n\/a)/);
  await expect(download).toBeVisible();
  const after = await download.getAttribute('href');
  expect(after).toMatch(/^\/api\/v1\/evaluations\/[0-9a-f-]{36}\/report$/);
  expect(after).not.toBe(before);

  // The a11y scan runs before this test and sees the empty page: scan the results too (NFR-14).
  const scan = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze();
  const serious = scan.violations.filter((v) => v.impact === 'serious' || v.impact === 'critical');
  expect(serious.map((v) => v.id)).toEqual([]);
});
