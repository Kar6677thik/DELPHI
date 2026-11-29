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

  await page.getByRole('button', { name: 'Run an evaluation (test profile)' }).click();
  const results = page.getByRole('table', { name: 'Results: B1, B2 and DELPHI' });
  await expect(results).toBeVisible({ timeout: RESULTS_WITHIN_MS });
  await expect(results.getByRole('columnheader')).toHaveText(['Metric', 'B1', 'B2', 'DELPHI']);
  // Every metric row has a cell per policy, each a figure or "n/a".
  const recall = results.getByRole('row', { name: /^Fraud recall \(count\)/ });
  await expect(recall.getByRole('cell')).toHaveCount(3);
  await expect(recall.getByRole('cell').first()).toHaveText(/^(\d+\.\d%|n\/a)/);
  await expect(page.getByRole('link', { name: 'Download the report (markdown)' })).toBeVisible();
});
