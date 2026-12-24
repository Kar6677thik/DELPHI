import { type KeyboardEvent, type ReactNode, useEffect, useRef, useState } from 'react';

import { type Call, CALLERS, type CallerKind, type PhoneSystem } from './phoneSystem';

/**
 * The handset's own screens (docs/18 §2a, #575): the floating button, the incoming and active
 * call, Quick Settings, the screen-sharing request, notifications and the status bar's
 * indicators. `PhoneFrame` lays them over the bank app, which stays mounted underneath, so a
 * half-filled payment survives a call.
 */

const CALLER_KINDS = Object.keys(CALLERS) as CallerKind[];

function PhoneGlyph({ className }: { className: string }) {
  return (
    <svg viewBox="0 0 24 24" className={className} aria-hidden="true">
      <path
        d="M6.6 10.8a15 15 0 0 0 6.6 6.6l2.2-2.2a1 1 0 0 1 1-.25 11.4 11.4 0 0 0 3.6.57 1 1 0 0 1 1 1V20a1 1 0 0 1-1 1A17 17 0 0 1 3 4a1 1 0 0 1 1-1h3.5a1 1 0 0 1 1 1c0 1.25.2 2.45.57 3.57a1 1 0 0 1-.25 1z"
        fill="currentColor"
      />
    </svg>
  );
}

function ShareGlyph({ className }: { className: string }) {
  return (
    <svg
      viewBox="0 0 24 24"
      className={className}
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <rect x="2.5" y="4" width="19" height="13" rx="2.5" />
      <path d="M12 14V8M9.2 10.6 12 7.8l2.8 2.8M8.5 20.5h7" />
    </svg>
  );
}

function MuteGlyph() {
  return (
    <svg
      viewBox="0 0 24 24"
      className="size-6"
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
    >
      <rect x="9" y="3" width="6" height="11" rx="3" />
      <path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3M4 3l16 18" />
    </svg>
  );
}

function SpeakerGlyph() {
  return (
    <svg
      viewBox="0 0 24 24"
      className="size-6"
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M4 9.5v5h3.5L12 18.5v-13L7.5 9.5zM15.5 9a4 4 0 0 1 0 6M18.3 6.5a8 8 0 0 1 0 11" />
    </svg>
  );
}

/** The call's length so far, m:ss. The timer stops with the call, or when its screen goes. */
function CallTimer({ startedAt }: { startedAt: number }) {
  const [now, setNow] = useState(startedAt);
  useEffect(() => {
    const tick = () => {
      setNow(Date.now());
    };
    const first = setTimeout(tick, 0); // a call reopened mid-way shows its length at once
    const timer = setInterval(tick, 1_000);
    return () => {
      clearTimeout(first);
      clearInterval(timer);
    };
  }, [startedAt]);
  const seconds = Math.max(0, Math.floor((now - startedAt) / 1000));
  return (
    <span className="figure">
      {String(Math.floor(seconds / 60)).padStart(2, '0')}:{String(seconds % 60).padStart(2, '0')}
    </span>
  );
}

/** Moves the focus into a screen while it is in front, and back to where it was after. */
function useFocusWhile(open: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return undefined;
    const before = document.activeElement;
    ref.current?.focus({ preventScroll: true });
    return () => {
      if (before instanceof HTMLElement && before.isConnected)
        before.focus({ preventScroll: true });
    };
  }, [open]);
  return ref;
}

/** Escape closes the sheet in front, not "Phone only" behind it. */
function onEscape(close: () => void) {
  return (event: KeyboardEvent) => {
    if (event.key !== 'Escape') return;
    event.stopPropagation();
    close();
  };
}

/** The floating button: it starts an incoming call, and reopens the one in progress. */
export function AssistiveBall({ state, dispatch }: PhoneSystem) {
  const label = state.call ? 'Return to the call' : 'Simulate an incoming call';
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={() => {
        dispatch({ type: state.call ? 'OPEN_CALL' : 'RING' });
      }}
      className="flex size-9 shrink-0 items-center justify-center rounded-full border border-white/15 bg-[#2a2a2e] shadow-[0_4px_14px_rgba(0,0,0,.55)] transition-transform duration-150 hover:scale-110 active:scale-95"
    >
      <span
        aria-hidden="true"
        className="flex size-6 items-center justify-center rounded-full bg-white/20"
      >
        <span className="size-3.5 rounded-full bg-white/90" />
      </span>
    </button>
  );
}

