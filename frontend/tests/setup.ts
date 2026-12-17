import '@testing-library/jest-dom/vitest';

import { cleanup, configure } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, vi } from 'vitest';

import { setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { FakeEventSource } from './fakeEventSource';

// A page, and its charts, load as chunks of their own inside a test's first `findBy…`. On a slow
// machine that takes more than the default second.
configure({ asyncUtilTimeout: 3000 });

vi.stubGlobal('EventSource', FakeEventSource);

// Radix menus measure their trigger; jsdom has no ResizeObserver.
vi.stubGlobal(
  'ResizeObserver',
  class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  },
);

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' });
});

afterEach(() => {
  cleanup();
  server.resetHandlers();
  setMockSession(null);
  FakeEventSource.instances = [];
});

afterAll(() => {
  server.close();
});
