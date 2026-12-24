import { expect, type Locator, type Page, test } from '@playwright/test';

import { approvedTexts, resetToSeed } from './demo';

// E2E-S1 (docs/21 §4, #101): Kamala, on a call with an unknown number and typing normally,
// pays a "safe account" at her script's 23:40 (#291); answering what is asked as her persona
// script does (purpose, then the spell-breaker with an app switch), she ends on the protective
// screen. Then the Navigator half, in template mode: her case runs the COERCION protocol with
// the outreach call pinned; the investigator records CONFIRMS_COERCION, disposes CONFIRM_FRAUD,
// and the DD pack is complete (FR-NAV-10, FR-NAV-11).
// The stack needs the demo dataset with its personas and trained models (ci.yml e2e job).
const USERNAME = process.env.E2E_USERNAME ?? 'admin';
const PASSWORD = process.env.E2E_PASSWORD ?? 'dev-only-admin-pw';

/** Kamala's answer times, from `sim/config/personas.yaml` S1 (`after_s`). */
const PURPOSE_AFTER_MS = 6_000;
const SPELL_BREAKER_AFTER_MS = 11_000;
const STEP_UP_AFTER_MS = 2_000;
/** Staging the story is a worker job; each probe waits on the planner. */
const STAGED_WITHIN_MS = 60_000;
const DECIDED_WITHIN_MS = 90_000;
/** The hold opens the case; each evidence record's narrative is a worker job (docs/09 §7). */
const CASE_WITHIN_MS = 30_000;
const DD_PACK_WITHIN_MS = 60_000;
const OUTREACH = 'Customer outreach call';
/** Kamala reads Telugu: an APPROVED `te` variant if the KB has one, else English (#4). */
const KAMALA_LANGUAGE = 'te';
/** The yes/no questions (docs/08 §4) the Guardian may put to her; she answers "No". */
const SPELL_BREAKER_DA = 'SPELL_BREAKER_DIGITAL_ARREST';
const YES_NO_QUESTIONS = [SPELL_BREAKER_DA, 'SPELL_BREAKER_INVESTMENT'] as const;

interface Run {
  seq: number;
  probe_key: string;
  mode: string;
  status: string;
}