function CallerCard({ call, status }: { call: Call; status: ReactNode }) {
  const caller = CALLERS[call.caller];
  const isRinging = call.startedAt === null;
  return (
    <div
      className={`flex flex-col items-center px-6 pt-10 text-center ${
        isRinging ? '' : 'animate-[phone-screen-in_.28s_ease-out]'
      }`}
    >
      <p className="text-[14px] text-white/70">{status}</p>
      <div className="relative mt-7 flex size-24 items-center justify-center">
        {isRinging && (
          <span
            aria-hidden="true"
            className="absolute inset-0 rounded-full bg-white/15 motion-safe:animate-[call-ring_1.6s_ease-out_infinite]"
          />
        )}
        <span
          aria-hidden="true"
          className="relative flex size-24 items-center justify-center rounded-full bg-[#2a2a2e] text-[34px] font-semibold"
        >
          {call.caller === 'CONTACT' ? caller.name.slice(0, 1) : '?'}
        </span>
      </div>
      <h2 className="mt-6 text-[26px] font-semibold tracking-tight">{caller.name}</h2>
      <p className="figure mt-1.5 text-[15px] text-white/80">{caller.number}</p>
      <p className="mt-1.5 text-[13px] text-white/60">{caller.note}</p>
    </div>
  );
}

function RoundButton({
  label,
  tone,
  pressed,
  onClick,
  children,
}: {
  label: string;
  tone: string;
  pressed?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      aria-pressed={pressed}
      onClick={onClick}
      className="group flex w-20 flex-col items-center gap-2 text-[13px] text-white/80"
    >
      <span
        className={`flex size-16 items-center justify-center rounded-full transition-[transform,background-color] duration-150 group-hover:brightness-110 group-active:scale-95 ${tone}`}
      >
        {children}
      </span>
      {label}
    </button>
  );
}

const ANSWER = 'bg-positive text-[#0e0e10]';
const HANG_UP = 'bg-negative text-white';

/** Rings over the bank app until the customer accepts or declines; never answers by itself. */
export function IncomingCall({ call, dispatch }: { call: Call } & Pick<PhoneSystem, 'dispatch'>) {
  const ref = useFocusWhile(true);
  return (
    <div
      ref={ref}
      role="dialog"
      aria-label="Incoming call"
      tabIndex={-1}
      className="absolute inset-0 z-40 flex animate-[phone-call-in_.3s_ease-out] flex-col bg-[#0e0e10] pt-12 outline-none"
    >
      <CallerCard call={call} status="Incoming call" />
      <div className="mt-auto flex justify-between px-10 pb-14">
        <RoundButton
          label="Decline"
          tone={HANG_UP}
          onClick={() => {
            dispatch({ type: 'END_CALL' });
          }}
        >
          <PhoneGlyph className="size-7 rotate-[135deg]" />
        </RoundButton>
        <RoundButton
          label="Accept"
          tone={ANSWER}
          onClick={() => {
            dispatch({ type: 'ACCEPT', at: Date.now() });
          }}
        >
          <PhoneGlyph className="size-7 motion-safe:animate-[call-shake_1.6s_ease-in-out_infinite]" />
        </RoundButton>
      </div>
    </div>
  );
}

