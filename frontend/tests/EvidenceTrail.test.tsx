import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { EvidenceTrail, pointsChange } from '../src/components/EvidenceTrail';

const STYLES = {
  APP_DIGITAL_ARREST: { name: 'Coerced victim — digital arrest', color: '#e07a3f' },
  GENUINE: { name: 'Genuine', color: '#3fbf6a' },
};

describe('pointsChange', () => {
  it('signs the change in whole percentage points', () => {
    expect(pointsChange(0.62, 0.3)).toBe('+32');
    expect(pointsChange(0.5, 0.62)).toBe('−12');
    expect(pointsChange(0.501, 0.5)).toBe('0');
  });
});

describe('EvidenceTrail', () => {
  it('follows one hypothesis through each observation, with its change', () => {
    render(
      <EvidenceTrail
        focus="APP_DIGITAL_ARREST"
        styles={STYLES}
        steps={[
          { observation: 'Before any probe', probs: { APP_DIGITAL_ARREST: 0.3, GENUINE: 0.54 } },
          {
            observation: 'Call status',
            outcome: 'On a call, unknown number',
            probs: { APP_DIGITAL_ARREST: 0.62, GENUINE: 0.2 },
          },
        ]}
      />,
    );
    expect(
      screen.getByRole('columnheader', { name: 'Coerced victim — digital arrest' }),
    ).toBeInTheDocument();
    const rows = screen.getAllByRole('row').slice(1);
    expect(within(rows[0] as HTMLElement).getByText('30%')).toBeInTheDocument();
    expect(within(rows[0] as HTMLElement).getByText('—')).toBeInTheDocument();
    expect(
      within(rows[1] as HTMLElement).getByText('On a call, unknown number'),
    ).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByText('62%')).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByText('+32')).toBeInTheDocument();
  });

  it('names a hypothesis the KB does not style by its key', () => {
    render(
      <EvidenceTrail
        focus="UNEXPLAINED"
        styles={STYLES}
        steps={[{ observation: 'Before any probe', probs: { UNEXPLAINED: 0.02 } }]}
      />,
    );
    expect(screen.getByRole('columnheader', { name: 'UNEXPLAINED' })).toBeInTheDocument();
    expect(screen.getByText('2.0%')).toBeInTheDocument();
  });
});
