import type { PaidTo } from '../api/phone';

/*
 * A beneficiary the customer adds on the phone (#578, docs/18 §2a). It lives on the phone only:
 * the API saves no payee. A UPI ID goes to the API as `new_payee`, which the bank resolves. The
 * demo bank stores no account numbers or IFSC codes, so a bank account is paid to a stand-in
 * account, and the form says so.
 */
export type Method = 'UPI' | 'BANK';

export interface Beneficiary {
  id: string;
  /** What the customer calls them: the name shown in "Pay to". */
  name: string;
  /** The line under the name: the UPI ID, or the end of the account number and the IFSC. */
  detail: string;
  method: Method;
  paidTo: PaidTo;
  /** The UPI ID or the account number was pasted, not typed (docs/08 §5). */
  pasted: boolean;
}

export interface BeneficiaryForm {
  name: string;
  upiId: string;
  holder: string;
  accountNumber: string;
  confirmNumber: string;
  ifsc: string;
}

export type Field = keyof BeneficiaryForm;
export type FormErrors = Partial<Record<Field, string>>;

export const EMPTY_FORM: BeneficiaryForm = {
  name: '',
  upiId: '',
  holder: '',
  accountNumber: '',
  confirmNumber: '',
  ifsc: '',
};

/** The API's bound on a VPA (docs/19 §4, `MAX_TEXT`). */
export const MAX_UPI_ID = 64;
export const MAX_NAME = 40;
const UPI_ID = /^[a-z0-9._-]{2,}@[a-z][a-z0-9]+$/;
const ACCOUNT_NUMBER = /^\d{9,18}$/; // Indian bank account numbers are 9 to 18 digits long
const IFSC = /^[A-Z]{4}0[A-Z0-9]{6}$/; // the bank's 4 letters, a zero, the branch's 6 characters

/** As the field keeps it: what a customer may type or paste with spaces or in the other case. */
export function tidy(field: Field, value: string): string {
  switch (field) {
    case 'name':
    case 'holder':
      return value.slice(0, MAX_NAME);
    case 'upiId':
      return value.replace(/\s/g, '').toLowerCase().slice(0, MAX_UPI_ID);
    case 'accountNumber':
    case 'confirmNumber':
      return value.replace(/\D/g, '').slice(0, 18);
    case 'ifsc':
      return value.replace(/\s/g, '').toUpperCase().slice(0, 11);
  }
}

/** What stops the beneficiary being added, by field. `taken` are UPI IDs it cannot be. */
export function check(
  method: Method,
  form: BeneficiaryForm,
  taken: { own: readonly string[]; saved: readonly string[] },
): FormErrors {
  const errors: FormErrors = {};
  if (!form.name.trim()) errors.name = 'Enter their name.';
  if (method === 'UPI') {
    if (!UPI_ID.test(form.upiId)) errors.upiId = 'Enter a UPI ID, like name@bank.';
    else if (taken.own.includes(form.upiId)) errors.upiId = 'This is your own UPI ID.';
    else if (taken.saved.includes(form.upiId)) errors.upiId = 'You already have this UPI ID.';
    return errors;
  }
  if (!form.holder.trim()) errors.holder = 'Enter the name on the account.';
  if (!ACCOUNT_NUMBER.test(form.accountNumber)) {
    errors.accountNumber = 'Enter 9 to 18 digits.';
  } else if (form.confirmNumber !== form.accountNumber) {
    errors.confirmNumber = 'The account numbers don’t match.';
  }
  if (!IFSC.test(form.ifsc)) errors.ifsc = 'Enter 11 characters, like HDFC0001234.';
  return errors;
}

/** The end of an account number, as a bank app shows it. */
export function maskedAccount(accountNumber: string, ifsc: string): string {
  return `A/c ·· ${accountNumber.slice(-4)}, ${ifsc}`;
}
