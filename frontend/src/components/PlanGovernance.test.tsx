/**
 * Tests for the plan-utilization tab (plan-utilization-pool-simulation spec).
 * The API client is mocked; the backend math is tested in tests/test_plan_utilization.py.
 */

import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import fc from 'fast-check';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { I18nProvider } from '../i18n/I18nProvider';
import { i18n } from '../i18n';
import PlanGovernanceTab from './PlanGovernanceTab';
import PlanGovernanceTable from './PlanGovernanceTable';
import BucketDrilldownTable from './BucketDrilldownTable';
import PricingSettingsPanel from './PricingSettingsPanel';
import { normalizeTierCode } from '../utils/tierNames';
import type { PlanUtilizationResponse, PlanUtilizationTier, PoolSimulationResponse } from '../types';

const getMock = vi.fn();
vi.mock('../api/client', () => ({
  get: (...args: unknown[]) => getMock(...args),
  put: vi.fn(),
  ApiError: class extends Error {},
}));

function tier(code: string, buckets: number[], pending: number): PlanUtilizationTier {
  const [a, b, c, d, e] = buckets;
  const active = buckets.reduce((s, n) => s + n, 0);
  return {
    tier: code, name: code, allowanceCredits: 1000, monthlyPrice: 20,
    total: active + pending, active, pending,
    buckets: { '0-25': a, '25-50': b, '50-75': c, '75-100': d, '100+': e },
    usedCredits: 0, overageCredits: 0, unusedCredits: 0, tierChangedUsers: 0,
  };
}

const util: PlanUtilizationResponse = {
  month: '2026-11', periodMonths: 1, partialMonth: false, availableMonths: ['2026-11', '2026-10'],
  pricingConfigured: true,
  tiers: [tier('PRO', [88, 66, 66, 74, 42], 200), tier('PRO_MAX', [1, 2, 3, 4, 5], 0)],
  pooled: { users: 3, pooledCredits: 900, priorIndividualCredits: 0 },
  ambiguousUsers: 1, unknownTier: { users: 0, credits: 0 }, excludedOutOfScope: 2,
};

const sim: PoolSimulationResponse = {
  month: '2026-11', periodMonths: 1, partialMonth: false, availableMonths: ['2026-11'], pricingConfigured: true,
  seats: 10, includePending: true,
  poolConfig: { seatPrice: 20, creditsPerSeat: 500, poolOveragePricePerCredit: 0.04 },
  current: { cost: null, overageCost: null, overageKnown: false, costRange: { min: 200, max: 250 }, cappedUsers: 0, unknownOverageUsers: 2 },
  pooled: { seatCost: 200, capacityCredits: 5000, consumedCredits: 4000, spareCredits: 1000, extraCreditsNeeded: 0,
            overageCost: 0, totalCost: 200, breakEvenCreditsPerSeat: 400, addOnCredits: 'not_included' },
  delta: null, deltaRange: { min: -50, max: 0 }, perTier: [], assumptions: ['limitsUnknownNotCapped'],
};

function renderUi(ui: React.ReactElement) {
  return render(<MemoryRouter><I18nProvider>{ui}</I18nProvider></MemoryRouter>);
}

beforeEach(async () => {
  await i18n.changeLanguage('en');
  getMock.mockReset();
  getMock.mockImplementation((path: string) =>
    Promise.resolve(path.includes('pool-simulation') ? sim : util));
});
afterEach(async () => {
  await i18n.changeLanguage('en');
});

describe('PlanGovernanceTable', () => {
  it('shows total = active + pending for any counts (property)', () => {
    fc.assert(
      fc.property(fc.array(fc.nat(500), { minLength: 5, maxLength: 5 }), fc.nat(500), (b, pending) => {
        const row = tier('PRO', b, pending);
        const { unmount } = renderUi(<PlanGovernanceTable tiers={[row]} />);
        const cells = screen.getAllByRole('row')[1].querySelectorAll('td');
        expect(Number(cells[1].textContent!.replace(/\D/g, ''))).toBe(row.active + pending);
        expect(Number(cells[2].textContent!.replace(/\D/g, ''))).toBe(row.active);
        unmount();
      }),
      { numRuns: 15 },
    );
  });
});

