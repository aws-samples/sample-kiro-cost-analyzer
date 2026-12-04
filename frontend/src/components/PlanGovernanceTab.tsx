import { useEffect, useState } from 'react';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Select from '@cloudscape-design/components/select';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Link from '@cloudscape-design/components/link';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { useNavigate } from 'react-router';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import { formatMonth } from '../utils/tierNames';
import SkeletonLoader from './SkeletonLoader';
import PlanGovernanceTable from './PlanGovernanceTable';
import UtilizationByPlanChart from './UtilizationByPlanChart';
import ActiveUsersByBandChart from './ActiveUsersByBandChart';
import BucketDrilldownTable, { type DrillTarget } from './BucketDrilldownTable';
import PoolSimulationPanel from './PoolSimulationPanel';
import type { DrillGroup, PlanUtilizationResponse } from '../types';

/** "Plan governance" tab: who uses how much of their plan, and what a pool would change. */
export default function PlanGovernanceTab() {
  const { t, formatNumber, locale } = useI18n();
  const navigate = useNavigate();
  // null = the server's default (last closed month). The picker shows the choice at once,
  // while the numbers below load.
  const [month, setMonth] = useState<string | null>(null);
  const [data, setData] = useState<PlanUtilizationResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [drill, setDrill] = useState<DrillTarget | null>(null);
  const [splitOver100, setSplitOver100] = useState(false);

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

  const partialLabel = t('planUtilization.partialShort');
  const optionFor = (m: string, partial: boolean) => ({ value: m, label: formatMonth(m, locale, partial ? partialLabel : undefined) });
  const options = (data.availableMonths.length ? data.availableMonths : [{ month: data.month, partial: data.partialMonth }]).map(
    (o) => optionFor(o.month, o.partial),
  );
  const shown = month ?? data.month;
  const shownPartial = data.availableMonths.find((o) => o.month === shown)?.partial ?? data.partialMonth;

  const groupCard = (label: string, users: number, group: DrillGroup, extra?: string) => (
    <div>
      <Box variant="awsui-key-label">{label}</Box>
      {users > 0 ? (
        <Link onFollow={() => setDrill({ kind: 'group', group })}>{formatNumber(users)}</Link>
      ) : (
        <Box>{formatNumber(users)}</Box>
      )}
      {extra && <Box color="text-status-inactive">{extra}</Box>}
    </div>
  );

  return (
    <SpaceBetween size="l">
      <SpaceBetween size="xs" direction="horizontal" alignItems="center">
        <Box variant="awsui-key-label">{t('planUtilization.month')}</Box>
        <Select
          selectedOption={optionFor(shown, shownPartial)}
          options={options}
          onChange={({ detail }) => setMonth(detail.selectedOption.value ?? null)}
          ariaLabel={t('planUtilization.month')}
        />
        {loading && <StatusIndicator type="loading">{t('common.loading')}</StatusIndicator>}
      </SpaceBetween>
      <div style={{ opacity: loading ? 0.5 : 1 }} aria-busy={loading}>
        <SpaceBetween size="l">
          {data.partialMonth && <Alert type="warning">{t('planUtilization.partialMonth')}</Alert>}
          <PlanGovernanceTable tiers={data.tiers} />
          <UtilizationByPlanChart
            tiers={data.tiers}
            splitOver100={splitOver100}
            onSplitChange={setSplitOver100}
            onDrill={(tier, bucket) => setDrill({ kind: 'bucket', tier, bucket })}
          />
          <ActiveUsersByBandChart
            tiers={data.tiers}
            splitOver100={splitOver100}
            onDrill={(tier, bucket) => setDrill({ kind: 'bucket', tier, bucket })}
          />
          <Container header={<Header variant="h2">{t('planUtilization.others.title')}</Header>}>
            <SpaceBetween size="s">
              <ColumnLayout columns={4} variant="text-grid">
                {groupCard(
                  t('planUtilization.others.pooled'),
                  data.pooled?.users ?? 0,
                  'pooled',
                  t('planUtilization.others.pooledCredits', { credits: formatNumber(data.pooled?.pooledCredits ?? 0) }),
                )}
                {groupCard(t('planUtilization.others.ambiguous'), data.ambiguousUsers, 'ambiguous')}
                {groupCard(
                  t('planUtilization.others.unknownTier'),
                  data.unknownTier?.users ?? 0,
                  'unknown',
                  t('planUtilization.others.credits', { credits: formatNumber(data.unknownTier?.credits ?? 0) }),
                )}
                {groupCard(
                  t('planUtilization.others.excluded'),
                  data.excludedOutOfScope,
                  'excluded',
                  t('planUtilization.others.credits', { credits: formatNumber(data.excludedCredits ?? 0) }),
                )}
              </ColumnLayout>
              <Box color="text-status-inactive">{t('planUtilization.pendingNote')}</Box>
            </SpaceBetween>
          </Container>
          <PoolSimulationPanel month={shown} partialMonth={shownPartial} />
        </SpaceBetween>
      </div>
      {drill && <BucketDrilldownTable month={shown} target={drill} onDismiss={() => setDrill(null)} />}
    </SpaceBetween>
  );
}
