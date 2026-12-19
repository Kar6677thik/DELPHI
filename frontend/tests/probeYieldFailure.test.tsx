import { screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { setMockSession } from './mocks/handlers';
import { renderApp } from './renderApp';

// The chart chunk cannot load, as during a rollout.
vi.mock('../src/components/ProbeYieldCharts', () => {
  throw new Error('Failed to fetch dynamically imported module');
});

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => undefined); // React reports what it caught
});

afterEach(() => {
  vi.restoreAllMocks();
});

it('keeps the rest of the Learning page when the chart chunk cannot load (#520)', async () => {
  setMockSession('viewer');
  renderApp('/learning');
  expect(await screen.findByText('Could not load the probe yield charts')).toBeVisible();
  expect(screen.getByRole('button', { name: 'Reload the page' })).toBeVisible();
  expect(screen.getByRole('heading', { name: 'Learning runs' })).toBeVisible();
});
