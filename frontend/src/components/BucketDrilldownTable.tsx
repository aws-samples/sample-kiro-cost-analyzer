import { useEffect, useState } from 'react';
import Modal from '@cloudscape-design/components/modal';
import Table from '@cloudscape-design/components/table';
import Link from '@cloudscape-design/components/link';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useNavigate } from 'react-router';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import type { BucketUser, BucketUsersResponse, DrillBucket, DrillGroup } from '../types';

export type DrillTarget =
  | { kind: 'bucket'; tier: string; bucket: DrillBucket }
  | { kind: 'group'; group: DrillGroup };

interface Props {
  month: string;
  target: DrillTarget;
  onDismiss: () => void;
}

/** Users of one plan and bucket, or of a group left out of the charts. Fetched on demand. */
export default function BucketDrilldownTable({ month, target, onDismiss }: Props) {
  const { t, formatNumber } = useI18n();
  const navigate = useNavigate();
  const [users, setUsers] = useState<BucketUser[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const key = target.kind === 'bucket' ? `${target.tier}|${target.bucket}` : target.group;
  useEffect(() => {
    let cancelled = false;
    setUsers(null);
    setError(null);
    const params: Record<string, string> =
      target.kind === 'bucket'
        ? { month, tier: target.tier, bucket: target.bucket }
        : { month, group: target.group };
    get<BucketUsersResponse>('/api/usage/plan-utilization', params)
      .then((r) => !cancelled && setUsers(r.users))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : t('planUtilization.error')));
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [month, key, t]);

  const isPending = target.kind === 'bucket' && target.bucket === 'pending';
  const header =
    target.kind === 'bucket'
      ? `${tierDisplayName(target.tier, t)} · ${t(
          target.bucket === '75+' ? 'planUtilization.bucket.75+' : (`planUtilization.bucket.${target.bucket}` as never),
        )}`
      : t(`planUtilization.group.${target.group}` as never);
  const open = (id: string) => navigate(`/user/${id}#plan`);
  const hasSuggestion = (users ?? []).some((u) => u.suggestedTier);

  return (
    <Modal visible size="large" onDismiss={onDismiss} header={header}>
      <SpaceBetween size="s">
        <Table
          variant="embedded"
          loading={users === null && !error}
          loadingText={t('common.loading')}
          items={users ?? []}
          trackBy="userId"
          columnDefinitions={[
            {
              id: 'user',
              header: t('planUtilization.drill.user'),
              cell: (u) => (
                <Link
                  href={`/user/${u.userId}#plan`}
                  onFollow={(e) => {
                    e.preventDefault();
                    open(u.userId);
                  }}
                >
                  {u.displayName}
                </Link>
              ),
            },
            ...(target.kind === 'group'
              ? [{ id: 'tier', header: t('planUtilization.drill.plan'), cell: (u: BucketUser) => (u.tier ? tierDisplayName(u.tier, t) : t('planUtilization.unknown')) }]
              : []),
            ...(isPending
              ? [
                  { id: 'last', header: t('planUtilization.drill.lastUse'), cell: (u: BucketUser) => u.lastUseMonth ?? t('planUtilization.unknown') },
                  {
                    id: 'since',
                    header: t('planUtilization.drill.monthsSince'),
                    cell: (u: BucketUser) =>
                      u.monthsSinceLastUse == null ? t('planUtilization.unknown') : t('planUtilization.drill.monthsAgo', { count: u.monthsSinceLastUse }),
                  },
                ]
              : [
                  { id: 'credits', header: t('planUtilization.drill.credits'), cell: (u: BucketUser) => formatNumber(u.credits, { maximumFractionDigits: 2 }) },
                ]),
            ...(target.kind === 'bucket' && !isPending
              ? [
                  {
                    id: 'pct',
                    header: t('planUtilization.drill.utilization'),
                    cell: (u: BucketUser) =>
                      formatNumber((u.utilizationPct ?? 0) / 100, { style: 'percent', maximumFractionDigits: 1 }),
                  },
                ]
              : []),
            {
              id: 'limit',
              header: t('planUtilization.drill.limit'),
              cell: (u) => (u.usageLimit === null ? t('planUtilization.unknown') : formatNumber(u.usageLimit)),
            },
            ...(hasSuggestion
              ? [
                  {
                    id: 'suggest',
                    header: t('planUtilization.drill.suggested'),
                    cell: (u: BucketUser) =>
                      u.suggestedTier
                        ? t('planUtilization.drill.suggestedValue', {
                            plan: tierDisplayName(u.suggestedTier, t),
                            saving: formatNumber(u.monthlySaving ?? 0, { style: 'currency', currency: 'USD' }),
                          })
                        : '—',
                  },
                ]
              : []),
            {
              id: 'changed',
              header: t('planUtilization.drill.tierChanged'),
              cell: (u) => (u.tierChanged ? <Badge color="blue">{t('planUtilization.drill.tierChanged')}</Badge> : null),
            },
          ]}
          empty={<Box textAlign="center">{error ?? t('planUtilization.drill.empty')}</Box>}
        />
        {hasSuggestion && <Box color="text-body-secondary">{t('planUtilization.drill.suggestionNote')}</Box>}
        {hasSuggestion && (
          <Link
            href="/?tab=recommendations"
            onFollow={(e) => {
              e.preventDefault();
              navigate('/?tab=recommendations');
            }}
          >
            {t('planUtilization.drill.recommendationsLink')}
          </Link>
        )}
      </SpaceBetween>
    </Modal>
  );
}
