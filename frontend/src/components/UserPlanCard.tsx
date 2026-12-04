import { useEffect, useRef, useState } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Box from '@cloudscape-design/components/box';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import ProgressBar from '@cloudscape-design/components/progress-bar';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import { useLocation } from 'react-router';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import { formatMonth, tierDisplayName } from '../utils/tierNames';
import type { UserPlanHistoryResponse } from '../types';

/**
 * "Plan" card on the user page: allowance, use in the latest month (bar), overage and the
 * last six months. Hidden when the caller may not read plan data (admin only) or none exists.
 */
export default function UserPlanCard({ userId }: { userId: string }) {
  const { t, formatNumber, locale } = useI18n();
  const [data, setData] = useState<UserPlanHistoryResponse | null>(null);
  const ref = useRef<HTMLDivElement>(null);
  const { hash } = useLocation();

  useEffect(() => {
    let cancelled = false;
    get<UserPlanHistoryResponse>('/api/usage/plan-utilization', { userId, months: '6' })
      .then((r) => !cancelled && setData(r))
      .catch(() => !cancelled && setData(null));
    return () => {
      cancelled = true;
    };
  }, [userId]);

  useEffect(() => {
    if (data && hash === '#plan') ref.current?.scrollIntoView?.({ block: 'start' });
  }, [data, hash]);

  if (!data || data.history.length === 0) return null;
  const latest = data.history[0];
  const label = (m: string, partial: boolean) => formatMonth(m, locale, partial ? t('planUtilization.partialShort') : undefined);
  // A pooled user's credits are in pooledCredits; the individual share of a migrating user stays in credits.
  const total = (r: { credits: number; pooledCredits?: number }) => r.credits + (r.pooledCredits ?? 0);
  const pct = (v: number | null) => (v == null ? '—' : formatNumber(v / 100, { style: 'percent', maximumFractionDigits: 0 }));

  return (
    <div ref={ref} id="plan">
      <Container header={<Header variant="h2">{t('userPlan.title')}</Header>}>
        <SpaceBetween size="m">
          <ColumnLayout columns={4} variant="text-grid">
            <div>
              <Box variant="awsui-key-label">{t('userPlan.plan')}</Box>
              <Box>{latest.tier ? tierDisplayName(latest.tier, t) : t('planUtilization.unknown')}</Box>
            </div>
            <div>
              <Box variant="awsui-key-label">{t('usageTable.header.allowance')}</Box>
              <Box>{latest.allowanceCredits == null ? '—' : formatNumber(latest.allowanceCredits)}</Box>
            </div>
            <div>
              <Box variant="awsui-key-label">{t('userPlan.used', { month: label(latest.month, latest.partial) })}</Box>
              <Box>{formatNumber(total(latest))}</Box>
            </div>
            <div>
              <Box variant="awsui-key-label">{t('planUtilization.governance.overage')}</Box>
              <Box>{latest.overageCredits == null ? '—' : formatNumber(latest.overageCredits)}</Box>
            </div>
          </ColumnLayout>
          {latest.utilizationPct != null && (
            <ProgressBar
              value={Math.min(latest.utilizationPct, 100)}
              label={t('userPlan.barLabel')}
              additionalInfo={latest.band ? t(`planUtilization.bucket.${latest.band}`) : undefined}
              resultText={pct(latest.utilizationPct)}
              status="in-progress"
            />
          )}
          <Table
            variant="embedded"
            header={<Header variant="h3">{t('userPlan.history')}</Header>}
            items={data.history}
            trackBy="month"
            columnDefinitions={[
              { id: 'month', header: t('planUtilization.month'), cell: (r) => label(r.month, r.partial) },
              { id: 'plan', header: t('userPlan.plan'), cell: (r) => (r.tier ? tierDisplayName(r.tier, t) : '—') },
              { id: 'credits', header: t('planUtilization.drill.credits'), cell: (r) => formatNumber(total(r)) },
              { id: 'pct', header: t('usageTable.header.planUse'), cell: (r) => (r.pooled ? t('userPlan.pooled') : pct(r.utilizationPct)) },
              { id: 'over', header: t('planUtilization.governance.overage'), cell: (r) => (r.overageCredits == null ? '—' : formatNumber(r.overageCredits)) },
            ]}
          />
        </SpaceBetween>
      </Container>
    </div>
  );
}
