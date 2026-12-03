import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { setMockSession } from './mocks/handlers';
import { renderApp } from './renderApp';

function navLabels(): string[] {
  const nav = screen.getByRole('navigation', { name: 'Main' });
  return within(nav)
    .getAllByRole('link')
    .map((link) => link.textContent);
}

describe('app shell', () => {
  it('shows the Overview, the live-update status and the user', async () => {
    setMockSession('admin');
    renderApp('/');
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Live updates: Connecting…');
    expect(screen.getByRole('button', { name: 'Ada Admin (ADMIN)' })).toBeInTheDocument();
  });

  it('gives a VIEWER read-only navigation: no Phone, no Admin', async () => {
    setMockSession('viewer');
    renderApp('/');
    await screen.findByRole('heading', { name: 'Overview' });
    expect(navLabels()).toEqual([
      'Overview',
      'Theatre',
      'Guardian',
      'Cases',
      'Campaigns',
      'Scout',
      'KB',
      'Learning',
      'Evaluation',
    ]);
  });

  it('gives an ADMIN every screen', async () => {
    setMockSession('admin');
    renderApp('/');
    await screen.findByRole('heading', { name: 'Overview' });
    expect(navLabels()).toEqual([
      'Overview',
      'Theatre',
      'Phone',
      'Guardian',
      'Cases',
      'Campaigns',
      'Scout',
      'KB',
      'Learning',
      'Evaluation',
      'Admin',
    ]);
  });

  it('refuses a screen the role does not include', async () => {
    setMockSession('viewer');
    renderApp('/admin');
    expect(await screen.findByRole('heading', { name: 'No access' })).toBeInTheDocument();
  });

  it('routes detail screens and unknown paths', async () => {
    setMockSession('viewer');
    // The learning loop is the screen furthest from being built, so it stays a placeholder
    // the longest (the Scout pages are real since #309).
    renderApp('/learning');
    expect(await screen.findByRole('heading', { name: 'Learning' })).toBeInTheDocument();
    // A screen still being built says what brings it.
    expect(screen.getByText(/arrives with the learning loop/)).toBeInTheDocument();
  });

  it('signs out from the user menu', async () => {
    setMockSession('fde');
    const { router, user } = renderApp('/kb');
    await user.click(await screen.findByRole('button', { name: 'Farah Engineer (FDE_ENGINEER)' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await screen.findByRole('heading', { name: 'Sign in to DELPHI' });
    expect(router.state.location.pathname).toBe('/login');
  });
});
