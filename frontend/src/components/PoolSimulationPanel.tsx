import { useCallback, useEffect, useState } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Box from '@cloudscape-design/components/box';
import Alert from '@cloudscape-design/components/alert';
import Toggle from '@cloudscape-design/components/toggle';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Button from '@cloudscape-design/components/button';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import SkeletonLoader from './SkeletonLoader';
import type { PoolSimulationResponse } from '../types';

interface Props {
  month: string;
  partialMonth: boolean;
}

/** Observed individual cost against a pooled cost for the same usage. */
export default function PoolSimulationPanel({ month, partialMonth }: Props) {
  const { t, formatNumber } = useI18n();
  const [includePending, setIncludePending] = useState(true);
  const [form, setForm] = useState<{ seatPrice: string; creditsPerSeat: string; poolOveragePrice: string } | null>(null);
  const [overrides, setOverrides] = useState<Record<string, string>>({});
  const [data, setData] = useState<PoolSimulationResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const money = useCallback((v: number) => formatNumber(v, { style: 'currency', currency: 'USD' }), [formatNumber]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    get<PoolSimulationResponse>('/api/usage/pool-simulation', {
      month,
      includePending: String(includePending),
      ...overrides,
    })
      .then((r) => {
        if (cancelled) return;
        setData(r);
        setForm((f) =>
          f ?? (r.poolConfig
            ? {
                seatPrice: String(r.poolConfig.seatPrice),
                creditsPerSeat: String(r.poolConfig.creditsPerSeat),
                poolOveragePrice: String(r.poolConfig.poolOveragePricePerCredit),
              }
            : f),
        );
      })
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : t('planUtilization.error')))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [month, includePending, overrides, t]);

  const sim = data && data.current && data.pooled ? data : null;
  const unknown = t('planUtilization.unknown');

  return (
    <Container
      header={
        <Header variant="h2" description={t('planUtilization.sim.description')}>
          {t('planUtilization.sim.title')}
        </Header>
      }
    >
      <SpaceBetween size="l">
        {partialMonth && <Alert type="warning">{t('planUtilization.sim.partialMonth')}</Alert>}
        <Toggle checked={includePending} onChange={({ detail }) => setIncludePending(detail.checked)}>
          {t('planUtilization.sim.includePending')}
        </Toggle>
        {form && (
          <ColumnLayout columns={4}>
            <FormField label={t('planUtilization.sim.seatPrice')}>
              <Input type="number" value={form.seatPrice} onChange={({ detail }) => setForm({ ...form, seatPrice: detail.value })} />
            </FormField>
            <FormField label={t('planUtilization.sim.creditsPerSeat')}>
              <Input type="number" value={form.creditsPerSeat} onChange={({ detail }) => setForm({ ...form, creditsPerSeat: detail.value })} />
            </FormField>
            <FormField label={t('planUtilization.sim.poolOveragePrice')}>
              <Input type="number" value={form.poolOveragePrice} onChange={({ detail }) => setForm({ ...form, poolOveragePrice: detail.value })} />
            </FormField>
            <Box padding={{ top: 'l' }}>
              <Button onClick={() => setOverrides({ ...form })}>{t('planUtilization.sim.apply')}</Button>
            </Box>
          </ColumnLayout>
        )}
        {error && <Alert type="error">{error}</Alert>}
        {loading && !sim && <SkeletonLoader variant="cards" count={4} columns={4} />}
        {sim && sim.current && sim.pooled && (
          <>
            <ColumnLayout columns={4} variant="text-grid">
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.currentCost')}</Box>
                <Box variant="h2">
                  {sim.current.cost === null
                    ? `${money(sim.current.costRange.min)} – ${money(sim.current.costRange.max)}`
                    : money(sim.current.cost)}
                </Box>
                {sim.current.cost === null && <Box color="text-status-inactive">{t('planUtilization.sim.overageUnknown')}</Box>}
              </div>
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.pooledCost')}</Box>
                <Box variant="h2">{money(sim.pooled.totalCost)}</Box>
              </div>
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.delta')}</Box>
                <Box variant="h2">
                  {sim.delta === null || sim.delta === undefined
                    ? `${money(sim.deltaRange?.min ?? 0)} – ${money(sim.deltaRange?.max ?? 0)}`
                    : money(sim.delta)}
                </Box>
                <Box color="text-status-inactive">{t('planUtilization.sim.deltaHint')}</Box>
              </div>
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.seats')}</Box>
                <Box variant="h2">{formatNumber(sim.seats ?? 0)}</Box>
              </div>
            </ColumnLayout>
            <ColumnLayout columns={4} variant="text-grid">
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.capacity')}</Box>
                <Box>{formatNumber(sim.pooled.capacityCredits)}</Box>
              </div>
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.consumed')}</Box>
                <Box>{formatNumber(sim.pooled.consumedCredits)}</Box>
              </div>
              <div>
                <Box variant="awsui-key-label">
                  {sim.pooled.extraCreditsNeeded > 0 ? t('planUtilization.sim.extraNeeded') : t('planUtilization.sim.spare')}
                </Box>
                <Box>
                  {formatNumber(sim.pooled.extraCreditsNeeded > 0 ? sim.pooled.extraCreditsNeeded : sim.pooled.spareCredits)}
                </Box>
              </div>
              <div>
                <Box variant="awsui-key-label">{t('planUtilization.sim.breakEven')}</Box>
                <Box>{sim.pooled.breakEvenCreditsPerSeat === null ? unknown : formatNumber(sim.pooled.breakEvenCreditsPerSeat)}</Box>
              </div>
            </ColumnLayout>
            <Alert type="info" header={t('planUtilization.sim.assumptions')}>
              <ul>
                <li>{t('planUtilization.assume.observedUsageUnchanged')}</li>
                <li>{t('planUtilization.assume.addOnCreditsUnknown')}</li>
                <li>{t('planUtilization.assume.pricesFromConfiguration')}</li>
                {sim.assumptions?.includes('limitsUnknownNotCapped') && (
                  <li>{t('planUtilization.assume.limitsUnknownNotCapped')}</li>
                )}
                {sim.current.cappedUsers > 0 && (
                  <li>{t('planUtilization.assume.capped', { count: sim.current.cappedUsers })}</li>
                )}
                {!sim.current.overageKnown && (
                  <li>{t('planUtilization.assume.overageUnknown', { count: sim.current.unknownOverageUsers })}</li>
                )}
              </ul>
            </Alert>
          </>
        )}
      </SpaceBetween>
    </Container>
  );
}
