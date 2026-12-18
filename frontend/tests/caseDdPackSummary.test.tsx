import { screen, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import { parseDdPack } from '../src/api/cases';
import { setMockSession } from './mocks/handlers';
import { server } from './mocks/node';
import { renderApp } from './renderApp';

const CASE_ID = '01930000-0000-7000-8000-000000000002';
const URL = `/api/v1/cases/${CASE_ID}/dd-pack`;
const PROFILE = '01930000-0000-7000-8000-0000000000a1';
const COMPLAINTS = '01930000-0000-7000-8000-0000000000a2';

/** A pack with one section and the given summary (docs/09 §7, #530). */
function pack(summary: unknown) {
  return {
    case_id: CASE_ID,
    complete: true,
    sections: [{ number: 1, title: 'Header', required: true, content: { case_id: CASE_ID } }],
    ...(summary === undefined ? {} : { summary }),
  };
}

const READY = {
  status: 'READY',
  source: 'TEMPLATE',
  label: 'Template summary',
  text: `ACC-…1234 is 400 days old [${PROFILE}] 2 complaints name it [${COMPLAINTS}].`,
  citations: [
    { record_id: PROFILE, source: 'ACCOUNT_PROFILE' },
    { record_id: COMPLAINTS, source: 'LINKED_COMPLAINTS' },
  ],
  note: null,
};

describe('the case summary at the top of the DD pack (docs/09 §7, #530)', () => {
  it('shows the written summary first, labelled, with its citations as sources', async () => {
    setMockSession('viewer');
    server.use(http.get(URL, () => HttpResponse.json(pack(READY))));
    renderApp(`/cases/${CASE_ID}/dd-pack`);
    const summary = within(await screen.findByRole('region', { name: /Summary/ }));
    expect(summary.getByText('Template summary')).toBeInTheDocument();
    expect(summary.getByText(/is 400 days old/)).toBeInTheDocument();
    expect(summary.getByText('[Account profile]')).toBeInTheDocument();
    expect(summary.getByText('[Linked complaints]')).toBeInTheDocument();
    const headings = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent);
    expect(headings[0]).toContain('Summary');
    expect(headings[1]).toContain('1. Header');
  });

  it('labels model text as AI-written', async () => {
    setMockSession('viewer');
    const ai = { ...READY, source: 'LLM', label: 'AI-written summary' };
    server.use(http.get(URL, () => HttpResponse.json(pack(ai))));
    renderApp(`/cases/${CASE_ID}/dd-pack`);
    const summary = within(await screen.findByRole('region', { name: /Summary/ }));
    expect(summary.getByText('AI-written summary')).toBeInTheDocument();
  });

  it('says a pending summary is being written, and the pack is still shown', async () => {
    setMockSession('viewer');
    const pending = {
      status: 'PENDING',
      source: null,
      label: null,
      text: null,
      citations: [],
      note: 'The summary is being written.',
    };
    server.use(http.get(URL, () => HttpResponse.json(pack(pending))));
    renderApp(`/cases/${CASE_ID}/dd-pack`);
    const summary = within(await screen.findByRole('region', { name: /Summary/ }));
    expect(summary.getByText('The summary is being written.')).toBeInTheDocument();
    expect(screen.getByRole('region', { name: /1\. Header/ })).toBeInTheDocument();
  });

  it('shows no summary block for a pack without one', async () => {
    setMockSession('viewer');
    server.use(http.get(URL, () => HttpResponse.json(pack(undefined))));
    renderApp(`/cases/${CASE_ID}/dd-pack`);
    expect(await screen.findByRole('region', { name: /1\. Header/ })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: /^Summary/ })).not.toBeInTheDocument();
  });

  it('reads the summary field by field and drops a malformed one', () => {
    expect(parseDdPack(pack(READY)).summary).toEqual({
      status: 'READY',
      label: 'Template summary',
      text: READY.text,
      citations: [
        { recordId: PROFILE, source: 'ACCOUNT_PROFILE' },
        { recordId: COMPLAINTS, source: 'LINKED_COMPLAINTS' },
      ],
      note: null,
    });
    expect(parseDdPack(pack({ status: 'SOMETHING' }))).not.toHaveProperty('summary');
    expect(parseDdPack(pack('text'))).not.toHaveProperty('summary');
    expect(parseDdPack(pack(undefined))).not.toHaveProperty('summary');
  });
});
