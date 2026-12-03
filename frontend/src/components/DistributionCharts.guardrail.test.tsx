/**
 * Guardrail-blocked prompts are shown as their own count, apart from the work
 * categories. Covers en and pt-BR labels and old records (rule "unknown").
 */

import { act, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import DistributionCharts from './DistributionCharts';
import { I18nProvider } from '../i18n/I18nProvider';
import { i18n } from '../i18n/index';
import type { CategoryDistribution, GuardrailBlocked } from '../types';

async function setLocale(locale: 'en' | 'pt-BR') {
  await act(async () => {
    await i18n.changeLanguage(locale);
  });
}

function renderCharts(categories: CategoryDistribution[], blocked?: GuardrailBlocked) {
  return render(
    <I18nProvider>
      <DistributionCharts
        modelDistribution={[]}
        triggerDistribution={[]}
        categoryDistribution={categories}
        guardrailBlocked={blocked}
        loading={false}
      />
    </I18nProvider>,
  );
}

const work: CategoryDistribution[] = [{ category: 'Debugging', count: 3, percentage: 100 }];
const blocked: GuardrailBlocked = {
  count: 7,
  rules: [
    { rule: 'CONTENT:PROMPT_ATTACK:HIGH', count: 4 },
    { rule: 'unknown', count: 3 },
  ],
};

afterEach(async () => {
  await setLocale('en');
});

describe('DistributionCharts guardrail block', () => {
  it('shows the blocked count and rules in English, unknown for old records', async () => {
    await setLocale('en');
    renderCharts(work, blocked);
    expect(screen.getByTestId('guardrail-blocked-count')).toHaveTextContent('7');
    expect(screen.getByText('Blocked by guardrail')).toBeInTheDocument();
    expect(screen.getByText('CONTENT:PROMPT_ATTACK:HIGH')).toBeInTheDocument();
    expect(screen.getByText('Unknown')).toBeInTheDocument();
  });

  it('shows pt-BR labels and Desconhecida', async () => {
    await setLocale('pt-BR');
    renderCharts(work, blocked);
    expect(screen.getByText('Bloqueados pelo guardrail')).toBeInTheDocument();
    expect(screen.getByText('Desconhecida')).toBeInTheDocument();
  });

  it('keeps a blocked entry out of the category pie even if the API sends one', async () => {
    await setLocale('en');
    renderCharts([...work, { category: 'Blocked by Guardrail', count: 7, percentage: 70 }], blocked);
    // The raw stored label never appears as a category.
    expect(screen.queryByText('Blocked by Guardrail')).not.toBeInTheDocument();
  });

  it('renders no blocked block when nothing was blocked', async () => {
    await setLocale('en');
    renderCharts(work, { count: 0, rules: [] });
    expect(screen.queryByTestId('guardrail-blocked-count')).not.toBeInTheDocument();
    renderCharts(work, undefined);
    expect(within(document.body).queryByText('Blocked by guardrail')).not.toBeInTheDocument();
  });
});
