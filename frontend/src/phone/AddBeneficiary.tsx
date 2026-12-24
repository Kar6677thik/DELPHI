import { useEffect, useId, useRef, useState } from 'react';

import {
  type Beneficiary,
  type BeneficiaryForm,
  check,
  EMPTY_FORM,
  type Field,
  type FormErrors,
  maskedAccount,
  type Method,
  tidy,
} from './beneficiary';

const METHODS: readonly { value: Method; label: string }[] = [
  { value: 'UPI', label: 'UPI ID' },
  { value: 'BANK', label: 'Bank account' },
];
const FIELDS: Readonly<Record<Method, readonly Field[]>> = {
  UPI: ['name', 'upiId'],
  BANK: ['name', 'holder', 'accountNumber', 'confirmNumber', 'ifsc'],
};
/** The fields that say where the money goes: pasting one is the SDK's `paste_on_account_field`. */
const ACCOUNT_FIELDS: Readonly<Record<Method, readonly Field[]>> = {
  UPI: ['upiId'],
  BANK: ['accountNumber', 'confirmNumber'],
};

/**
 * True for the first character typed over a full selection, which leaves nothing of the old
 * value. Phone keyboards may send it as a composition.
 */
function startsOver(event: Event, value: string): boolean {
  return (
    event instanceof InputEvent &&
    (event.inputType === 'insertText' || event.inputType === 'insertCompositionText') &&
    value.length === 1 &&
    event.data === value
  );
}

/**
 * "Add beneficiary" in the bank app (#578): their name, then a UPI ID or a bank account. It
 * notices by itself whether the UPI ID or the account number was pasted.
 */
export function AddBeneficiary({
  ownUpiIds,
  savedUpiIds,
  standInAccountId,
  onAdd,
  onCancel,
}: {
  ownUpiIds: readonly string[];
  savedUpiIds: readonly string[];
  /** Where a bank-account beneficiary is paid; `null` when the demo has no account to use. */
  standInAccountId: string | null;
  onAdd: (beneficiary: Beneficiary) => void;
  onCancel: () => void;
}) {
  const [method, setMethod] = useState<Method>('UPI');
  const [form, setForm] = useState<BeneficiaryForm>(EMPTY_FORM);
  const [errors, setErrors] = useState<FormErrors>({});
  const [pasted, setPasted] = useState<ReadonlySet<Field>>(new Set());
  const formRef = useRef<HTMLFormElement>(null);
  useEffect(() => {
    formRef.current
      ?.querySelector<HTMLInputElement>('[name="name"]')
      ?.focus({ preventScroll: true });
  }, []);

  const change = (field: Field, raw: string, event: Event) => {
    const value = tidy(field, raw);
    setForm((f) => ({ ...f, [field]: value }));
    setErrors((e) => ({ ...e, [field]: undefined }));
    // Emptied or typed over: nothing pasted is left in the field.
    if (value === '' || startsOver(event, raw)) {
      setPasted((p) => new Set([...p].filter((f) => f !== field)));
    }
  };
  const markPasted = (field: Field) => {
    setPasted((p) => new Set(p).add(field));
  };

  const submit = () => {
    const found = check(method, form, { own: ownUpiIds, saved: savedUpiIds });
    setErrors(found);
    const first = FIELDS[method].find((f) => found[f]);
    if (first) {
      formRef.current?.querySelector<HTMLInputElement>(`[name="${first}"]`)?.focus();
      return;
    }
    if (method === 'BANK' && standInAccountId === null) return;
    onAdd({
      id: crypto.randomUUID(),
      name: form.name.trim(),
      method,
      detail: method === 'UPI' ? form.upiId : maskedAccount(form.accountNumber, form.ifsc),
      paidTo:
        method === 'BANK' && standInAccountId !== null
          ? { payee_account_id: standInAccountId }
          : { new_payee: { vpa: form.upiId } },
      pasted: ACCOUNT_FIELDS[method].some((f) => pasted.has(f)),
    });
  };

  const field = (name: Field, label: string, extra?: React.ComponentProps<'input'>) => (
    <TextField
      {...extra}
      name={name}
      label={label}
      value={form[name]}
      error={errors[name]}
      onChange={(e) => {
        change(name, e.target.value, e.nativeEvent);
      }}
      onPaste={() => {
        markPasted(name);
      }}
      onDrop={() => {
        markPasted(name);
      }}
    />
  );

  return (
    <form
      ref={formRef}
      noValidate
      aria-label="Add beneficiary"
      className="flex h-full flex-col"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <div className="flex items-center justify-between">
        <h2 className="text-[17px] font-semibold">Add beneficiary</h2>
        <button
          type="button"
          onClick={onCancel}
          className="h-8 rounded-full px-2 text-[13px] text-white/70 hover:text-white"
        >
          Cancel
        </button>
      </div>
      <div className="-mx-1 mt-2 min-h-0 flex-1 space-y-3 overflow-y-auto px-1 pb-3">
        {field('name', 'Beneficiary name')}
        <div role="radiogroup" aria-label="Pay them by" className="flex gap-1.5">
          {METHODS.map((m) => (
            <button
              key={m.value}
              type="button"
              role="radio"
              aria-checked={method === m.value}
              disabled={m.value === 'BANK' && standInAccountId === null}
              onClick={() => {
                setMethod(m.value);
                setErrors({});
              }}
              className={`h-8 rounded-full px-3 text-[12px] transition-colors disabled:opacity-40 ${
                method === m.value
                  ? 'bg-white text-[#0e0e10]'
                  : 'bg-white/[.06] text-white/70 hover:text-white'
              }`}
            >
              {m.label}
            </button>
          ))}
        </div>
        {method === 'UPI' ? (
          field('upiId', 'UPI ID', { placeholder: 'name@bank', inputMode: 'email' })
        ) : (
          <>
            {field('holder', 'Account holder’s name')}
            {field('accountNumber', 'Account number', { inputMode: 'numeric' })}
            {field('confirmNumber', 'Confirm account number', { inputMode: 'numeric' })}
            {field('ifsc', 'IFSC code', { placeholder: 'HDFC0001234' })}
            <p className="text-[12px] text-white/60">
              Demo bank: payments to this beneficiary go to a stand-in demo account.
            </p>
          </>
        )}
      </div>
      <button
        type="submit"
        className="h-[48px] w-full shrink-0 rounded-full bg-white text-[15px] font-semibold text-[#0e0e10] transition-transform duration-100 active:scale-[0.98]"
      >
        Add beneficiary
      </button>
    </form>
  );
}

function TextField({
  label,
  error,
  ...input
}: React.ComponentProps<'input'> & { label: string; error?: string }) {
  const id = useId();
  return (
    <div>
      <label htmlFor={id} className="block text-[12px] text-white/70">
        {label}
      </label>
      <input
        {...input}
        id={id}
        autoComplete="off"
        spellCheck={false}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${id}-error` : undefined}
        className="mt-0.5 w-full border-b border-white/25 bg-transparent py-1 text-[16px] outline-none placeholder:text-white/30 focus:border-white aria-invalid:border-[#f08a9b]"
      />
      {error && (
        <p id={`${id}-error`} className="mt-1 text-[12px] text-[#f08a9b]">
          {error}
        </p>
      )}
    </div>
  );
}