/** The call in progress. Leaving it for the bank app keeps it running. */
export function ActiveCall({
  call,
  startedAt,
  app,
  dispatch,
}: { call: Call; startedAt: number; app: string } & Pick<PhoneSystem, 'dispatch'>) {
  const ref = useFocusWhile(true);
  const toggle = (on: boolean) => (on ? 'bg-white text-[#0e0e10]' : 'bg-white/10 text-white');
  return (
    <div
      ref={ref}
      role="dialog"
      aria-label="Call in progress"
      tabIndex={-1}
      className="flex h-full flex-col bg-[#0e0e10] outline-none"
    >
      <CallerCard call={call} status={<CallTimer startedAt={startedAt} />} />
      <div className="mt-auto flex justify-between px-6">
        <RoundButton
          label="Mute"
          pressed={call.muted}
          tone={toggle(call.muted)}
          onClick={() => {
            dispatch({ type: 'TOGGLE_MUTE' });
          }}
        >
          <MuteGlyph />
        </RoundButton>
        <RoundButton
          label="Speaker"
          pressed={call.speaker}
          tone={toggle(call.speaker)}
          onClick={() => {
            dispatch({ type: 'TOGGLE_SPEAKER' });
          }}
        >
          <SpeakerGlyph />
        </RoundButton>
        <RoundButton
          label="End call"
          tone={HANG_UP}
          onClick={() => {
            dispatch({ type: 'END_CALL' });
          }}
        >
          <PhoneGlyph className="size-7 rotate-[135deg]" />
        </RoundButton>
      </div>
      <div className="px-6 pb-7 pt-8">
        <button
          type="button"
          onClick={() => {
            dispatch({ type: 'LEAVE_CALL' });
          }}
          className="h-[52px] w-full rounded-full border border-white/25 text-[16px] font-medium transition-[transform,border-color] duration-100 hover:border-white/60 active:scale-[0.98]"
        >
          Back to {app}
        </button>
      </div>
    </div>
  );
}

/** Pulled down from the top of the phone: screen sharing, and who rings next. */
export function QuickSettings({ state, dispatch }: PhoneSystem) {
  const open = state.sheet === 'SETTINGS';
  const ref = useFocusWhile(open);
  const close = () => {
    dispatch({ type: 'CLOSE_SHEET' });
  };
  return (
    <>
      {open && (
        <div aria-hidden="true" onClick={close} className="absolute inset-0 z-30 bg-black/60" />
      )}
      <div
        ref={ref}
        role="dialog"
        aria-label="Quick Settings"
        tabIndex={-1}
        hidden={!open}
        onKeyDown={onEscape(close)}
        className="phone-sheet absolute inset-x-0 top-0 z-30 rounded-b-[28px] bg-[#1c1c1f] px-5 pb-3 pt-14 outline-none"
      >
        <h2 className="px-1 text-[15px] font-semibold">Quick Settings</h2>
        <button
          type="button"
          aria-pressed={state.screenShared}
          onClick={() => {
            dispatch({ type: state.screenShared ? 'STOP_SHARING' : 'ASK_TO_SHARE' });
          }}
          className={`mt-3 flex w-full items-center gap-3.5 rounded-2xl px-4 py-3.5 text-left transition-colors ${
            state.screenShared
              ? 'bg-warning text-[#0e0e10]'
              : 'bg-white/[.09] text-white hover:bg-white/[.14]'
          }`}
        >
          <ShareGlyph className="size-6 shrink-0" />
          <span>
            <span className="block text-[15px] font-semibold">Screen sharing</span>
            <span className={`block text-[12px] ${state.screenShared ? '' : 'text-white/70'}`}>
              {state.screenShared ? 'On. Tap to stop' : 'Off'}
            </span>
          </span>
        </button>
        <fieldset className="mt-3 rounded-2xl bg-white/[.09] px-4 py-3">
          <legend className="sr-only">Next simulated call</legend>
          <p aria-hidden="true" className="text-[12px] text-white/70">
            Next simulated call
          </p>
          <div className="mt-2 flex gap-1.5">
            {CALLER_KINDS.map((kind) => (
              <label
                key={kind}
                className={`flex h-8 cursor-pointer items-center rounded-full px-3 text-[12px] transition-colors has-focus-visible:outline ${
                  state.nextCaller === kind
                    ? 'bg-white text-[#0e0e10]'
                    : 'text-white/80 hover:text-white'
                }`}
              >
                <input
                  type="radio"
                  name="next-caller"
                  className="sr-only"
                  checked={state.nextCaller === kind}
                  onChange={() => {
                    dispatch({ type: 'CHOOSE_CALLER', caller: kind });
                  }}
                />
                {CALLERS[kind].choice}
              </label>
            ))}
          </div>
        </fieldset>
        <button
          type="button"
          aria-label="Close Quick Settings"
          onClick={close}
          className="mx-auto mt-2 flex h-6 w-24 items-center justify-center"
        >
          <span aria-hidden="true" className="h-[5px] w-10 rounded-full bg-white/40" />
        </button>
      </div>
    </>
  );
}

