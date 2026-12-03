import Table from '@cloudscape-design/components/table';
import Header from '@cloudscape-design/components/header';
import Box from '@cloudscape-design/components/box';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import type { PlanUtilizationTier } from '../types';

interface Props {
  tiers: PlanUtilizationTier[];
}

/** People per plan: Total (active + pending), Active, and what the unused plan credits are worth. */
export default function PlanGovernanceTable({ tiers }: Props) {
  const { t, formatNumber } = useI18n();
  const money = (v: number) => formatNumber(v, { style: 'currency', currency: 'USD' });
  return (
    <Table
      variant="container"
      header={
        <Header variant="h2" description={t('planUtilization.governance.description')}>
          {t('planUtilization.governance.title')}
        </Header>
      }
      items={tiers}
      wrapLines
      trackBy="tier"
      columnDefinitions={[
        { id: 'plan', header: t('planUtilization.governance.plan'), cell: (r) => tierDisplayName(r.tier, t) },
        { id: 'total', header: t('planUtilization.governance.total'), cell: (r) => formatNumber(r.total) },
        { id: 'active', header: t('planUtilization.governance.active'), cell: (r) => formatNumber(r.active) },
        { id: 'pending', header: t('planUtilization.governance.pending'), cell: (r) => formatNumber(r.pending) },
        { id: 'allowance', header: t('planUtilization.governance.allowance'), cell: (r) => formatNumber(r.allowanceCredits) },
        {
          id: 'avg',
          header: t('planUtilization.governance.avgUse'),
          cell: (r) =>
            r.avgUtilizationPct === null
              ? '—'
              : formatNumber(r.avgUtilizationPct / 100, { style: 'percent', maximumFractionDigits: 0 }),
        },
        { id: 'unused', header: t('planUtilization.governance.unused'), cell: (r) => formatNumber(r.unusedCredits) },
        { id: 'unusedValue', header: t('planUtilization.governance.unusedValue'), cell: (r) => money(r.unusedValue) },
        { id: 'over', header: t('planUtilization.governance.overage'), cell: (r) => formatNumber(r.overageCredits) },
      ]}
      empty={<Box textAlign="center">{t('planUtilization.empty')}</Box>}
    />
  );
}
