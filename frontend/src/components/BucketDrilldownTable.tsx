import { useEffect, useState } from 'react';
import Modal from '@cloudscape-design/components/modal';
import Table from '@cloudscape-design/components/table';
import Link from '@cloudscape-design/components/link';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';
import { useNavigate } from 'react-router';
import { get } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import { tierDisplayName } from '../utils/tierNames';
import type { BucketUser, BucketUsersResponse, DrillBucket } from '../types';

interface Props {
  month: string;
  tier: string;
  bucket: DrillBucket;
  onDismiss: () => void;
}

/** Users of one plan and bucket, fetched on demand. */
export default function BucketDrilldownTable({ month, tier, bucket, onDismiss }: Props) {
  const { t, formatNumber } = useI18n();
  const navigate = useNavigate();
  const [users, setUsers] = useState<BucketUser[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setUsers(null);
    setError(null);
    get<BucketUsersResponse>('/api/usage/plan-utilization', { month, tier, bucket })
      .then((r) => !cancelled && setUsers(r.users))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : t('planUtilization.error')));
    return () => {
      cancelled = true;
    };
  }, [month, tier, bucket, t]);

  return (
    <Modal
      visible
      size="large"
      onDismiss={onDismiss}
      header={`${tierDisplayName(tier, t)} · ${t(`planUtilization.bucket.${bucket}` as never)}`}
    >
      <Table
        variant="embedded"
        loading={users === null && !error}
        loadingText={t('common.loading.chart')}
        items={users ?? []}
        trackBy="userId"
        columnDefinitions={[
          {
            id: 'user',
            header: t('planUtilization.drill.user'),
            cell: (u) => (
              <Link
                href={`/user/${u.userId}`}
                onFollow={(e) => {
                  e.preventDefault();
                  navigate(`/user/${u.userId}`);
                }}
              >
                {u.displayName}
              </Link>
            ),
          },
          { id: 'credits', header: t('planUtilization.drill.credits'), cell: (u) => formatNumber(u.credits) },
          {
            id: 'pct',
            header: t('planUtilization.drill.utilization'),
            cell: (u) => formatNumber(u.utilizationPct / 100, { style: 'percent', maximumFractionDigits: 1 }),
          },
          {
            id: 'limit',
            header: t('planUtilization.drill.limit'),
            cell: (u) => (u.usageLimit === null ? t('planUtilization.unknown') : formatNumber(u.usageLimit)),
          },
          {
            id: 'changed',
            header: t('planUtilization.drill.tierChanged'),
            cell: (u) => (u.tierChanged ? <Badge color="blue">{t('planUtilization.drill.tierChanged')}</Badge> : null),
          },
        ]}
        empty={<Box textAlign="center">{error ?? t('planUtilization.empty')}</Box>}
      />
    </Modal>
  );
}
