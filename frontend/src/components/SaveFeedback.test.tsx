/** The result of a Save must appear next to the Save button, in a live region. */

import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { I18nProvider } from '../i18n/I18nProvider';
import { i18n } from '../i18n';
import PricingSettingsPanel from './PricingSettingsPanel';
import PoolSettingsPanel from './PoolSettingsPanel';
import EngagementSettingsPanel from './EngagementSettingsPanel';

const getMock = vi.fn();
const putMock = vi.fn();
vi.mock('../api/client', () => ({
  get: (...a: unknown[]) => getMock(...a),
  put: (...a: unknown[]) => putMock(...a),
  ApiError: class extends Error {},
}));

const renderUi = (ui: React.ReactElement) => render(<I18nProvider>{ui}</I18nProvider>);

/** The feedback region must sit in the same actions block as the Save button. */
function feedbackNextTo(saveButtonName: string) {
  const button = screen.getByRole('button', { name: saveButtonName });
  const region = screen.getByTestId('save-feedback');
  let node: HTMLElement | null = button;
  while (node && !node.contains(region)) node = node.parentElement;
  // The shared ancestor is the actions row, not the whole page/container.
  expect(node!.querySelectorAll('input').length).toBe(0);
  return region;
}

beforeEach(async () => {
  await i18n.changeLanguage('en');
  getMock.mockReset();
  putMock.mockReset();
});

describe('save feedback placement', () => {
  it('Plan pricing: success shows next to Save, once', async () => {
    getMock.mockResolvedValue({
      status: 'valid',
      config: {
        tiers: { PRO: { monthlyPrice: 20, includedCredits: 1000 }, POWER: { monthlyPrice: 200, includedCredits: 10000 } },
        overagePricePerCredit: 0.04,
      },
    });
    putMock.mockResolvedValue({ status: 'valid' });
    renderUi(<PricingSettingsPanel />);
    await userEvent.click(await screen.findByRole('button', { name: 'Save Configuration' }));
    const region = feedbackNextTo('Save Configuration');
    await waitFor(() =>
      expect(within(region).getByText('Tier pricing configuration updated successfully.')).toBeInTheDocument());
    expect(screen.getAllByText('Tier pricing configuration updated successfully.')).toHaveLength(1);
    expect(region).toHaveAttribute('role', 'status');
  });

  it('Plan pricing: a previous success is cleared when the next save is invalid', async () => {
    getMock.mockResolvedValue({
      status: 'valid',
      config: {
        tiers: { PRO: { monthlyPrice: 20, includedCredits: 1000 }, POWER: { monthlyPrice: 200, includedCredits: 10000 } },
        overagePricePerCredit: 0.04,
      },
    });
    putMock.mockResolvedValue({ status: 'valid' });
    renderUi(<PricingSettingsPanel />);
    await userEvent.click(await screen.findByRole('button', { name: 'Save Configuration' }));
    await screen.findByText('Tier pricing configuration updated successfully.');
    const rate = screen.getAllByRole('spinbutton').at(-1)!;
    await userEvent.clear(rate);
    await userEvent.click(screen.getByRole('button', { name: 'Save Configuration' }));
    expect(screen.queryByText('Tier pricing configuration updated successfully.')).not.toBeInTheDocument();
  });

  it('Pool settings: success and error show next to Save', async () => {
    getMock.mockResolvedValue({ config: { seatPrice: 20, creditsPerSeat: 500, poolOveragePricePerCredit: 0.04 } });
    putMock.mockResolvedValueOnce({ status: 'valid' });
    renderUi(<PoolSettingsPanel />);
    await userEvent.click(await screen.findByRole('button', { name: 'Save' }));
    await waitFor(() => expect(within(feedbackNextTo('Save')).getByText('Pool settings saved.')).toBeInTheDocument());
    putMock.mockRejectedValueOnce(new Error('boom'));
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(within(screen.getByTestId('save-feedback')).getByText('Could not load or save the pool settings.')).toBeInTheDocument());
  });

  it('Engagement thresholds: success shows next to Save', async () => {
    getMock.mockResolvedValue({ thresholds: { power: { messages: 100, daysActive: 10 }, active: { messages: 20, daysActive: 3 }, dormantDaysThreshold: 30 } });
    putMock.mockResolvedValue({ status: 'valid' });
    renderUi(<EngagementSettingsPanel />);
    await userEvent.click(await screen.findByRole('button', { name: 'Save Thresholds' }));
    await waitFor(() =>
      expect(within(feedbackNextTo('Save Thresholds')).getByText('Engagement thresholds saved successfully.')).toBeInTheDocument());
  });

  it('Plan pricing in pt-BR keeps the translated message', async () => {
    await i18n.changeLanguage('pt-BR');
    getMock.mockResolvedValue({
      status: 'valid',
      config: { tiers: { A: { monthlyPrice: 1, includedCredits: 1 }, B: { monthlyPrice: 2, includedCredits: 2 } }, overagePricePerCredit: 1 },
    });
    putMock.mockResolvedValue({ status: 'valid' });
    renderUi(<PricingSettingsPanel />);
    const save = (await screen.findAllByRole('button')).find((b) => /Salvar/.test(b.textContent ?? ''))!;
    await userEvent.click(save);
    expect(await screen.findByText('Configuração de preços dos planos atualizada com sucesso.')).toBeInTheDocument();
  });
});
