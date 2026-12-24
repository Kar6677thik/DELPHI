import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import type { Persona } from '../src/api/phone';
import { check, EMPTY_FORM, tidy } from '../src/phone/beneficiary';
import { problem, setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

/** Adding a beneficiary on the mock phone (#578, docs/18 §2a). */

const persona = (key: string, name: string): Persona => ({
  customer_id: `c-${key}`,
  persona_key: key.toUpperCase(),
  name,
  language: 'en',
  vulnerable: false,
  accounts: [{ id: `a-${key}`, label: 'Savings', vpa: `${key}@dlph`, balance_paise: 1_00_000_00 }],
  payees: [
    {
      account_id: `a-${key}-shop`,
      label: 'Shop',
      vpa: 'shop@dlph',
      added_at: '2026-01-01T00:00:00Z',
    },
  ],
  devices: [
    { id: `d-${key}`, label: 'Phone', os: 'ANDROID', first_seen_at: '2023-01-01T00:00:00Z' },
  ],
});

interface Sent {
  payment: Record<string, unknown> & { telemetry: Record<string, unknown> };
}

/** Free play as Arjun, on "Add beneficiary"; `sent` fills with each payment (refused, 422). */
async function openForm(personas = [persona('arjun', 'Arjun'), persona('kamala', 'Kamala')]) {
  setMockSession('investigator');
  const sent: Sent[] = [];
  server.use(
    http.get('/api/v1/phone/personas', () => HttpResponse.json(personas)),
    http.post('/api/v1/guardian/sessions', async ({ request }) => {
      sent.push((await request.json()) as Sent);
      return problem(
        422,
        'Validation failed',
        'VALIDATION_FAILED',
        'No account has this VPA.',
        request.url,
      );
    }),
  );
  const { user } = renderApp('/phone');
  const phone = within(await screen.findByRole('region', { name: 'Customer’s phone' }));
  await user.type(phone.getByLabelText('Amount'), '500');
  await user.click(phone.getByRole('button', { name: 'Add beneficiary' }));
  const pay = async () => {
    await user.click(phone.getByRole('button', { name: /^Pay ₹/ }));
    await phone.findByRole('alert');
    return sent.at(-1)?.payment;
  };
  const add = () => user.click(phone.getByRole('button', { name: 'Add beneficiary' }));
  return { user, phone, add, pay };
}

describe('adding a beneficiary', () => {
  it('adds a typed UPI ID under the customer’s name for it, and pays it', async () => {
    const { user, phone, add, pay } = await openForm();
    expect(phone.getByLabelText('Beneficiary name')).toHaveFocus();
    await user.type(phone.getByLabelText('Beneficiary name'), 'Ravi');
    await user.type(phone.getByLabelText('UPI ID', { selector: 'input' }), 'Ravi@dlph');
    await add();

    expect(phone.getByRole('radio', { name: /Ravi/ })).toBeChecked();
    expect(phone.getByText('ravi@dlph')).toBeVisible();
    expect(phone.getByLabelText('Amount')).toHaveValue('500');
    const payment = await pay();
    expect(payment).toMatchObject({
      new_payee: { vpa: 'ravi@dlph' },
      channel: 'UPI_PUSH',
      telemetry: { paste_on_account_field: false },
    });
    expect(payment).not.toHaveProperty('payee_account_id');
  });

  it('reports a pasted UPI ID, for that beneficiary only', async () => {
    const { user, phone, add, pay } = await openForm();
    await user.type(phone.getByLabelText('Beneficiary name'), 'Officer');
    await user.click(phone.getByLabelText('UPI ID', { selector: 'input' }));
    await user.paste(' officer@xbk2 ');
    await add();
    expect(await pay()).toMatchObject({
      new_payee: { vpa: 'officer@xbk2' },
      telemetry: { paste_on_account_field: true, max_field_dwell_s: 6 },
    });

    await user.click(phone.getByRole('radio', { name: /Shop/ }));
    expect(await pay()).toMatchObject({
      payee_account_id: 'a-arjun-shop',
      telemetry: { paste_on_account_field: false },
    });
  });

  it('forgets a paste once the field is emptied and typed, and ignores a pasted name', async () => {
    const { user, phone, add, pay } = await openForm();
    await user.click(phone.getByLabelText('Beneficiary name'));
    await user.paste('Ravi');
    const upi = phone.getByLabelText('UPI ID', { selector: 'input' });
    await user.click(upi);
    await user.paste('wrong@dlph');
    await user.clear(upi);
    await user.type(upi, 'ravi@dlph');
    await add();
    expect(await pay()).toMatchObject({ telemetry: { paste_on_account_field: false } });
  });

  it('forgets a paste once the whole value is typed over', async () => {
    const { user, phone, add, pay } = await openForm();
    await user.type(phone.getByLabelText('Beneficiary name'), 'Ravi');
    const upi = phone.getByLabelText<HTMLInputElement>('UPI ID', { selector: 'input' });
    await user.click(upi);
    await user.paste('wrong@dlph');
    await user.type(upi, 'ravi@dlph', {
      initialSelectionStart: 0,
      initialSelectionEnd: upi.value.length,
    });
    expect(upi).toHaveValue('ravi@dlph');
    await add();
    expect(await pay()).toMatchObject({
      new_payee: { vpa: 'ravi@dlph' },
      telemetry: { paste_on_account_field: false },
    });
  });

  it('keeps a paste that is typed after, or that replaces what was typed', async () => {
    const { user, phone, add, pay } = await openForm();
    await user.type(phone.getByLabelText('Beneficiary name'), 'Ravi');
    const upi = phone.getByLabelText<HTMLInputElement>('UPI ID', { selector: 'input' });
    await user.type(upi, 'x');
    upi.setSelectionRange(0, 1);
    await user.paste('r');
    await user.type(upi, 'avi@dlph');
    expect(upi).toHaveValue('ravi@dlph');
    await add();
    expect(await pay()).toMatchObject({ telemetry: { paste_on_account_field: true } });
  });

  it('adds a bank account, paid to the stand-in, and reports its pasted number', async () => {
    const { user, phone, add, pay } = await openForm();
    await user.type(phone.getByLabelText('Beneficiary name'), 'Landlord');
    await user.click(phone.getByRole('radio', { name: 'Bank account' }));
    expect(phone.getByText(/stand-in demo account/)).toBeVisible();
    await user.type(phone.getByLabelText('Account holder’s name'), 'S Rao');
    await user.click(phone.getByLabelText('Account number'));
    await user.paste('1234 5678 9012');
    await user.type(phone.getByLabelText('Confirm account number'), '123456789013');
    await user.type(phone.getByLabelText('IFSC code'), 'hdfc0001234');
    await add();
    expect(phone.getByText('The account numbers don’t match.')).toBeVisible();
    expect(phone.getByLabelText('Confirm account number')).toHaveFocus();

    await user.type(phone.getByLabelText('Confirm account number'), '{Backspace}2');
    await add();
    expect(phone.getByRole('radio', { name: /Landlord/ })).toBeChecked();
    expect(phone.getByText('A/c ·· 9012, HDFC0001234')).toBeVisible();
    const payment = await pay();
    expect(payment).toMatchObject({
      payee_account_id: 'a-kamala',
      channel: 'IMPS',
      telemetry: { paste_on_account_field: true },
    });
    expect(JSON.stringify(payment)).not.toContain('123456789012');
  });

  it('cancels without adding, and offers no bank account with nobody to stand in', async () => {
    const { user, phone } = await openForm([persona('arjun', 'Arjun')]);
    expect(phone.getByRole('radio', { name: 'Bank account' })).toBeDisabled();
    await user.click(phone.getByRole('button', { name: 'Cancel' }));
    expect(phone.getAllByRole('radio', { name: /shop@dlph/ })).toHaveLength(1);
    expect(phone.getByLabelText('Amount')).toHaveValue('500');
  });

  it('checks each field', () => {
    const taken = { own: ['me@dlph'], saved: ['shop@dlph'] };
    const upi = (upiId: string) => check('UPI', { ...EMPTY_FORM, name: 'A', upiId }, taken).upiId;
    expect(upi('ravi@dlph')).toBeUndefined();
    expect(upi('ravi')).toMatch(/like name@bank/);
    expect(upi('me@dlph')).toMatch(/your own/);
    expect(upi('shop@dlph')).toMatch(/already/);
    expect(Object.keys(check('UPI', EMPTY_FORM, taken))).toEqual(['name', 'upiId']);
    expect(Object.keys(check('BANK', EMPTY_FORM, taken))).toEqual([
      'name',
      'holder',
      'accountNumber',
      'ifsc',
    ]);
    const bank = {
      ...EMPTY_FORM,
      name: 'A',
      holder: 'A',
      accountNumber: '123456789',
      confirmNumber: '123456789',
    };
    expect(check('BANK', { ...bank, ifsc: 'HDFC0001234' }, taken)).toEqual({});
    expect(check('BANK', { ...bank, ifsc: 'HDFC1001234' }, taken)).toHaveProperty('ifsc');
    expect(tidy('ifsc', 'hdfc 0001234')).toBe('HDFC0001234');
  });
});
