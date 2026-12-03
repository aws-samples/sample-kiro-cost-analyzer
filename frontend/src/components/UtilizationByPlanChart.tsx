import BarChart from '@cloudscape-design/components/bar-chart';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Box from '@cloudscape-design/components/box';
import Link from '@cloudscape-design/components/link';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Table from '@cloudscape-design/components/table';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import type { DrillBucket, PlanUtilizationTier } from '../types';

/** Rows top to bottom: highest utilization first, pending last. */
export const ROW_ORDER: DrillBucket[] = ['100+', '75-100', '50-75', '25-50', '0-25', 'pending'];

interface Props {
  tiers: PlanUtilizationTier[];
  onDrill: (tier: string, bucket: DrillBucket) => void;
}

const count = (t: PlanUtilizationTier, b: DrillBucket) => (b === 'pending' ? t.pending : t.buckets[b]);

/** Horizontal stacked bars: one row per bucket, stacked by plan. */
export default function UtilizationByPlanChart({ tiers, onDrill }: Props) {
  const { t, formatNumber } = useI18n();
  const label = (b: DrillBucket) => t(`planUtilization.bucket.${b}` as never) as string;
  const names = new Map(tiers.map((r) => [tierDisplayName(r.tier, t), r.tier]));
  const series = tiers.map((r) => ({
    title: tierDisplayName(r.tier, t),
    type: 'bar' as const,
    data: ROW_ORDER.map((b) => ({ x: label(b), y: count(r, b) })),
  }));
  const rowKey = new Map(ROW_ORDER.map((b) => [label(b), b]));

  return (
    <Container
      header={
        <Header variant="h2" description={t('planUtilization.byPlan.description')}>
          {t('planUtilization.byPlan.title')}
        </Header>
      }
    >
      <BarChart
        series={series}
        stackedBars
        horizontalBars
        xScaleType="categorical"
        xDomain={ROW_ORDER.map(label)}
        yDomain={[0, Math.max(1, ...ROW_ORDER.map((b) => tiers.reduce((s, r) => s + count(r, b), 0)))]}
        xTitle={t('planUtilization.byPlan.xTitle')}
        yTitle={t('planUtilization.byPlan.yTitle')}
        ariaLabel={t('planUtilization.byPlan.title')}
        legendTitle={t('planUtilization.legend')}
        height={340}
        detailPopoverSeriesContent={({ series: s, x, y }) => ({
          key: s.title,
          value: (
            <Link
              onFollow={() => {
                const tier = names.get(s.title);
                const bucket = rowKey.get(String(x));
                if (tier && bucket) onDrill(tier, bucket);
              }}
            >
              {formatNumber(y)}
            </Link>
          ),
        })}
        empty={<Box textAlign="center">{t('planUtilization.empty')}</Box>}
        noMatch={<Box textAlign="center">{t('common.empty.noMatch')}</Box>}
      />
      <ExpandableSection headerText={t('planUtilization.dataTable')} variant="footer">
        <Table
          variant="embedded"
          items={ROW_ORDER}
          trackBy={(b) => b}
          columnDefinitions={[
            { id: 'bucket', header: t('planUtilization.bucketColumn'), cell: (b) => label(b) },
            ...tiers.map((r) => ({
              id: r.tier,
              header: tierDisplayName(r.tier, t),
              cell: (b: DrillBucket) => (
                <Link onFollow={() => onDrill(r.tier, b)}>{formatNumber(count(r, b))}</Link>
              ),
            })),
          ]}
        />
      </ExpandableSection>
    </Container>
  );
}
