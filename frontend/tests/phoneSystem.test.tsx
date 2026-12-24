import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { CALM } from '../src/api/phone';
import { PhoneFrame } from '../src/phone/PhoneFrame';
import {
  CALLERS,
  callSituation,
  NOTICE_MS,
  phoneReducer,
  type PhoneState,
  QUIET,
  usePhoneSystem,
} from '../src/phone/phoneSystem';

/** The handset's own call and shared screen (docs/18 §2a, #575). */

const RINGING = phoneReducer(QUIET, { type: 'RING' });
const ON_CALL = phoneReducer(RINGING, { type: 'ACCEPT', at: 1_000 });
const SHARING = phoneReducer(QUIET, { type: 'START_SHARING' });

describe('phoneReducer', () => {
  it('never answers a call by itself, and reports it only once it is accepted', () => {
    expect(callSituation(null)).toBe('NONE');
    expect(callSituation(RINGING.call)).toBe('NONE');
    expect(callSituation(ON_CALL.call)).toBe('UNKNOWN_NUMBER');
    // A second press or a second accept changes nothing.
    expect(phoneReducer(RINGING, { type: 'RING' })).toBe(RINGING);
    expect(phoneReducer(ON_CALL, { type: 'RING' })).toBe(ON_CALL);
    expect(phoneReducer(ON_CALL, { type: 'ACCEPT', at: 9_000 })).toBe(ON_CALL);
    expect(phoneReducer(QUIET, { type: 'ACCEPT', at: 9_000 })).toBe(QUIET);
  });

  it('ends the call and the sharing on their own', () => {
    const both: PhoneState = phoneReducer(ON_CALL, { type: 'START_SHARING' });
    const callOver = phoneReducer(both, { type: 'END_CALL' });
    expect([callOver.call, callOver.screenShared]).toEqual([null, true]);
    const private_ = phoneReducer(both, { type: 'STOP_SHARING' });
    expect([callSituation(private_.call), private_.screenShared]).toEqual([
      'UNKNOWN_NUMBER',
      false,
    ]);
  });

  it('says what happened: declined, ended, shared, stopped', () => {
    const titles = [
      phoneReducer(RINGING, { type: 'END_CALL' }),
      ON_CALL,
      phoneReducer(ON_CALL, { type: 'END_CALL' }),
      SHARING,
      phoneReducer(SHARING, { type: 'STOP_SHARING' }),
    ].map((s) => s.notice?.title);
    expect(titles).toEqual([
      'Call declined',
      'Call connected',
      'Call ended',
      'Screen sharing active',
      'Screen sharing stopped',
    ]);
  });

  it('starts a story’s phone ringing, or already shared, as its telemetry says', () => {
    const story = phoneReducer(SHARING, {
      type: 'START_FROM',
      situation: { ...CALM, call: 'CONTACT', screenShared: true },
    });
    expect(story).toMatchObject({ call: { caller: 'CONTACT', startedAt: null }, notice: null });
    expect(story.screenShared).toBe(true);
    expect(phoneReducer(ON_CALL, { type: 'START_FROM', situation: CALM })).toEqual(QUIET);
  });

  it('keeps Quick Settings closed while a call rings', () => {
    expect(phoneReducer(RINGING, { type: 'OPEN_SETTINGS' })).toBe(RINGING);
  });

  it('uses numbers no Indian mobile subscriber can have', () => {
    for (const { number } of Object.values(CALLERS)) {
      expect(number).toMatch(/^\+91 [0-5]\d{4} \d{5}$/);
    }
  });
});

function Handset() {
  const system = usePhoneSystem();
  const [amount, setAmount] = useState('');
  return (
    <PhoneFrame clock="18:10" system={system}>
      <input
        aria-label="Amount"
        value={amount}
        onChange={(e) => {
          setAmount(e.target.value);
        }}
      />
    </PhoneFrame>
  );
}