/** Asks before the screen is shared. Simulated: nothing asks the browser to capture anything. */
export function ShareRequest({ dispatch }: Pick<PhoneSystem, 'dispatch'>) {
  const ref = useFocusWhile(true);
  const cancel = () => {
    dispatch({ type: 'CLOSE_SHEET' });
  };
  return (
    <div className="absolute inset-0 z-30 flex animate-[phone-screen-in_.2s_ease-out] items-center bg-black/60 px-7">
      <div
        ref={ref}
        role="alertdialog"
        aria-labelledby="share-title"
        aria-describedby="share-body"
        tabIndex={-1}
        onKeyDown={onEscape(cancel)}
        className="w-full rounded-[24px] bg-[#2a2a2e] p-5 outline-none"
      >
        <ShareGlyph className="size-7 text-warning" />
        <h2 id="share-title" className="mt-3 text-[19px] font-semibold tracking-tight">
          Start screen sharing?
        </h2>
        <p id="share-body" className="mt-2 text-[14px] leading-[1.45] text-white/75">
          A remote support session is requesting permission to view your screen.
        </p>
        <div className="mt-5 flex gap-2.5">
          <button
            type="button"
            onClick={cancel}
            className="h-11 flex-1 rounded-full border border-white/25 text-[14px] font-medium hover:border-white/60"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => {
              dispatch({ type: 'START_SHARING' });
            }}
            className="h-11 flex-1 rounded-full bg-white text-[14px] font-semibold text-[#0e0e10]"
          >
            Start Sharing
          </button>
        </div>
      </div>
    </div>
  );
}

/** A notification: it arrives, stays `NOTICE_MS`, and leaves its indicator behind. */
export function PhoneNotice({ state }: Pick<PhoneSystem, 'state'>) {
  const { notice } = state;
  if (!notice) return null;
  return (
    <div
      key={notice.id}
      role="status"
      className="pointer-events-none flex animate-[phone-notice_3.1s_ease-out] items-center gap-3 rounded-2xl bg-[#2a2a2e] px-4 py-3 shadow-[0_8px_24px_rgba(0,0,0,.45)]"
    >
      <span className={notice.about === 'CALL' ? 'text-positive' : 'text-warning'}>
        {notice.about === 'CALL' ? (
          <PhoneGlyph className="size-5" />
        ) : (
          <ShareGlyph className="size-5" />
        )}
      </span>
      <span>
        <span className="block text-[14px] font-semibold leading-snug">{notice.title}</span>
        <span className="block text-[12px] text-white/70">{notice.body}</span>
      </span>
    </div>
  );
}

/** The call in the camera island: the green phone and its length, wherever the customer is. */
export function CallIndicator({
  startedAt,
  dispatch,
}: { startedAt: number } & Pick<PhoneSystem, 'dispatch'>) {
  return (
    <button
      type="button"
      onClick={() => {
        dispatch({ type: 'OPEN_CALL' });
      }}
      className="absolute left-1/2 top-2.5 flex h-[30px] w-[120px] -translate-x-1/2 animate-[phone-screen-in_.28s_ease-out] items-center justify-between rounded-full bg-black px-3 text-[12px] text-positive transition-transform hover:scale-105"
    >
      <span className="sr-only">Call in progress, </span>
      <PhoneGlyph className="size-4 motion-safe:animate-[call-pulse_2s_ease-in-out_infinite]" />
      <CallTimer startedAt={startedAt} />
    </button>
  );
}

/** The shared screen in the status bar; it opens Quick Settings, where it can be stopped. */
export function ShareIndicator({ dispatch }: Pick<PhoneSystem, 'dispatch'>) {
  return (
    <button
      type="button"
      aria-label="Screen sharing active"
      title="Screen sharing active"
      onClick={() => {
        dispatch({ type: 'OPEN_SETTINGS' });
      }}
      className="flex size-6 animate-[phone-screen-in_.28s_ease-out] items-center justify-center rounded-full bg-warning text-[#0e0e10]"
    >
      <ShareGlyph className="size-4" />
    </button>
  );
}