describe('PlanGovernanceTab', () => {
  it('renders governance rows, simulation and notes in English', async () => {
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText('Governance by Kiro plan')).toBeInTheDocument();
    expect(screen.getAllByText('Kiro Pro Max').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Plan allowance utilization').length).toBeGreaterThan(0);
    expect(screen.getByText('Active users by utilization band and plan')).toBeInTheDocument();
    expect(await screen.findByText('Pool simulation')).toBeInTheDocument();
    // Out-of-scope Free rows are counted apart, never shown as a plan.
    expect(screen.queryByText(/Kiro Free/)).not.toBeInTheDocument();
  });

  it('shows an unknown overage cost as a range, never as zero', async () => {
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText(/\$200\.00 – \$250\.00/)).toBeInTheDocument();
    expect(screen.getByText(/Overage setting unknown/)).toBeInTheDocument();
  });

  it('renders in pt-BR with the customer bucket labels', async () => {
    await i18n.changeLanguage('pt-BR');
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText('Governança por plano Kiro')).toBeInTheDocument();
    expect(screen.getAllByText('Utilização da franquia por plano').length).toBeGreaterThan(0);
    expect(screen.getByText('Usuários ativos por faixa de utilização e plano')).toBeInTheDocument();
  });

  it('asks for pricing when it is not configured', async () => {
    getMock.mockResolvedValue({ ...util, pricingConfigured: false, tiers: [] });
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText('Plan pricing is not configured')).toBeInTheDocument();
  });

  it('warns on a partial month', async () => {
    getMock.mockImplementation((path: string) =>
      Promise.resolve({ ...(path.includes('pool-simulation') ? sim : util), partialMonth: true }));
    renderUi(<PlanGovernanceTab />);
    expect((await screen.findAllByText(/not over|not projected/i)).length).toBeGreaterThan(0);
  });
});

describe('BucketDrilldownTable', () => {
  it('lists exactly the users the API returns', async () => {
    const users = [1, 2, 3].map((i) => ({
      userId: `u${i}`, displayName: `User ${i}`, credits: 100 * i, utilizationPct: 10 * i,
      tierChanged: i === 2, usageLimit: null,
    }));
    getMock.mockResolvedValue({ month: '2026-11', tier: 'PRO', bucket: '0-25', users });
    renderUi(<BucketDrilldownTable month="2026-11" tier="PRO" bucket="0-25" onDismiss={() => {}} />);
    await waitFor(() => expect(screen.getByText('User 3')).toBeInTheDocument());
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getAllByRole('row').length).toBe(users.length + 1);
    expect(within(dialog).getAllByText('Unknown').length).toBe(3);
    expect(getMock).toHaveBeenCalledWith('/api/usage/plan-utilization', { month: '2026-11', tier: 'PRO', bucket: '0-25' });
  });
});

describe('PricingSettingsPanel defaults', () => {
  it('"Load Kiro plan defaults" fills the four paid plans without saving', async () => {
    getMock.mockResolvedValue({
      status: 'valid',
      config: { tiers: { A: { monthlyPrice: 1, includedCredits: 1 }, B: { monthlyPrice: 2, includedCredits: 2 } }, overagePricePerCredit: 1 },
    });
    renderUi(<PricingSettingsPanel />);
    await userEvent.click(await screen.findByRole('button', { name: 'Load Kiro plan defaults' }));
    const names = screen.getAllByPlaceholderText('e.g. PRO').map((i) => (i as HTMLInputElement).value);
    expect(names).toEqual(['PRO', 'PRO_PLUS', 'PRO_MAX', 'POWER']);
  });
});

describe('normalizeTierCode', () => {
  it.each([['Pro Max', 'PRO_MAX'], ['PRO-MAX', 'PRO_MAX'], ['pro+', 'PRO_PLUS'], [' power ', 'POWER']])(
    '%s -> %s', (raw, code) => expect(normalizeTierCode(raw)).toBe(code));
});
