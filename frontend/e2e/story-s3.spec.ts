import { expect, test } from '@playwright/test';

import { resetToSeed } from './demo';

// E2E-S3 (docs/21 §4, #116): Ravi's complaint. The admin stages S-3 (his ₹3,00,000 already
// released to Ring-7, the ring's onward moves, the 1930 complaint), then starts the chase from
// it as an investigator would (docs/10 §8: nothing chases on its own). On the chase screen the
// top 3 candidates are approved; their liens are PLACED (this bank) or TICKET_SENT (another),
// and the golden-hour gauge shows money held.
// The stack needs the demo dataset with its personas and trained models (ci.yml e2e job).
const USERNAME = process.env.E2E_USERNAME ?? 'admin';
const PASSWORD = process.env.E2E_PASSWORD ?? 'dev-only-admin-pw';

/** docs/21 E2E-S3: the top 3 candidates are approved. */
const TOP = 3;
/** Staging the story is a worker job; the worker polls its queue. */
const STAGED_WITHIN_MS = 60_000;
/** A lien's status as the screen words it (`humanise`). */
const ACTIVE_LIEN = /^(Placed|Ticket sent)$/;

test('E2E-S3: Ravi’s complaint is chased and the top 3 liens hold money', async ({
  page,
  baseURL,
}) => {
  test.setTimeout(3 * 60_000);
  await page.goto('/');
  await page.getByLabel('Username').fill(USERNAME);
  await page.getByLabel('Password').fill(PASSWORD);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
  // From the seed, so Ring-7's history (and so the trace) is the script's.
  await resetToSeed(page, baseURL);

  await page.goto('/admin');
  const card = page.getByRole('region', { name: 'Demo stories' });
  const ravi = card.getByRole('listitem').filter({ hasText: 'S-3 Ravi' });
  await expect(ravi.getByRole('button', { name: 'Start chase' })).toHaveCount(0);
  await ravi.getByRole('button', { name: 'Stage the story' }).click();
  const start = ravi.getByRole('button', { name: 'Start chase' });
  await expect(start).toBeVisible({ timeout: STAGED_WITHIN_MS });
  await start.click();

  await expect(page).toHaveURL(/\/chase\/[0-9a-f-]{36}$/);
  const candidates = page.getByRole('table', { name: /Freeze candidates/ });
  await expect(candidates).toBeVisible();
  // The top 3 by rank, whatever the default selection was.
  const boxes = candidates.getByRole('checkbox');
  expect(await boxes.count()).toBeGreaterThanOrEqual(TOP);
  for (const [n, box] of (await boxes.all()).entries()) {
    await box.setChecked(n < TOP);
  }
  await page.getByRole('button', { name: `Approve selected (${String(TOP)})` }).click();

  const liens = page.getByRole('table', { name: /Liens/ });
  const rows = liens.getByRole('row').filter({ has: page.getByRole('rowheader') });
  await expect(rows).toHaveCount(TOP);
  for (const row of await rows.all()) {
    await expect(row.getByRole('cell').nth(2)).toHaveText(ACTIVE_LIEN);
  }
  const gauge = page.getByRole('meter', { name: 'Recovered within the golden hour' });
  await expect
    .poll(async () => Number(await gauge.getAttribute('aria-valuenow')), {
      message: 'money recovered within the golden hour',
    })
    .toBeGreaterThan(0);
});
