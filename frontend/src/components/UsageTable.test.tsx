/** Per-user Usage_Limit column: number, no individual limit (pool), unknown. */

import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import UsageTable from './UsageTable';
import { I18nProvider } from '../i18n/I18nProvider';
import { i18n } from '../i18n';
import type { UserUsage } from '../types';

vi.mock('../api/client', () => ({ get: vi.fn(() => Promise.resolve({ recommendations: [] })) }));

const base: UserUsage = {
  userId: 'u',
  displayName: '',
  userName: '',
  subscriptionTier: 'PRO',
  totalCredits: 1,
  overageCredits: 0,
  totalMessages: 1,
  totalConversations: 1,
  averageDailyCredits: 1,
};
const users: UserUsage[] = [
  { ...base, userId: 'numeric1', displayName: 'Ana', usageLimit: 1000, hasIndividualLimit: true },
  { ...base, userId: 'pool0001', displayName: 'Bia', usageLimit: 999999, hasIndividualLimit: false },
  { ...base, userId: 'unknown1', displayName: 'Caio', usageLimit: null, hasIndividualLimit: null },
];

function renderTable() {
  return render(
    <MemoryRouter>
      <I18nProvider>
        <UsageTable users={users} loading={false} />
      </I18nProvider>
    </MemoryRouter>,
  );
}

describe('UsageTable usage limit column', () => {
  afterEach(async () => {
    await i18n.changeLanguage('en');
  });

  it.each([
    ['en', 'Usage Limit', '1,000', 'No individual limit (shared pool)', 'Unknown'],
    ['pt-BR', 'Limite de Uso', '1.000', 'Sem limite individual (pool compartilhado)', 'Desconhecido'],
  ])('shows the limit per user in %s', async (locale, header, numeric, pooled, unknown) => {
    await i18n.changeLanguage(locale);
    renderTable();
    expect(screen.getByText(header)).toBeInTheDocument();
    expect(screen.getByText(numeric)).toBeInTheDocument();
    expect(screen.getByText(pooled)).toBeInTheDocument();
    expect(screen.getByText(unknown)).toBeInTheDocument();
    expect(screen.queryByText('999,999')).not.toBeInTheDocument();
    expect(screen.queryByText('999.999')).not.toBeInTheDocument();
  });
});
