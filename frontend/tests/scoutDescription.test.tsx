import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import { SCOUT_QUERY_KEY } from '../src/api/scout';
import type { ClusterView } from '../src/api/types';
import { EVENT_TYPES } from '../src/lib/config';
import { LIVE_QUERIES } from '../src/lib/liveQueries';
import { descriptionLabel } from '../src/routes/ScoutPage';
import { setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

/** A cluster's suggested name and description on the Scout screen (docs/11 §2, #530). */

const CLUSTER: ClusterView = {
  id: '01930000-0000-7000-8000-0000000000c7',
  run_id: '01930000-0000-7000-8000-0000000000e7',
  size: 6,
  member_refs: [],
  distinguishing_features: { features: [] },
  outcome_profile: {},
  created_at: '2026-12-18T10:00:00Z',
  draft_id: null,
  draft_status: null,
  suggested_name: 'Candidate pattern 1: CH:UPI',
};

function serve(cluster: ClusterView) {
  server.use(
    http.get('/api/v1/scout/queue', () => HttpResponse.json({ items: [], next_cursor: null })),
    http.get('/api/v1/scout/clusters', () =>
      HttpResponse.json({ items: [cluster], next_cursor: null }),
    ),
  );
}

async function clusterRow() {
  const table = await screen.findByRole('table', { name: 'Clusters, newest first' });
  const [, row] = within(table).getAllByRole('row');
  if (!row) throw new Error('no cluster row');
  return within(row);
}

describe('the suggested name and description of a cluster', () => {
  it('shows the template text with its label', async () => {
    setMockSession('viewer');
    serve({
      ...CLUSTER,
      typology_description: {
        name: 'Candidate pattern 1: CH:UPI',
        description: '6 cases that no known typology explains share this pattern: CH:UPI.',
        source: 'TEMPLATE',
      },
    });
    renderApp('/scout');
    const row = await clusterRow();
    expect(row.getByText('Candidate pattern 1: CH:UPI')).toBeVisible();
    expect(row.getByText('Template')).toBeVisible();
    expect(row.getByText(/6 cases that no known typology explains/)).toBeVisible();
  });

  it("shows the model's name, labelled AI-written", async () => {
    setMockSession('viewer');
    serve({
      ...CLUSTER,
      typology_description: {
        name: 'UPI collect-request refund lure',
        description: 'Victims expect to receive money and approve a collect request.',
        source: 'LLM',
      },
    });
    renderApp('/scout');
    const row = await clusterRow();
    expect(row.getByText('UPI collect-request refund lure')).toBeVisible();
    expect(row.getByText('AI-written')).toBeVisible();
    expect(row.queryByText('Candidate pattern 1: CH:UPI')).toBeNull();
  });

  it('falls back to the template name until the job has written one', async () => {
    setMockSession('viewer');
    serve({ ...CLUSTER, typology_description: null });
    renderApp('/scout');
    const row = await clusterRow();
    expect(row.getByText('Candidate pattern 1: CH:UPI')).toBeVisible();
    expect(row.queryByText('Template')).toBeNull();
    expect(row.queryByText('AI-written')).toBeNull();
  });

  it('refreshes the Scout when a description is written', () => {
    expect(EVENT_TYPES).toContain('scout.cluster.updated');
    expect(LIVE_QUERIES['scout.cluster.updated']).toEqual([SCOUT_QUERY_KEY]);
    expect(descriptionLabel('LLM')).toBe('AI-written');
    expect(descriptionLabel('TEMPLATE')).toBe('Template');
  });
});