const press = (name: string | RegExp) => {
  fireEvent.click(screen.getByRole('button', { name }));
};

describe('the handset', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('keeps the call’s timer running over the bank app, and clears it with the call', () => {
    const view = render(<Handset />);
    const idle = vi.getTimerCount();
    press('Simulate an incoming call');
    press('Accept');
    const call = screen.getByRole('dialog', { name: 'Call in progress' });
    act(() => {
      vi.advanceTimersByTime(65_000);
    });
    expect(call).toHaveTextContent('01:05');
    press('Mute');
    expect(screen.getByRole('button', { name: 'Mute' })).toHaveAttribute('aria-pressed', 'true');
    press('Speaker');
    expect(screen.getByRole('button', { name: 'Speaker' })).toHaveAttribute('aria-pressed', 'true');

    press('Back to DemoBank');
    expect(screen.queryByRole('dialog', { name: 'Call in progress' })).toBeNull();
    act(() => {
      vi.advanceTimersByTime(10_000);
    });
    press(/^Call in progress,\s*01:15/); // the status bar's indicator reopens it
    expect(screen.getByRole('button', { name: 'Mute' })).toHaveAttribute('aria-pressed', 'true');
    press('End call');
    act(() => {
      vi.advanceTimersByTime(NOTICE_MS);
    });
    expect(screen.queryByText(/Call in progress/)).toBeNull();
    expect(vi.getTimerCount()).toBe(idle);

    press('Simulate an incoming call');
    press('Accept');
    view.unmount();
    // React's own one-off callbacks run out; a timer left behind would start again.
    vi.runOnlyPendingTimers();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('puts the bank app out of reach under a call, and back in reach after it', () => {
    render(<Handset />);
    const covered = () => screen.getByLabelText('Amount').closest('[inert]') !== null;
    expect(covered()).toBe(false);
    press('Simulate an incoming call');
    expect(screen.getByRole('dialog', { name: 'Incoming call' })).toHaveFocus();
    expect(covered()).toBe(true);
    press('Accept');
    expect(covered()).toBe(true);
    press('Back to DemoBank');
    expect(covered()).toBe(false);
  });

  it('asks before sharing the screen, shows it, and stops it from Quick Settings', () => {
    render(<Handset />);
    press('Open Quick Settings');
    press(/Screen sharing/);
    const ask = screen.getByRole('alertdialog', { name: 'Start screen sharing?' });
    fireEvent.click(within(ask).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('button', { name: 'Screen sharing active' })).toBeNull();

    press('Open Quick Settings');
    press(/Screen sharing/);
    press('Start Sharing');
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(screen.getByRole('status')).toHaveTextContent('Screen sharing active');
    act(() => {
      vi.advanceTimersByTime(NOTICE_MS);
    });
    expect(screen.queryByRole('status')).toBeNull(); // the indicator stays
    press('Screen sharing active');
    press(/Screen sharing\s*On/);
    expect(screen.getByRole('status')).toHaveTextContent('Screen sharing stopped');
    expect(screen.queryByRole('button', { name: 'Screen sharing active' })).toBeNull();
  });

  it('opens Quick Settings with a swipe down from the status bar only', () => {
    render(<Handset />);
    const phone = screen.getByRole('region', { name: 'Customer’s phone' });
    const drag = (from: Element, y: number, to: number) => {
      fireEvent.pointerDown(from, { clientY: y });
      fireEvent.pointerMove(phone, { clientY: to });
      fireEvent.pointerUp(phone);
    };
    drag(screen.getByLabelText('Amount'), 300, 400);
    drag(screen.getByText('18:10'), 10, 20);
    expect(screen.queryByRole('dialog', { name: 'Quick Settings' })).toBeNull();
    drag(screen.getByText('18:10'), 10, 60);
    expect(screen.getByRole('dialog', { name: 'Quick Settings' })).toBeVisible();
  });
});
