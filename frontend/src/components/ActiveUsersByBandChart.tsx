import BarChart from '@cloudscape-design/components/bar-chart';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Box from '@cloudscape-design/components/box';
import Link from '@cloudscape-design/components/link';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import type { PlanUtilizationTier, UtilizationBucket } from '../types';

const BANDS: UtilizationBucket[] = ['0-25', '25-50', '50-75', '75-100', '100+'];

interface Props {
  tiers: PlanUtilizationTier[];
  onDrill: (tier: string, bucket: UtilizationBucket) => void;
}

/** Vertical stacked bars: one column per plan, stacked by band; pending excluded. */
export default function ActiveUsersByBandChart({ tiers, onDrill }: Props) {
  const { t, formatNumber } = useI18n();
  const label = (b: UtilizationBucket) => t(`planUtilization.bucket.${b}` as never) as string;
  // Cloudscape draws no label above a stack, so the column total goes in the tick.
  const column = (r: PlanUtilizationTier) => `${tierDisplayName(r.tier, t)} (${formatNumber(r.active)})`;
  const byColumn = new Map(tiers.map((r) => [column(r), r.tier]));
  const byBand = new Map(BANDS.map((b) => [label(b), b]));
  const series = BANDS.map((b) => ({
    title: label(b),
    type: 'bar' as const,
    data: tiers.map((r) => ({ x: column(r), y: r.buckets[b] })),
  }));

  return (
    <Container
      header={
        <Header variant="h2" description={t('planUtilization.activeByBand.description')}>
          {t('planUtilization.activeByBand.title')}
        </Header>
      }
    >
      <BarChart
        series={series}
        stackedBars
        xScaleType="categorical"
        xDomain={tiers.map(column)}
        yDomain={[0, Math.max(1, ...tiers.map((r) => r.active))]}
        xTitle={t('planUtilization.activeByBand.xTitle')}
        yTitle={t('planUtilization.activeByBand.yTitle')}
        ariaLabel={t('planUtilization.activeByBand.title')}
        legendTitle={t('planUtilization.bandLegend')}
        height={340}
        detailPopoverSeriesContent={({ series: s, x, y }) => ({
          key: s.title,
          value: (
            <Link
              onFollow={() => {
                const tier = byColumn.get(String(x));
                const band = byBand.get(s.title);
                if (tier && band) onDrill(tier, band);
              }}
            >
              {formatNumber(y)}
            </Link>
          ),
        })}
        empty={<Box textAlign="center">{t('planUtilization.empty')}</Box>}
        noMatch={<Box textAlign="center">{t('common.empty.noMatch')}</Box>}
      />
    </Container>
  );
}
