import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import { BAND_COLORS, BAND_MERGED_COLOR } from '../utils/planColors';
import StackedBarChart, { type StackBar } from './StackedBarChart';
import { countFor } from './UtilizationByPlanChart';
import type { DrillBucket, PlanUtilizationTier } from '../types';

/** Bands from low to high use (bottom to top of a column); pending is not part of this chart. */
const BANDS_MERGED: DrillBucket[] = ['0-25', '25-50', '50-75', '75+'];
const BANDS_SPLIT: DrillBucket[] = ['0-25', '25-50', '50-75', '75-100', '100+'];

interface Props {
  tiers: PlanUtilizationTier[];
  splitOver100: boolean;
  onDrill: (tier: string, bucket: DrillBucket) => void;
}

/** Vertical stacked bars: one column per plan, stacked by band, count inside each segment, total on top. */
export default function ActiveUsersByBandChart({ tiers, splitOver100, onDrill }: Props) {
  const { t, formatNumber } = useI18n();
  const bands = splitOver100 ? BANDS_SPLIT : BANDS_MERGED;
  const label = (b: DrillBucket) =>
    t(b === '75+' ? 'planUtilization.bucket.75+' : (`planUtilization.bucket.${b}` as never)) as string;
  const color = (b: DrillBucket) => (b === '75+' ? BAND_MERGED_COLOR : BAND_COLORS[b as keyof typeof BAND_COLORS]);

  const bars: StackBar[] = tiers.map((r) => ({
    key: r.tier,
    label: tierDisplayName(r.tier, t),
    segments: bands.map((b) => ({ key: b, label: label(b), value: countFor(r, b), color: color(b) })),
  }));

  return (
    <Container
      header={
        <Header variant="h2" description={t('planUtilization.activeByBand.description')}>
          {t('planUtilization.activeByBand.title')}
        </Header>
      }
    >
      <SpaceBetween size="m">
        <StackedBarChart
          bars={bars}
          orientation="vertical"
          ariaLabel={t('planUtilization.activeByBand.title')}
          formatNumber={formatNumber}
          segmentName={(bar, seg) =>
            t('planUtilization.segmentName', { plan: bar.label, band: seg.label, count: seg.value })}
          onSegmentClick={(bar, seg) => onDrill(bar.key, seg.key as DrillBucket)}
        />
        <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap' }} aria-label={t('planUtilization.bandLegend')} role="list">
          {[...bands].reverse().map((b) => (
            <span key={b} role="listitem" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <span aria-hidden="true" style={{ width: 12, height: 12, borderRadius: 2, background: color(b) }} />
              {label(b)}
            </span>
          ))}
        </div>
      </SpaceBetween>
    </Container>
  );
}
