import { type Dispatch, useEffect, useReducer } from 'react';

import type { CallSituation, Situation } from '../api/phone';

/**
 * What the handset itself is doing, apart from the bank app: a call and a shared screen
 * (docs/18 §2a, #575). Both are simulated. They run on their own: neither ends the other, and
 * both outlast the bank app's screens. The payment's telemetry is read from here, so what the
 * audience sees on the phone is what DELPHI is told.
 */
export type CallerKind = Exclude<CallSituation, 'NONE'>;

/**
 * Who rings. The numbers are nobody's: a real Indian mobile number starts with 6 to 9.
 */
export const CALLERS: Readonly<
  Record<CallerKind, { name: string; number: string; note: string; choice: string }>
> = {
  UNKNOWN_NUMBER: {
    name: 'Unknown Caller',
    number: '+91 10984 53217',
    note: 'Not in your contacts',
    choice: 'Unknown number',
  },
  CONTACT: {
    name: 'Anita',
    number: '+91 10456 20981',
    note: 'In your contacts',
    choice: 'Saved contact',
  },
};

export interface Call {
  caller: CallerKind;
  /** When it was accepted (ms since the epoch); `null` while it rings. */
  startedAt: number | null;
  muted: boolean;
  speaker: boolean;
}

export interface Notice {
  id: number;
  about: 'CALL' | 'SCREEN';
  title: string;
  body: string;
}

export interface PhoneState {
  call: Call | null;
  /** The call's own screen is in front of the bank app. */
  callOpen: boolean;
  screenShared: boolean;
  sheet: 'SETTINGS' | 'SHARE_REQUEST' | null;
  /** Who rings when the floating button is pressed. */
  nextCaller: CallerKind;
  notice: Notice | null;
}

export type PhoneAction =
  | { type: 'RING' }
  | { type: 'ACCEPT'; at: number }
  | { type: 'END_CALL' }
  | { type: 'OPEN_CALL' }
  | { type: 'LEAVE_CALL' }
  | { type: 'TOGGLE_MUTE' }
  | { type: 'TOGGLE_SPEAKER' }
  | { type: 'OPEN_SETTINGS' }
  | { type: 'CLOSE_SHEET' }
  | { type: 'ASK_TO_SHARE' }
  | { type: 'START_SHARING' }
  | { type: 'STOP_SHARING' }
  | { type: 'CHOOSE_CALLER'; caller: CallerKind }
  | { type: 'DISMISS_NOTICE'; id: number }
  /** Another customer's phone, or a story's: its call rings, so the presenter answers it. */
  | { type: 'START_FROM'; situation: Situation };

export const QUIET: PhoneState = {
  call: null,
  callOpen: false,
  screenShared: false,
  sheet: null,
  nextCaller: 'UNKNOWN_NUMBER',
  notice: null,
};

function ringing(caller: CallerKind): Call {
  return { caller, startedAt: null, muted: false, speaker: false };
}

function notify(state: PhoneState, notice: Omit<Notice, 'id'>): Notice {
  return { id: (state.notice?.id ?? 0) + 1, ...notice };
}

export function phoneReducer(state: PhoneState, action: PhoneAction): PhoneState {
  const { call } = state;
  switch (action.type) {
    case 'RING':
      return call ? state : { ...state, call: ringing(state.nextCaller), sheet: null };
    case 'ACCEPT':
      if (call?.startedAt !== null) return state;
      return {
        ...state,
        call: { ...call, startedAt: action.at },
        callOpen: true,
        notice: notify(state, {
          about: 'CALL',
          title: 'Call connected',
          body: CALLERS[call.caller].name,
        }),
      };
    case 'END_CALL': {
      if (!call) return state;
      const quiet = { ...state, call: null, callOpen: false };
      return {
        ...quiet,
        notice: notify(state, {
          about: 'CALL',
          title: call.startedAt === null ? 'Call declined' : 'Call ended',
          body: CALLERS[call.caller].name,
        }),
      };
    }
    case 'OPEN_CALL':
      return call?.startedAt == null ? state : { ...state, callOpen: true, sheet: null };
    case 'LEAVE_CALL':
      return { ...state, callOpen: false };
    case 'TOGGLE_MUTE':
      return call ? { ...state, call: { ...call, muted: !call.muted } } : state;
    case 'TOGGLE_SPEAKER':
      return call ? { ...state, call: { ...call, speaker: !call.speaker } } : state;
    case 'OPEN_SETTINGS':
      // A ringing call covers the phone until it is answered or declined.
      return call?.startedAt === null ? state : { ...state, sheet: 'SETTINGS' };
    case 'CLOSE_SHEET':
      return { ...state, sheet: null };
    case 'ASK_TO_SHARE':
      return state.screenShared ? state : { ...state, sheet: 'SHARE_REQUEST' };
    case 'START_SHARING':
      return {
        ...state,
        screenShared: true,
        sheet: null,
        notice: notify(state, {
          about: 'SCREEN',
          title: 'Screen sharing active',
          body: 'Others can see everything on your screen.',
        }),
      };
    case 'STOP_SHARING':
      if (!state.screenShared) return state;
      return {
        ...state,
        screenShared: false,
        sheet: null,
        notice: notify(state, {
          about: 'SCREEN',
          title: 'Screen sharing stopped',
          body: 'Your screen is private again.',
        }),
      };
    case 'CHOOSE_CALLER':
      return { ...state, nextCaller: action.caller };
    case 'DISMISS_NOTICE':
      return state.notice?.id === action.id ? { ...state, notice: null } : state;
    case 'START_FROM': {
      const { call: who, screenShared } = action.situation;
      return { ...QUIET, call: who === 'NONE' ? null : ringing(who), screenShared };
    }
  }
}

/** The call the bank app's SDK would report: one that rings has not been answered. */
export function callSituation(call: Call | null): CallSituation {
  return call?.startedAt == null ? 'NONE' : call.caller;
}

/** How long a notification stays before only its status-bar indicator is left. */
export const NOTICE_MS = 3_000;

export interface PhoneSystem {
  state: PhoneState;
  dispatch: Dispatch<PhoneAction>;
}

export function usePhoneSystem(): PhoneSystem {
  const [state, dispatch] = useReducer(phoneReducer, QUIET);
  const noticeId = state.notice?.id;
  useEffect(() => {
    if (noticeId === undefined) return undefined;
    const timer = setTimeout(() => {
      dispatch({ type: 'DISMISS_NOTICE', id: noticeId });
    }, NOTICE_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [noticeId]);
  return { state, dispatch };
}
