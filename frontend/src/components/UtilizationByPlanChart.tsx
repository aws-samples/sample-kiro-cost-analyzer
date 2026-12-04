import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Box from '@cloudscape-design/components/box';
import Link from '@cloudscape-design/components/link';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Table from '@cloudscape-design/components/table';
import Toggle from '@cloudscape-design/components/toggle';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import { planColor } from '../utils/planColors';
import StackedBarChart, { type StackBar } from './StackedBarChart';
import type { DrillBucket, PlanUtilizationTier } from '../types';

/** Rows top to bottom: highest utilization first, pending last. `75+` is 75-100 and 100+ together. */
export const ROWS_MERGED: DrillBucket[] = ['75+', '50-75', '25-50', '0-25', 'pending'];
export const ROWS_SPLIT: DrillBucket[] = ['100+', '75-100', '50-75', '25-50', '0-25', 'pending'];

export function countFor(t: PlanUtilizationTier, b: DrillBucket): number {
  if (b === 'pending') return t.pending;
  if (b === '75+') return t.buckets['75-100'] + t.buckets['100+'];
  return t.buckets[b];
}

interface Props {
  tiers: PlanUtilizationTier[];
  splitOver100: boolean;
  onSplitChange: (split: boolean) => void;
  onDrill: (tier: string, bucket: DrillBucket) => void;
}

/** Horizontal stacked bars: one row per bucket, stacked by plan, count inside each segment. */
export default function UtilizationByPlanChart({ tiers, splitOver100, onSplitChange, onDrill }: Props) {
  const { t, formatNumber } = useI18n();
  const rows = splitOver100 ? ROWS_SPLIT : ROWS_MERGED;
  const label = (b: DrillBucket) =>
    t(b === '75+' ? 'planUtilization.bucket.75+' : (`planUtilization.bucket.${b}` as never)) as string;
  const name = (code: string) => tierDisplayName(code, t);

  const bars: StackBar[] = rows.map((b) => ({
    key: b,
    label: label(b),
    segments: tiers.map((r) => ({ key: r.tier, label: name(r.tier), value: countFor(r, b), color: planColor(r.tier) })),
  }));

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={t('planUtilization.byPlan.description')}
          actions={
            <Toggle checked={splitOver100} onChange={({ detail }) => onSplitChange(detail.checked)}>
              {t('planUtilization.splitOver100')}
            </Toggle>
          }
        >
          {t('planUtilization.byPlan.title')}
        </Header>
      }
    >
      <SpaceBetween size="m">
        <StackedBarChart
          bars={bars}
          orientation="horizontal"
          ariaLabel={t('planUtilization.byPlan.title')}
          formatNumber={formatNumber}
          segmentName={(bar, seg) =>
            t('planUtilization.segmentName', { plan: seg.label, band: bar.label, count: seg.value })}
          onSegmentClick={(bar, seg) => onDrill(seg.key, bar.key as DrillBucket)}
        />
        <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap' }} aria-label={t('planUtilization.legend')} role="list">
          {tiers.map((r) => (
            <span key={r.tier} role="listitem" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <span aria-hidden="true" style={{ width: 12, height: 12, borderRadius: 2, background: planColor(r.tier) }} />
              {name(r.tier)}
            </span>
          ))}
        </div>
        <ExpandableSection headerText={t('planUtilization.dataTable')} variant="footer">
          <Table
            variant="embedded"
            items={rows}
            trackBy={(b) => b}
            columnDefinitions={[
              { id: 'bucket', header: t('planUtilization.bucketColumn'), cell: (b) => label(b) },
              ...tiers.map((r) => ({
                id: r.tier,
                header: name(r.tier),
                cell: (b: DrillBucket) => {
                  const n = countFor(r, b);
                  // An empty cell is plain text, never a link to an empty list.
                  return n > 0 ? <Link onFollow={() => onDrill(r.tier, b)}>{formatNumber(n)}</Link> : formatNumber(n);
                },
              })),
            ]}
            empty={<Box textAlign="center">{t('planUtilization.empty')}</Box>}
          />
        </ExpandableSection>
      </SpaceBetween>
    </Container>
  );
}
