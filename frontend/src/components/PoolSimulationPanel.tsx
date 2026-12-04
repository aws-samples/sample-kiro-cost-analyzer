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
import Select from '@cloudscape-design/components/select';
import BarChart from '@cloudscape-design/components/bar-chart';
import Table from '@cloudscape-design/components/table';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import { formatMonth, tierDisplayName } from '../utils/tierNames';
import SkeletonLoader from './SkeletonLoader';
import type { PoolSimulationResponse } from '../types';

interface Props {
  month: string;
  partialMonth: boolean;
}

const MONTH_CHOICES = [1, 3, 6, 12];

/** "Would this usage cost less on a pool?": a verdict over the last closed months, then the detail. */
export default function PoolSimulationPanel({ month, partialMonth }: Props) {
  const { t, formatNumber, locale } = useI18n();
  const [includePending, setIncludePending] = useState(false);
  const [months, setMonths] = useState(3);
  const [form, setForm] = useState<{ seatPrice: string; creditsPerSeat: string; poolAddOnPrice: string } | null>(null);
  const [overrides, setOverrides] = useState<Record<string, string>>({});
  const [data, setData] = useState<PoolSimulationResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const money = useCallback((v: number) => formatNumber(v, { style: 'currency', currency: 'USD' }), [formatNumber]);
  const monthLabel = useCallback(
    (m: string, partial: boolean) => formatMonth(m, locale, partial ? t('planUtilization.partialShort') : undefined),
    [locale, t],
  );

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    get<PoolSimulationResponse>('/api/usage/pool-simulation', {
      month,
      months: String(months),
      includePending: String(includePending),
      ...overrides,
    })
      .then((r) => {
        if (cancelled) return;
        setData(r);
        setForm((f) =>
          f ?? (r.poolConfig
            ? {
                seatPrice: numText(r.poolConfig.seatPrice),
                creditsPerSeat: numText(r.poolConfig.creditsPerSeat),
                poolAddOnPrice: numText(r.poolConfig.poolAddOnPricePerCredit),
              }
            : f),
        );
      })
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : t('planUtilization.error')))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [month, months, includePending, overrides, t]);

  const avg = data?.average;
  const sel = data?.selected;
  const cfg = data?.poolConfig;
  const verdictText =
    avg?.verdict === 'saves'
      ? t('planUtilization.verdict.saves', { amount: money(avg.amount ?? 0) })
      : avg?.verdict === 'costs'
        ? t('planUtilization.verdict.costs', { amount: money(avg.amount ?? 0) })
        : t('planUtilization.verdict.even');
  const perSeat = sel?.pooled.avgCreditsPerSeat;
  const hasSeats = (sel?.seats ?? 0) > 0;
  // "set–nov/2026" when the months share a year, else both with year.
  const basis = [...(avg?.basisMonths ?? [])];
  const range = (() => {
    if (basis.length === 0) return '';
    const first = monthLabel(basis[0], false);
    const last = monthLabel(basis[basis.length - 1], false);
    if (basis.length === 1) return last;
    return basis[0].slice(0, 4) === basis[basis.length - 1].slice(0, 4)
      ? `${first.replace(/[/\s]\d{4}$/, '')}–${last}`
      : `${first}–${last}`;
  })();
  const numText = (v: number) => formatNumber(v, { useGrouping: false, maximumFractionDigits: 6 });
  const parseNum = (s: string) => s.trim().replace(',', '.');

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
        {error && <Alert type="error">{error}</Alert>}
        {loading && !data && <SkeletonLoader variant="cards" count={3} columns={3} />}

        {data && avg && sel && cfg && (
          <div style={{ opacity: loading ? 0.5 : 1 }} aria-busy={loading}>
            <SpaceBetween size="l">
              <Container>
                <SpaceBetween size="xs">
                  <Box variant="h1" data-testid="verdict" color={avg.verdict === 'saves' ? 'text-status-success' : avg.verdict === 'costs' ? 'text-status-error' : undefined}>
                    {avg.monthsAveraged > 0 ? verdictText : t('planUtilization.verdict.none')}
                  </Box>
                  {avg.monthsAveraged > 0 && (
                    <Box color="text-body-secondary">
                      {t('planUtilization.verdict.basis', {
                        count: avg.monthsAveraged,
                        range,
                        current: money(avg.currentCost ?? 0),
                        pooled: money(avg.pooledCost ?? 0),
                      })}
                      {avg.basisPartial ? ` ${t('planUtilization.verdict.basisPartial')}` : ''}
                    </Box>
                  )}
                </SpaceBetween>
              </Container>

              <SpaceBetween size="xs" direction="horizontal" alignItems="center">
                <Box variant="awsui-key-label">{t('planUtilization.sim.monthsLabel')}</Box>
                <Select
                  selectedOption={{ value: String(months), label: t('planUtilization.sim.monthsOption', { count: months }) }}
                  options={MONTH_CHOICES.map((n) => ({ value: String(n), label: t('planUtilization.sim.monthsOption', { count: n }) }))}
                  onChange={({ detail }) => setMonths(Number(detail.selectedOption.value))}
                  ariaLabel={t('planUtilization.sim.monthsLabel')}
                />
                <Toggle checked={includePending} onChange={({ detail }) => setIncludePending(detail.checked)}>
                  {t('planUtilization.sim.includePending', { price: money(cfg.seatPrice) })}
                </Toggle>
              </SpaceBetween>

              {(data.months?.length ?? 0) > 0 && (
                <BarChart
                  series={[
                    { title: t('planUtilization.sim.currentCost'), type: 'bar', color: '#6b7a8d',
                      data: data.months!.map((m) => ({ x: monthLabel(m.month, m.partial), y: m.currentCost })) },
                    { title: t('planUtilization.sim.pooledCost'), type: 'bar', color: '#e07b00',
                      data: data.months!.map((m) => ({ x: monthLabel(m.month, m.partial), y: m.pooledCost })) },
                  ]}
                  xScaleType="categorical"
                  yTitle={t('planUtilization.sim.chartY')}
                  xTitle={t('planUtilization.sim.chartX')}
                  ariaLabel={t('planUtilization.sim.chartTitle')}
                  yTickFormatter={(v) => money(v)}
                  hideFilter
                  height={220}
                  empty={<Box textAlign="center">{t('planUtilization.empty')}</Box>}
                  noMatch={<Box textAlign="center">{t('common.empty.noMatch')}</Box>}
                />
              )}

              <Box variant="h3">{t('planUtilization.sim.detailTitle', { month: monthLabel(data.month, data.partialMonth) })}</Box>
              <ColumnLayout columns={hasSeats ? 4 : 2} variant="text-grid">
                <div>
                  <Box variant="awsui-key-label">{t('planUtilization.sim.currentCost')}</Box>
                  <Box variant="h2">{money(sel.current.cost)}</Box>
                  <Box color="text-body-secondary">
                    {t('planUtilization.sim.currentParts', { plans: money(sel.current.planCost), over: money(sel.current.overageCost) })}
                  </Box>
                </div>
                <div>
                  <Box variant="awsui-key-label">{t('planUtilization.sim.pooledCost')}</Box>
                  <Box variant="h2">{money(sel.pooled.totalCost)}</Box>
                  <Box color="text-body-secondary">
                    {t('planUtilization.sim.pooledParts', { seats: money(sel.pooled.seatCost), addOn: money(sel.pooled.addOnCost) })}
                  </Box>
                </div>
                {hasSeats && <div>
                  <Box variant="awsui-key-label">{t('planUtilization.sim.capacityVsUse')}</Box>
                  <Box variant="h2">
                    {formatNumber(sel.pooled.consumedCredits)} / {formatNumber(sel.pooled.capacityCredits)}
                  </Box>
                  <Box color="text-body-secondary">
                    {sel.pooled.extraCreditsNeeded > 0
                      ? t('planUtilization.sim.extraNeeded', { credits: formatNumber(sel.pooled.extraCreditsNeeded) })
                      : t('planUtilization.sim.spare', { credits: formatNumber(sel.pooled.spareCredits) })}
                  </Box>
                </div>}
                {hasSeats && <div>
                  <Box variant="awsui-key-label">{t('planUtilization.sim.avgPerSeat')}</Box>
                  <Box variant="h2">
                    {perSeat == null
                      ? t('planUtilization.unknown')
                      : t('planUtilization.sim.avgPerSeatValue', {
                          used: formatNumber(perSeat),
                          included: formatNumber(cfg.creditsPerSeat),
                          pct: formatNumber(perSeat / cfg.creditsPerSeat, { style: 'percent', maximumFractionDigits: 0 }),
                        })}
                  </Box>
                  <Box color="text-body-secondary">{t('planUtilization.sim.seatsCount', { count: sel.seats })}</Box>
                </div>}
              </ColumnLayout>

              <Alert type="info" header={t('planUtilization.sim.ruleTitle')}>
                {t('planUtilization.sim.rule', {
                  seat: money(cfg.seatPrice), credits: formatNumber(cfg.creditsPerSeat), addOn: money(cfg.poolAddOnPricePerCredit),
                })}
              </Alert>

              <Box data-testid="pending-share">
                {sel.pendingShare.seats > 0 ? (
                  <StatusIndicator type={sel.pendingShare.included ? 'warning' : 'info'}>
                    {t(sel.pendingShare.included ? 'planUtilization.sim.pendingIncluded' : 'planUtilization.sim.pendingExcluded', {
                      count: sel.pendingShare.seats,
                      current: money(sel.pendingShare.currentCost),
                      pooled: money(sel.pendingShare.pooledCost),
                    })}
                  </StatusIndicator>
                ) : (
                  t('planUtilization.sim.pendingNone')
                )}
              </Box>

              <Table
                variant="embedded"
                header={<Header variant="h3">{t('planUtilization.sim.byPlanTitle')}</Header>}
                items={sel.perTier}
                trackBy="tier"
                columnDefinitions={[
                  { id: 'plan', header: t('planUtilization.governance.plan'), cell: (r) => tierDisplayName(r.tier, t) },
                  { id: 'seats', header: t('planUtilization.sim.seats'), cell: (r) => formatNumber(r.seats) },
                  { id: 'use', header: t('planUtilization.sim.consumed'), cell: (r) => formatNumber(r.consumedCredits) },
                  {
                    id: 'avg',
                    header: t('planUtilization.sim.avgPerSeat'),
                    cell: (r) => (r.avgCreditsPerSeat == null ? '—' : formatNumber(r.avgCreditsPerSeat)),
                  },
                  { id: 'cost', header: t('planUtilization.sim.currentCost'), cell: (r) => money(r.currentCost) },
                ]}
                empty={<Box textAlign="center">{t('planUtilization.empty')}</Box>}
              />

              <Alert type="info" header={t('planUtilization.sim.assumptions')}>
                <ul>
                  <li>{t('planUtilization.assume.observedUsageUnchanged')}</li>
                  <li>{t('planUtilization.assume.addOnCreditsAssumed')}</li>
                  <li>{t('planUtilization.assume.pricesFromConfiguration')}</li>
                  {sel.current.usersAboveAllowance > 0 && (
                    <li>{t('planUtilization.assume.aboveAllowance', { count: sel.current.usersAboveAllowance })}</li>
                  )}
                </ul>
              </Alert>
            </SpaceBetween>
          </div>
        )}

        {form && (
          <ColumnLayout columns={4}>
            <FormField label={t('planUtilization.sim.seatPrice')}>
              <Input inputMode="decimal" value={form.seatPrice} onChange={({ detail }) => setForm({ ...form, seatPrice: detail.value })} />
            </FormField>
            <FormField label={t('planUtilization.sim.creditsPerSeat')}>
              <Input inputMode="decimal" value={form.creditsPerSeat} onChange={({ detail }) => setForm({ ...form, creditsPerSeat: detail.value })} />
            </FormField>
            <FormField label={t('planUtilization.sim.poolAddOnPrice')}>
              <Input inputMode="decimal" value={form.poolAddOnPrice} onChange={({ detail }) => setForm({ ...form, poolAddOnPrice: detail.value })} />
            </FormField>
            <Box padding={{ top: 'l' }}>
              <Button onClick={() => setOverrides({ seatPrice: parseNum(form.seatPrice), creditsPerSeat: parseNum(form.creditsPerSeat), poolAddOnPrice: parseNum(form.poolAddOnPrice) })}>{t('planUtilization.sim.apply')}</Button>
            </Box>
          </ColumnLayout>
        )}
      </SpaceBetween>
    </Container>
  );
}
