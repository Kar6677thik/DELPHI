import { type PointerEvent, type ReactNode, useRef } from 'react';

import type { PhoneSystem } from './phoneSystem';
import {
  ActiveCall,
  AssistiveBall,
  CallIndicator,
  IncomingCall,
  PhoneNotice,
  QuickSettings,
  ShareIndicator,
  ShareRequest,
} from './PhoneSystemUi';

/** How far down from the status bar a drag goes before it opens Quick Settings. */
const SWIPE_PX = 24;

/** Out of reach of the pointer, the keyboard and assistive tech (React 18 has no `inert` prop). */
const inertWhen = (covered: boolean) => (covered ? { inert: '' } : {});

/**
 * The customer's phone, drawn: a 390×844 handset at the demo's scale, with the status bar, the
 * camera island and the side keys, so the projector shows a phone rather than a box. `sms` drops
 * the mock SMS in from the top, as the OTP probe's code arrives (docs/08 §4). With a `system` the
 * handset also takes calls and shares its screen (docs/18 §2a); the Theatre's phone has none.
 */
export function PhoneFrame({
  children,
  sms,
  clock,
  app = 'DemoBank',
  system,
}: {
  children: ReactNode;
  sms?: string | null;
  /** The status-bar time (HH:MM), so screenshots and tests are stable. */
  clock: string;
  app?: string;
  system?: PhoneSystem;
}) {
  const state = system?.state;
  const call = state?.call ?? null;
  const startedAt = call?.startedAt ?? null;
  const ringing = call !== null && startedAt === null;
  const callOpen = startedAt !== null && state?.callOpen === true;
  const sheet = state?.sheet ?? null;

  // Swiping down from the status bar opens Quick Settings, as on a real phone.
  const swipeFrom = useRef<number | null>(null);
  const endSwipe = () => {
    swipeFrom.current = null;
  };
  const swipe = system && {
    onPointerMove: (event: PointerEvent) => {
      if (swipeFrom.current === null || event.clientY - swipeFrom.current < SWIPE_PX) return;
      endSwipe();
      system.dispatch({ type: 'OPEN_SETTINGS' });
    },
    onPointerUp: endSwipe,
    onPointerLeave: endSwipe,
  };

  return (
    <div className="relative mx-auto w-full max-w-[372px] shrink-0">
      {/* side keys */}
      <span
        aria-hidden="true"
        className="absolute -left-[3px] top-[120px] h-8 w-[3px] rounded-l bg-[#2a2a2e]"
      />
      <span
        aria-hidden="true"
        className="absolute -left-[3px] top-[176px] h-14 w-[3px] rounded-l bg-[#2a2a2e]"
      />
      <span
        aria-hidden="true"
        className="absolute -left-[3px] top-[240px] h-14 w-[3px] rounded-l bg-[#2a2a2e]"
      />
      <span
        aria-hidden="true"
        className="absolute -right-[3px] top-[200px] h-20 w-[3px] rounded-r bg-[#2a2a2e]"
      />
      <div className="rounded-[54px] border border-[#2a2a2e] bg-[#0a0a0b] p-[10px]">
        <div
          role="region"
          aria-label="Customer’s phone"
          {...swipe}
          className="relative flex h-[740px] flex-col overflow-hidden rounded-[44px] bg-[#0e0e10] text-white"
        >
          <div
            {...inertWhen(ringing)}
            onPointerDown={(event) => {
              swipeFrom.current = event.clientY;
            }}
            className="relative z-50 flex h-12 shrink-0 touch-none select-none items-center justify-between px-7 text-[13px] font-semibold"
          >
            <span className="figure">{clock}</span>
            {system && startedAt !== null ? (
              <CallIndicator startedAt={startedAt} dispatch={system.dispatch} />
            ) : (
              <span
                aria-hidden="true"
                className="absolute left-1/2 top-2.5 h-[30px] w-[108px] -translate-x-1/2 rounded-full bg-black"
              />
            )}
            {system ? (
              <span className="-mr-2 flex items-center gap-0.5">
                {system.state.screenShared && <ShareIndicator dispatch={system.dispatch} />}
                <button
                  type="button"
                  aria-label="Open Quick Settings"
                  title="Quick Settings"
                  onClick={() => {
                    system.dispatch({ type: 'OPEN_SETTINGS' });
                  }}
                  className="flex h-7 items-center rounded-full px-2 transition-colors hover:bg-white/10"
                >
                  <SignalAndBattery />
                </button>
              </span>
            ) : (
              <SignalAndBattery />
            )}
          </div>
          <div className="absolute inset-x-3 top-12 z-20 space-y-2">
            {sms && (
              <div
                role="status"
                className="animate-[sms-in_.35s_ease-out] rounded-2xl bg-[#2a2a2e] px-4 py-3"
              >
                <p className="text-[12px] text-white/60">Messages · now</p>
                <p className="mt-0.5 text-[14px] leading-snug">
                  <span className="font-semibold">{app}:</span> {sms} is your one-time code for this
                  payment. Never share it with anyone, not even a bank officer.
                </p>
              </div>
            )}
            {system && <PhoneNotice state={system.state} />}
          </div>
          <div
            {...inertWhen(ringing || callOpen || sheet !== null)}
            className="flex min-h-0 flex-1 flex-col"
          >
            <div
              className={`flex h-11 shrink-0 items-center gap-3 text-[15px] font-semibold tracking-tight ${
                system ? 'px-4' : 'px-6'
              }`}
            >
              {system && <AssistiveBall {...system} />}
              {app}
            </div>
            <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-6 pb-6">{children}</div>
            <span
              aria-hidden="true"
              className="mx-auto mb-2 h-[5px] w-[134px] shrink-0 rounded-full bg-white/80"
            />
          </div>
          {system && (
            <>
              {call && callOpen && (
                <div
                  {...inertWhen(sheet !== null)}
                  className="absolute inset-x-0 bottom-0 top-12 z-10"
                >
                  <ActiveCall
                    call={call}
                    startedAt={startedAt}
                    app={app}
                    dispatch={system.dispatch}
                  />
                </div>
              )}
              <QuickSettings {...system} />
              {sheet === 'SHARE_REQUEST' && <ShareRequest dispatch={system.dispatch} />}
              {ringing && <IncomingCall call={call} dispatch={system.dispatch} />}
              {system.state.screenShared && (
                <span
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-0 z-50 rounded-[44px] border-2 border-warning/70"
                />
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

function SignalAndBattery() {
  return (
    <span aria-hidden="true" className="flex items-center gap-1.5">
      <svg viewBox="0 0 18 12" className="h-3 w-[18px]">
        <rect x="0" y="8" width="3" height="4" rx="1" fill="currentColor" />
        <rect x="5" y="5" width="3" height="7" rx="1" fill="currentColor" />
        <rect x="10" y="2.5" width="3" height="9.5" rx="1" fill="currentColor" />
        <rect x="15" y="0" width="3" height="12" rx="1" fill="currentColor" />
      </svg>
      <svg viewBox="0 0 26 12" className="h-3 w-[26px]">
        <rect
          x="0.5"
          y="0.5"
          width="22"
          height="11"
          rx="3"
          fill="none"
          stroke="currentColor"
          opacity=".5"
        />
        <rect x="2" y="2" width="16" height="8" rx="1.5" fill="currentColor" />
        <rect x="23.5" y="4" width="1.5" height="4" rx=".75" fill="currentColor" opacity=".5" />
      </svg>
    </span>
  );
}
