/**
 * Tests for the plan governance tab (spec plan-utilization-pool-simulation, review fixes).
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
import UsageTable from './UsageTable';
import UserPlanCard from './UserPlanCard';
import { BAND_COLORS, PLAN_COLORS, integerTicks } from '../utils/planColors';
import { formatMonth, normalizeTierCode } from '../utils/tierNames';
import type {
  MonthSimulation, PlanUtilizationResponse, PlanUtilizationTier, PoolSimulationResponse, UserUsage,
} from '../types';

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
    usedCredits: 0, overageCredits: 0, unusedCredits: 0, unusedValue: 0, avgUtilizationPct: 40,
    pendingMonthlyCost: 0, tierChangedUsers: 0,
  };
}

const util: PlanUtilizationResponse = {
  month: '2026-11', periodMonths: 1, partialMonth: false, defaultMonth: '2026-11',
  availableMonths: [{ month: '2026-12', partial: true }, { month: '2026-11', partial: false }, { month: '2026-10', partial: false }],
  pricingConfigured: true,
  tiers: [tier('PRO', [88, 66, 66, 74, 0], 200), tier('POWER', [1, 0, 3, 4, 5], 0)],
  pooled: { users: 3, pooledCredits: 900, priorIndividualCredits: 0 },
  ambiguousUsers: 1, unknownTier: { users: 2, credits: 185 }, excludedOutOfScope: 0,
};

const monthSim = (over: Partial<MonthSimulation> = {}): MonthSimulation => ({
  seats: 4, activeSeats: 4, pendingSeats: 3,
  current: { cost: 300, planCost: 280, overageCost: 20, usersAboveAllowance: 1, pendingCost: 60 },
  pooled: { seatCost: 80, capacityCredits: 2000, consumedCredits: 742, spareCredits: 1258, extraCreditsNeeded: 0,
            addOnCost: 0, totalCost: 80, avgCreditsPerSeat: 185.5, addOnCredits: 'not_included' },
  delta: -220,
  pendingShare: { seats: 3, currentCost: 60, pooledCost: 60, included: false },
  perTier: [{ tier: 'POWER', seats: 1, pendingSeats: 0, monthlyPrice: 200, consumedCredits: 742, avgCreditsPerSeat: 742, currentCost: 200 }],
  ...over,
});

const sim: PoolSimulationResponse = {
  month: '2026-11', periodMonths: 1, partialMonth: false, defaultMonth: '2026-11', availableMonths: [], pricingConfigured: true,
  includePending: false, monthsRequested: 3,
  poolConfig: { seatPrice: 20, creditsPerSeat: 500, poolAddOnPricePerCredit: 0.04 },
  selected: monthSim(),
  months: [
    { month: '2026-09', partial: false, currentCost: 300, pooledCost: 807.95, delta: 507.95 },
    { month: '2026-10', partial: false, currentCost: 300, pooledCost: 100, delta: -200 },
    { month: '2026-11', partial: false, currentCost: 300, pooledCost: 100, delta: -200 },
  ],
  average: { monthsAveraged: 3, basisMonths: ['2026-09', '2026-10', '2026-11'], currentCost: 300, pooledCost: 336, delta: 36, verdict: 'costs', amount: 36 },
  assumptions: [],
};

function renderUi(ui: React.ReactElement) {
  return render(<MemoryRouter><I18nProvider>{ui}</I18nProvider></MemoryRouter>);
}

let utilResp = util;
let simResp = sim;
beforeEach(async () => {
  await i18n.changeLanguage('en');
  utilResp = util;
  simResp = sim;
  getMock.mockReset();
  getMock.mockImplementation((path: string) =>
    Promise.resolve(path.includes('pool-simulation') ? simResp : utilResp));
});
afterEach(async () => {
  await i18n.changeLanguage('en');
});

const callsTo = (fragment: string) => getMock.mock.calls.filter((c) => String(c[0]).includes(fragment));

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

describe('M4 default month', () => {
  it('asks the server for its default month and labels a partial month in the picker', async () => {
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Governance by Kiro plan');
    expect(getMock).toHaveBeenCalledWith('/api/usage/plan-utilization', undefined);
    // the picker shows the closed month, formatted "Nov 2026"
    expect(screen.getAllByText('Nov 2026').length).toBeGreaterThan(0);
    expect(formatMonth('2026-12', 'en', 'partial')).toBe('Dec 2026 (partial)');
    expect(formatMonth('2026-11', 'pt-BR')).toBe('nov/2026');
    expect(formatMonth('2026-12', 'pt-BR', 'parcial')).toBe('dez/2026 (parcial)');
  });
});

describe('M5 chart numbers, S4 clicks, M6 colors', () => {
  it('prints the count inside each segment and draws no segment for zero', async () => {
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Plan allowance utilization');
    const group = screen.getByRole('group', { name: 'Plan allowance utilization' });
    const pro = within(group).getByRole('button', { name: 'Kiro Pro, >25–50%: 66 people' });
    expect(pro).toHaveTextContent('66');
    // Pro has nobody over 100%: no button for it, in any row.
    expect(within(group).queryByRole('button', { name: /Kiro Pro, Over 100%/ })).not.toBeInTheDocument();
    // row total at the end of the bar (merged 75+ row: Pro 74, Power 9 = 83)
    expect(within(group).getByText('83')).toBeInTheDocument();
  });

  it('opens the drill-down by clicking a segment', async () => {
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Plan allowance utilization');
    getMock.mockClear();
    const group = screen.getByRole('group', { name: 'Plan allowance utilization' });
    await userEvent.click(within(group).getByRole('button', { name: 'Kiro Pro, Up to 25%: 88 people' }));
    await waitFor(() =>
      expect(getMock).toHaveBeenCalledWith('/api/usage/plan-utilization', { month: '2026-11', tier: 'PRO', bucket: '0-25' }));
  });

  it('keeps empty cells of the data table as plain text, not links', async () => {
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Plan allowance utilization');
    await userEvent.click(screen.getByText('Show data as a table'));
    const row = screen.getAllByRole('row').find((r) => /^>75–100%\+/.test(r.textContent ?? ''))!;
    // Pro 74 is a link; Power 9 is a link; make an empty one: Pro "Up to 25%" is 88, Power 25–50% is 0.
    const power = screen.getAllByRole('row').find((r) => r.textContent?.startsWith('>25–50%'))!;
    const cells = within(power).getAllByRole('cell');
    expect(cells[2]).toHaveTextContent('0');
    expect(within(cells[2]).queryByRole('button')).not.toBeInTheDocument();
    expect(within(cells[2]).queryByRole('link')).not.toBeInTheDocument();
    expect(within(row).getAllByRole('button').length).toBeGreaterThan(0);
  });

  it('uses whole numbers on the axis (property)', () => {
    fc.assert(fc.property(fc.integer({ min: 0, max: 100000 }), (max) => {
      const ticks = integerTicks(max);
      expect(ticks.every(Number.isInteger)).toBe(true);
      expect(ticks[0]).toBe(0);
      expect(ticks[ticks.length - 1]).toBeGreaterThanOrEqual(Math.max(1, max));
      expect(ticks.length).toBeLessThanOrEqual(8);
    }));
  });

  it('gives each plan its own fixed color and keeps band colors apart from plan colors', async () => {
    expect(PLAN_COLORS).toEqual({ PRO: '#3b4fd8', PRO_PLUS: '#8a3ffc', PRO_MAX: '#d6336c', POWER: '#7a1030' });
    const plans = new Set(Object.values(PLAN_COLORS));
    expect(Object.values(BAND_COLORS).some((c) => plans.has(c))).toBe(false);
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Plan allowance utilization');
    const horizontal = screen.getByRole('group', { name: 'Plan allowance utilization' });
    const proSegment = within(horizontal).getByRole('button', { name: /Kiro Pro, Up to 25%/ });
    expect(proSegment).toHaveStyle({ background: PLAN_COLORS.PRO });
    const vertical = screen.getByRole('group', { name: 'Active users by utilization band and plan' });
    const band = within(vertical).getByRole('button', { name: /Kiro Pro, Up to 25%/ });
    expect(band).toHaveStyle({ background: BAND_COLORS['0-25'] });
    expect(band).not.toHaveStyle({ background: PLAN_COLORS.PRO });
  });
});

describe('M2 verdict and M3 pending, M1 rule', () => {
  it('shows the verdict sentence and asks for 3 closed months with pending off', async () => {
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByTestId('verdict')).toHaveTextContent('Pool costs $36.00 more/month');
    expect(screen.getByText(/Average of Sep–Nov 2026 \(3 closed months\)/)).toBeInTheDocument();
    const last = callsTo('pool-simulation').at(-1)![1];
    expect(last).toMatchObject({ month: '2026-11', months: '3', includePending: 'false' });
  });

  it('says "saves" in pt-BR with the amount', async () => {
    await i18n.changeLanguage('pt-BR');
    simResp = { ...sim, average: { ...sim.average!, delta: -120, verdict: 'saves', amount: 120 } };
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByTestId('verdict')).toHaveTextContent('O pool economiza US$ 120,00/mês');
  });

  it('shows the pending share, and counts pending only after the toggle', async () => {
    renderUi(<PlanGovernanceTab />);
    const share = await screen.findByTestId('pending-share');
    expect(share).toHaveTextContent('3 people with no use are left out');
    expect(share).toHaveTextContent('$60.00');
    simResp = { ...sim, includePending: true, selected: monthSim({ pendingShare: { seats: 3, currentCost: 60, pooledCost: 60, included: true } }) };
    await userEvent.click(screen.getByRole('checkbox', { name: /Count people with no use as seats/ }));
    await waitFor(() => expect(callsTo('pool-simulation').at(-1)![1]).toMatchObject({ includePending: 'true' }));
    await waitFor(() => expect(screen.getByTestId('pending-share')).toHaveTextContent('3 people with no use are counted'));
  });

  it('prints the rule that both sides use the same credits, and the month chart', async () => {
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText(/Same credits on both sides/)).toBeInTheDocument();
    expect(screen.getByText(/\$0\.04 for each credit above each person's allowance/)).toBeInTheDocument();
    expect(screen.getAllByText(/Average use per seat/).length).toBeGreaterThan(0);
    expect(screen.getByText('185.5 of 500 (37%)')).toBeInTheDocument();
    expect(document.querySelector('[aria-label="Current cost and pool cost per month"]')).not.toBeNull();
  });

  it('renames the pool overage to add-on credits', async () => {
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText('Pool add-on credit (USD/credit)')).toBeInTheDocument();
    expect(screen.queryByText(/Pool overage/i)).not.toBeInTheDocument();
  });
});

describe('S3 month change', () => {
  it('shows the new month and a loading indicator at once', async () => {
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Plan allowance utilization');
    let release: (v: PlanUtilizationResponse) => void = () => {};
    getMock.mockImplementation((path: string, params?: Record<string, string>) => {
      if (path.includes('pool-simulation')) return Promise.resolve(sim);
      if (params?.month === '2026-10') return new Promise((r) => { release = r; });
      return Promise.resolve(util);
    });
    await userEvent.click(screen.getByRole('button', { name: /Month/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Oct 2026' }));
    expect(screen.getAllByText('Oct 2026').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Loading...').length).toBeGreaterThan(0);
    release({ ...util, month: '2026-10' });
    await waitFor(() => expect(screen.queryByText('Loading...')).not.toBeInTheDocument());
  });
});

describe('Not counted card and drill-down', () => {
  it('links groups that have people and shows their credits', async () => {
    renderUi(<PlanGovernanceTab />);
    await screen.findByText('Not counted');
    expect(screen.getByText('185 credits')).toBeInTheDocument();
    getMock.mockClear();
    await userEvent.click(screen.getByRole('button', { name: '2' }));
    await waitFor(() => expect(getMock).toHaveBeenCalledWith('/api/usage/plan-utilization', { month: '2026-11', group: 'unknown' }));
  });

  it('lists exactly the users returned, with months since last use for pending', async () => {
    const users = [
      { userId: 'u1', displayName: 'User 1', credits: 0, usageLimit: null, lastUseMonth: '2026-05', monthsSinceLastUse: 6, tierChanged: false },
      { userId: 'u2', displayName: 'User 2', credits: 0, usageLimit: 1000, lastUseMonth: '2026-08', monthsSinceLastUse: 3, tierChanged: false },
    ];
    getMock.mockResolvedValue({ month: '2026-11', tier: 'PRO', bucket: 'pending', users });
    renderUi(<BucketDrilldownTable month="2026-11" target={{ kind: 'bucket', tier: 'PRO', bucket: 'pending' }} onDismiss={() => {}} />);
    await waitFor(() => expect(screen.getByText('User 2')).toBeInTheDocument());
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getAllByRole('row').length).toBe(users.length + 1);
    expect(within(dialog).getByText('6 months')).toBeInTheDocument();
    expect(within(dialog).getByText('2026-05')).toBeInTheDocument();
  });

  it('says nobody is in the band, not that the month has no data', async () => {
    getMock.mockResolvedValue({ month: '2026-11', tier: 'PRO', bucket: '100+', users: [] });
    renderUi(<BucketDrilldownTable month="2026-11" target={{ kind: 'bucket', tier: 'PRO', bucket: '100+' }} onDismiss={() => {}} />);
    expect(await screen.findByText('No one in this band.')).toBeInTheDocument();
    expect(screen.queryByText('No data for this month.')).not.toBeInTheDocument();
  });

  it('suggests a cheaper plan and links to Recommendations', async () => {
    getMock.mockResolvedValue({
      month: '2026-11', tier: 'POWER', bucket: '0-25',
      users: [{ userId: 'u1', displayName: 'Ana', credits: 70, utilizationPct: 0.7, usageLimit: null, suggestedTier: 'PRO', monthlySaving: 180 }],
    });
    renderUi(<BucketDrilldownTable month="2026-11" target={{ kind: 'bucket', tier: 'POWER', bucket: '0-25' }} onDismiss={() => {}} />);
    expect(await screen.findByText('Kiro Pro (would have saved $180.00 this month)')).toBeInTheDocument();
    expect(screen.getByText('See Recommendations')).toBeInTheDocument();
  });
});

describe('Users tab and user page (M8)', () => {
  const base: UserUsage = {
    userId: 'u', displayName: '', userName: '', subscriptionTier: 'PRO_MAX', totalCredits: 1, overageCredits: 0,
    totalMessages: 1, totalConversations: 1, averageDailyCredits: 1,
  };
  it('shows the friendly plan, allowance, % of plan and band, and filters by band', async () => {
    const users: UserUsage[] = [
      { ...base, userId: 'a1', displayName: 'Ana', allowanceCredits: 5000, planUtilizationPct: 80, planBand: '75-100' },
      { ...base, userId: 'b1', displayName: 'Bia', subscriptionTier: 'PRO', allowanceCredits: 1000, planUtilizationPct: 10, planBand: '0-25' },
    ];
    getMock.mockResolvedValue({ recommendations: [] });
    renderUi(<UsageTable users={users} loading={false} />);
    expect(screen.getByText('Kiro Pro Max')).toBeInTheDocument();
    expect(screen.getByText('5,000')).toBeInTheDocument();
    expect(screen.getByText('80%')).toBeInTheDocument();
    expect(screen.queryByText('PRO_MAX')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /All bands/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Up to 25%' }));
    expect(screen.queryByText('Ana')).not.toBeInTheDocument();
    expect(screen.getByText('Bia')).toBeInTheDocument();
  });

  it('shows the plan card with the last months on the user page', async () => {
    getMock.mockResolvedValue({
      userId: 'u1', pricingConfigured: true,
      history: [
        { month: '2026-11', partial: false, tier: 'POWER', allowanceCredits: 10000, credits: 742, pooledCredits: 0, utilizationPct: 7.4, band: '0-25', overageCredits: 0, pooled: false },
        { month: '2026-10', partial: false, tier: 'POOLING', allowanceCredits: null, credits: 0, pooledCredits: 400, utilizationPct: null, band: null, overageCredits: null, pooled: true },
      ],
    });
    renderUi(<UserPlanCard userId="u1" />);
    expect(await screen.findByText('Credits used in Nov 2026')).toBeInTheDocument();
    expect(getMock).toHaveBeenCalledWith('/api/usage/plan-utilization', { userId: 'u1', months: '6' });
    expect(screen.getAllByText('Kiro Power').length).toBeGreaterThan(0);
    expect(screen.getByText('On the pool')).toBeInTheDocument();
  });

  it('hides the plan card when the plan data cannot be read', async () => {
    getMock.mockRejectedValue(new Error('403'));
    const { container } = renderUi(<UserPlanCard userId="u1" />);
    await waitFor(() => expect(getMock).toHaveBeenCalled());
    expect(container.querySelector('#plan')).toBeNull();
  });
});

describe('PlanGovernanceTab other states', () => {
  it('renders in pt-BR with the customer labels', async () => {
    await i18n.changeLanguage('pt-BR');
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText('Governança por plano Kiro')).toBeInTheDocument();
    expect(screen.getByText('Utilização da franquia por plano')).toBeInTheDocument();
    expect(screen.getByText('Usuários ativos por faixa de utilização e plano')).toBeInTheDocument();
    expect(screen.getAllByText('Sem uso no mês (assinou antes)').length).toBeGreaterThan(0);
    expect(screen.getByText('Não entram na conta')).toBeInTheDocument();
  });

  it('asks for pricing when it is not configured', async () => {
    utilResp = { ...util, pricingConfigured: false, tiers: [] };
    renderUi(<PlanGovernanceTab />);
    expect(await screen.findByText('Plan prices are not set')).toBeInTheDocument();
  });
});

describe('PricingSettingsPanel', () => {
  it('"Load Kiro plan defaults" fills the four paid plans, titled with their names', async () => {
    getMock.mockResolvedValue({
      status: 'valid',
      config: { tiers: { A: { monthlyPrice: 1, includedCredits: 1 }, B: { monthlyPrice: 2, includedCredits: 2 } }, overagePricePerCredit: 1 },
    });
    renderUi(<PricingSettingsPanel />);
    await userEvent.click(await screen.findByRole('button', { name: 'Load Kiro plan defaults' }));
    const names = screen.getAllByPlaceholderText('e.g. PRO').map((i) => (i as HTMLInputElement).value);
    expect(names).toEqual(['PRO', 'PRO_PLUS', 'PRO_MAX', 'POWER']);
    expect(screen.getByText('Kiro Pro Max (PRO_MAX)')).toBeInTheDocument();
    expect(screen.getByText('Plan prices and allowances, used by Recommendations and Plan governance.')).toBeInTheDocument();
  });
});

describe('normalizeTierCode', () => {
  it.each([['Pro Max', 'PRO_MAX'], ['PRO-MAX', 'PRO_MAX'], ['pro+', 'PRO_PLUS'], [' power ', 'POWER']])(
    '%s -> %s', (raw, code) => expect(normalizeTierCode(raw)).toBe(code));
});

describe('Demo polish', () => {
  const drillUser = { userId: 'u1', displayName: 'Ana', credits: 741.857, utilizationPct: 7.4, usageLimit: 10000, suggestedTier: 'PRO', monthlySaving: 180 };
  const drill = () => {
    getMock.mockResolvedValue({ month: '2026-11', tier: 'POWER', bucket: '0-25', users: [drillUser] });
    renderUi(<BucketDrilldownTable month="2026-11" target={{ kind: 'bucket', tier: 'POWER', bucket: '0-25' }} onDismiss={() => {}} />);
  };

  it('shows drill credits with at most 2 decimals (en)', async () => {
    drill();
    expect(await screen.findByText('741.86')).toBeInTheDocument();
    expect(screen.queryByText('741.857')).not.toBeInTheDocument();
  });

  it('shows drill credits with 2 decimals, and the suggestion note, in pt-BR', async () => {
    await i18n.changeLanguage('pt-BR');
    drill();
    expect(await screen.findByText('741,86')).toBeInTheDocument();
    expect(screen.getByText(/teria economizado US\$\s180,00 neste mês/)).toBeInTheDocument();
    expect(screen.getByText(/Recomendações projeta os últimos 30 dias/)).toBeInTheDocument();
  });

  it('explains in en that the suggestion is for the month already used', async () => {
    drill();
    expect(await screen.findByText(/Recommendations projects the last 30 days/)).toBeInTheDocument();
  });

  it('writes the pool rule amounts with the locale separators in pt-BR', async () => {
    await i18n.changeLanguage('pt-BR');
    renderUi(<PlanGovernanceTab />);
    const box = await screen.findByText(/Os mesmos créditos nos dois lados/);
    expect(box.textContent).toContain('US$\u00a00,04');
    expect(box.textContent).toContain('US$\u00a020,00');
    expect(box.textContent).not.toMatch(/\d\.\d\d/);
  });

  it('labels the user plan "Plano" in pt-BR and "Plan" in en', () => {
    expect(i18n.t('userDetail.header.tier', { tier: 'X' })).toBe('Plan: X');
    return i18n.changeLanguage('pt-BR').then(() => expect(i18n.t('userDetail.header.tier', { tier: 'X' })).toBe('Plano: X'));
  });
});
