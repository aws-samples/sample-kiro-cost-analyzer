import { useEffect, useState } from 'react';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Select from '@cloudscape-design/components/select';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Link from '@cloudscape-design/components/link';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import { useNavigate } from 'react-router';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import SkeletonLoader from './SkeletonLoader';
import PlanGovernanceTable from './PlanGovernanceTable';
import UtilizationByPlanChart from './UtilizationByPlanChart';
import ActiveUsersByBandChart from './ActiveUsersByBandChart';
import BucketDrilldownTable from './BucketDrilldownTable';
import PoolSimulationPanel from './PoolSimulationPanel';
import type { DrillBucket, PlanUtilizationResponse } from '../types';

/** "Plan governance" tab: who uses how much of their plan, and what a pool would change. */
export default function PlanGovernanceTab() {
  const { t, formatNumber } = useI18n();
  const navigate = useNavigate();
  const [month, setMonth] = useState<string | null>(null);
  const [data, setData] = useState<PlanUtilizationResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [drill, setDrill] = useState<{ tier: string; bucket: DrillBucket } | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    get<PlanUtilizationResponse>('/api/usage/plan-utilization', month ? { month } : undefined)
      .then((r) => !cancelled && setData(r))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : t('planUtilization.error')))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [month, t]);

  if (error) return <Alert type="error">{error}</Alert>;
  if (!data) return loading ? <SkeletonLoader variant="chart" count={2} /> : null;

  if (!data.pricingConfigured) {
    return (
      <Alert type="info" header={t('planUtilization.noPricing.title')}>
        {t('planUtilization.noPricing.description')}{' '}
        <Link
          href="/settings"
          onFollow={(e) => {
            e.preventDefault();
            navigate('/settings');
          }}
        >
          {t('planUtilization.noPricing.link')}
        </Link>
      </Alert>
    );
  }

  const options = (data.availableMonths.length ? data.availableMonths : [data.month]).map((m) => ({ value: m, label: m }));

  return (
    <SpaceBetween size="l">
      <SpaceBetween size="xs" direction="horizontal" alignItems="center">
        <Box variant="awsui-key-label">{t('planUtilization.month')}</Box>
        <Select
          selectedOption={{ value: data.month, label: data.month }}
          options={options}
          onChange={({ detail }) => setMonth(detail.selectedOption.value ?? null)}
          ariaLabel={t('planUtilization.month')}
        />
      </SpaceBetween>
      {data.partialMonth && <Alert type="warning">{t('planUtilization.partialMonth')}</Alert>}
      <PlanGovernanceTable tiers={data.tiers} />
      <UtilizationByPlanChart tiers={data.tiers} onDrill={(tier, bucket) => setDrill({ tier, bucket })} />
      <ActiveUsersByBandChart tiers={data.tiers} onDrill={(tier, bucket) => setDrill({ tier, bucket })} />
      <Container header={<Header variant="h2">{t('planUtilization.others.title')}</Header>}>
        <ColumnLayout columns={4} variant="text-grid">
          <div>
            <Box variant="awsui-key-label">{t('planUtilization.others.pooled')}</Box>
            <Box>{formatNumber(data.pooled?.users ?? 0)}</Box>
            <Box color="text-status-inactive">
              {t('planUtilization.others.pooledCredits', { credits: formatNumber(data.pooled?.pooledCredits ?? 0) })}
            </Box>
          </div>
          <div>
            <Box variant="awsui-key-label">{t('planUtilization.others.ambiguous')}</Box>
            <Box>{formatNumber(data.ambiguousUsers)}</Box>
          </div>
          <div>
            <Box variant="awsui-key-label">{t('planUtilization.others.unknownTier')}</Box>
            <Box>{formatNumber(data.unknownTier?.users ?? 0)}</Box>
          </div>
          <div>
            <Box variant="awsui-key-label">{t('planUtilization.others.excluded')}</Box>
            <Box>{formatNumber(data.excludedOutOfScope)}</Box>
          </div>
        </ColumnLayout>
        <Box color="text-status-inactive" padding={{ top: 's' }}>{t('planUtilization.pendingNote')}</Box>
      </Container>
      <PoolSimulationPanel month={data.month} partialMonth={data.partialMonth} />
      {drill && (
        <BucketDrilldownTable month={data.month} tier={drill.tier} bucket={drill.bucket} onDismiss={() => setDrill(null)} />
      )}
    </SpaceBetween>
  );
}