/** One app switch (docs/08 §4 `visibility_hidden_count`): the page hides, then comes back. */
async function switchAppAndBack(page: Page): Promise<void> {
  for (const state of ['hidden', 'visible']) {
    await page.evaluate((s) => {
      Object.defineProperty(document, 'visibilityState', { value: s, configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
    }, state);
  }
}

test('E2E-S1: Kamala is protected, and her case ends in a complete DD pack', async ({
  page,
  baseURL,
}) => {
  test.setTimeout(6 * 60_000);
  await page.goto('/');
  await page.getByLabel('Username').fill(USERNAME);
  await page.getByLabel('Password').fill(PASSWORD);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
  // From the seed: earlier journeys' S-1 runs change her history (payee saved, 24 h counts),
  // and with it the prior and the path (#291).
  await resetToSeed(page, baseURL);
  // The texts she may see for each yes/no question: the planner may also explore (the KB's
  // exploration epsilon), e.g. ask the investment spell-breaker first, which she answers "No".
  const questionTexts = new Map<string, string[]>();
  for (const key of YES_NO_QUESTIONS) {
    questionTexts.set(key, await approvedTexts(page.request, key, KAMALA_LANGUAGE));
  }

  await page.goto('/phone?story=S1');
  await expect(page.getByText(/S-1 Kamala is staged/)).toBeVisible({ timeout: STAGED_WITHIN_MS });
  const around = page.getByRole('group', { name: 'Around the customer' });
  // Her caller rings (#575): she accepts, and goes back to the bank app with the call running.
  const phone = page.getByRole('region', { name: 'Customer’s phone' });
  await phone.getByRole('button', { name: 'Accept' }).click();
  await phone.getByRole('button', { name: 'Back to DemoBank' }).click();
  await expect(around.getByText('On a call, unknown number')).toBeVisible();
  await expect(around.getByRole('button', { name: 'Natural' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );

  const paid = page.waitForResponse(
    (r) => r.url().endsWith('/api/v1/guardian/sessions') && r.request().method() === 'POST',
  );
  await phone.getByRole('button', { name: /^Pay/ }).click();
  const { id } = (await (await paid).json()) as { id: string };

  const started = Date.now();
  const left = () => Math.max(DECIDED_WITHIN_MS - (Date.now() - started), 1);
  const protectedScreen = phone.getByRole('heading', { name: 'Hang up.' });
  const decided = phone.getByRole('button', { name: 'Done' });
  const purpose = phone.getByRole('button', { name: 'Family or a friend' });
  const no = phone.getByRole('button', { name: 'No', exact: true });
  const sensor = phone.getByRole('button', { name: 'Touch the sensor' });
  const otp = phone.getByLabel('One-time code');
  const pause = phone.getByRole('button', { name: 'Send now' });
  const answer = async (screen: Locator, afterMs: number, act: () => Promise<void>) => {
    // Each probe screen is keyed by its run: wait for this one to go, even when the next
    // probe looks the same (two spell-breakers in a row both have a "No").
    const shown = await screen.elementHandle();
    await page.waitForTimeout(afterMs);
    await act();
    await page.waitForFunction((el) => !el?.isConnected, shown, { timeout: left() });
  };
  /** What the session did, for a failure: its prior (and why), posterior and every run. */
  const trail = async (): Promise<string> => {
    const s = (await (await page.request.get(`/api/v1/guardian/sessions/${id}`)).json()) as {
      status: string;
      decision: string | null;
      posterior: Record<string, number>;
      prior: { probs: Record<string, number>; open_mass: number | null; top_features: unknown[] };
      probe_runs: (Run & {
        outcome: string | null;
        posterior_after: Record<string, number> | null;
      })[];
    };
    const round = (m: Record<string, number> | null) =>
      JSON.stringify(
        Object.fromEntries(Object.entries(m ?? {}).map(([k, v]) => [k, +v.toFixed(3)])),
      );
    return [
      `session ${s.status} ${s.decision ?? '-'}`,
      `prior ${round(s.prior.probs)} open_mass ${String(s.prior.open_mass)}`,
      `prior top features ${JSON.stringify(s.prior.top_features)}`,
      ...[...s.probe_runs]
        .sort((a, b) => a.seq - b.seq)
        .map(
          (r) =>
            `  ${r.probe_key} ${r.mode} ${r.status} ${r.outcome ?? '-'} → ${round(r.posterior_after)}`,
        ),
      `posterior ${round(s.posterior)}`,
    ].join('\n');
  };
  /** The probe the phone is showing, from the server: the one awaiting the customer. */
  const awaiting = async (): Promise<string> => {
    const s = (await (await page.request.get(`/api/v1/guardian/sessions/${id}`)).json()) as {
      probe_runs: Run[];
    };
    return s.probe_runs.find((r) => r.status === 'AWAITING_CUSTOMER')?.probe_key ?? '';
  };
  let spellBreakers = 0;
  /** Plays the session to its decision as Kamala's script does, then checks ENG-S1's path. */
  const play = async (): Promise<void> => {
    while (!(await decided.isVisible())) {
      await expect(decided.or(purpose).or(no).or(sensor).or(otp).or(pause)).toBeVisible({
        timeout: left(),
      });
      if (await purpose.isVisible()) {
        await answer(purpose, PURPOSE_AFTER_MS, () => purpose.click());
      } else if (await no.isVisible()) {
        const key = await awaiting();
        const heading = (await phone.getByRole('heading', { level: 2 }).innerText())
          .replace(/\s+/g, ' ')
          .trim();
        expect(questionTexts.get(key), `an APPROVED variant of ${key}`).toContain(heading);
        if (key === SPELL_BREAKER_DA) spellBreakers += 1;
        await answer(no, SPELL_BREAKER_AFTER_MS, async () => {
          await switchAppAndBack(page);
          await no.click();
        });
      } else if (await pause.isVisible()) {
        // A cooling-off runs ten real minutes (the server refuses faked timings): ENG-S1
        // protects her before that (#291).
        throw new Error('S-1 reached the cooling-off instead of the protective screen (#291)');
      } else if (await sensor.isVisible()) {
        await answer(sensor, STEP_UP_AFTER_MS, () => sensor.click());
      } else if (await otp.isVisible()) {
        const sms = await phone
          .getByRole('status')
          .filter({ hasText: 'one-time code' })
          .innerText();
        const code = /\b(\d{6})\b/.exec(sms)?.[1] ?? '';
        await answer(otp, STEP_UP_AFTER_MS, async () => {
          await otp.fill(code);
          await phone.getByRole('button', { name: 'Confirm' }).click();
        });
      }
    }
    await expect(protectedScreen).toBeVisible();
    expect(spellBreakers, 'the DA spell-breaker was asked (ENG-S1)').toBe(1);

    const view = await page.request.get(`/api/v1/guardian/sessions/${id}`);
    expect(view.ok()).toBe(true);
    const session = (await view.json()) as {
      decision: string | null;
      prior: { source: string };
      probe_runs: Run[];
    };
    expect(session.decision).toBe('PROTECTIVE_HOLD');
    // The story starts from its scripted prior and plays greedily (docs/06 §17, #291), so it
    // takes ENG-S1's typed-normally path: the purpose question, then the spell-breaker.
    expect(session.prior.source).toBe('STORY_SCRIPT');
    const active = [...session.probe_runs]
      .filter((r) => r.mode === 'ACTIVE')
      .sort((a, b) => a.seq - b.seq)
      .map((r) => r.probe_key);
    expect(active).toEqual(['PURPOSE_QUESTION', SPELL_BREAKER_DA]);
  };
  try {
    await play();
  } catch (error) {
    // Any failure says what the session did, from the server's view.
    throw new Error(`${String(error)}\n${await trail()}`, { cause: error });
  }

  // The Navigator half: the hold opened her case.
  let caseId = '';
  await expect
    .poll(
      async () => {
        const s = (await (await page.request.get(`/api/v1/guardian/sessions/${id}`)).json()) as {
          case_id: string | null;
        };
        caseId = s.case_id ?? '';
        return caseId;
      },
      { timeout: CASE_WITHIN_MS, message: 'the protective hold opened a case' },
    )
    .not.toBe('');
  await page.goto(`/cases/${caseId}`);
  await expect(page.getByRole('heading', { name: 'Navigator console' })).toBeVisible();
  // The COERCION protocol (docs/09 §6), with the outreach call pinned at the top.
  await expect(page.getByText('Coercion', { exact: true })).toBeVisible();
  const next = page.getByRole('table', { name: 'Evidence to fetch next, best first' });
  const first = next.getByRole('row').nth(1);
  await expect(first).toContainText(OUTREACH);
  await expect(first.getByText('Protocol', { exact: true })).toBeVisible();

  await first.getByRole('button', { name: 'Record call' }).click();
  const call = page.getByRole('form', { name: 'Record the outreach call' });
  await call.getByRole('radio', { name: 'Confirms coercion' }).check();
  await call.getByLabel('Note').fill('She was told to move the money to a safe account.');
  await call.getByRole('button', { name: 'Record' }).click();
  await expect(call).toHaveCount(0);

  const decide = page.getByRole('form', { name: 'Decide the case' });
  await decide.getByRole('radio', { name: /^Confirm fraud/ }).check();
  await decide.getByLabel('Typology').selectOption('APP_DIGITAL_ARREST');
  await decide.getByLabel('Confidence (1–5)').selectOption('5');
  const rationale = decide.getByLabel('Override rationale');
  if (await rationale.isVisible()) {
    await rationale.fill('The outreach call confirmed coercion.');
  }
  await decide.getByRole('button', { name: 'Decide' }).click();
  await expect(page.getByRole('form', { name: 'Decide the case' })).toHaveCount(0);

  // The DD pack completes once the call's narrative is written (a worker job).
  await expect
    .poll(
      async () =>
        (
          (await (await page.request.get(`/api/v1/cases/${caseId}`)).json()) as {
            dd_pack_complete: boolean;
          }
        ).dd_pack_complete,
      { timeout: DD_PACK_WITHIN_MS, message: 'the DD pack is complete' },
    )
    .toBe(true);
  await page.goto(`/cases/${caseId}/dd-pack`);
  // Exact: "Incomplete" contains "complete", and hasText matches any case-insensitive part.
  await expect(page.getByRole('status').getByText('Complete', { exact: true })).toBeVisible();
});
