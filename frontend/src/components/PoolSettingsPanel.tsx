import { useEffect, useState } from 'react';
import Form from '@cloudscape-design/components/form';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Button from '@cloudscape-design/components/button';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Alert from '@cloudscape-design/components/alert';
import { get, put, ApiError } from '../api/client';
import { useI18n } from '../i18n/useI18n';
import SkeletonLoader from './SkeletonLoader';
import SaveFeedback from './SaveFeedback';
import type { PoolConfig } from '../types';

type Form = Record<keyof PoolConfig, string>;

/** Saved defaults for the pool simulation (seat price, credits per seat, pool overage). */
export default function PoolSettingsPanel() {
  const { t } = useI18n();
  const [form, setForm] = useState<Form | null>(null);
  const [errors, setErrors] = useState<Partial<Form>>({});
  const [message, setMessage] = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    get<{ config: PoolConfig }>('/api/config/pool-pricing')
      .then(({ config }) =>
        setForm({
          seatPrice: String(config.seatPrice),
          creditsPerSeat: String(config.creditsPerSeat),
          poolOveragePricePerCredit: String(config.poolOveragePricePerCredit),
        }),
      )
      .catch(() => setMessage({ type: 'error', text: t('poolPricing.error') }));
  }, [t]);

  if (!form) {
    return message ? <Alert type="error">{message.text}</Alert> : <SkeletonLoader variant="container" />;
  }

  const save = async () => {
    const errs: Partial<Form> = {};
    (Object.keys(form) as (keyof Form)[]).forEach((k) => {
      const v = parseFloat(form[k]);
      if (isNaN(v) || v <= 0) errs[k] = t('poolPricing.validation.positive');
    });
    setErrors(errs);
    if (Object.keys(errs).length) return;
    setSaving(true);
    setMessage(null);
    try {
      await put('/api/config/pool-pricing', {
        seatPrice: parseFloat(form.seatPrice),
        creditsPerSeat: parseFloat(form.creditsPerSeat),
        poolOveragePricePerCredit: parseFloat(form.poolOveragePricePerCredit),
      });
      setMessage({ type: 'success', text: t('poolPricing.success') });
    } catch (e) {
      setMessage({ type: 'error', text: e instanceof ApiError ? e.message : t('poolPricing.error') });
    } finally {
      setSaving(false);
    }
  };

  const field = (key: keyof Form, label: string) => (
    <FormField label={label} errorText={errors[key]}>
      <Input type="number" inputMode="decimal" value={form[key]} onChange={({ detail }) => setForm({ ...form, [key]: detail.value })} />
    </FormField>
  );

  return (
    <Container header={<Header variant="h2" description={t('poolPricing.description')}>{t('poolPricing.title')}</Header>}>
      <Form
        actions={
          <SpaceBetween size="xs" direction="horizontal">
            <Button variant="primary" onClick={save} loading={saving}>{t('poolPricing.save')}</Button>
            <SaveFeedback result={message} />
          </SpaceBetween>
        }
      >
        <SpaceBetween size="m">
          {field('seatPrice', t('poolPricing.seatPrice'))}
          {field('creditsPerSeat', t('poolPricing.creditsPerSeat'))}
          {field('poolOveragePricePerCredit', t('poolPricing.overagePrice'))}
        </SpaceBetween>
      </Form>
    </Container>
  );
}
