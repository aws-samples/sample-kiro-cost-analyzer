import type { TFunction } from 'i18next';

const KNOWN = ['PRO', 'PRO_PLUS', 'PRO_MAX', 'POWER', 'POOLING'] as const;

/** Normalize a tier code the way the backend does: `Pro Max` -> `PRO_MAX`. */
export function normalizeTierCode(raw: string): string {
  return raw
    .trim()
    .toUpperCase()
    .replace(/\+/g, '_PLUS')
    .replace(/[\s_-]+/g, '_')
    .replace(/^_|_$/g, '');
}

/** Localized display name for a tier code; an unknown code is shown as received. */
export function tierDisplayName(code: string, t: TFunction): string {
  const norm = normalizeTierCode(code);
  return (KNOWN as readonly string[]).includes(norm)
    ? (t(`planUtilization.tier.${norm}` as never) as string)
    : code;
}

/** "nov/2026" (pt-BR) or "Nov 2026" (en) for a `YYYY-MM` month, with a "(partial)" suffix when it is in progress. */
export function formatMonth(month: string, locale: string, partialLabel?: string): string {
  const d = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)) - 1, 1));
  const text = new Intl.DateTimeFormat(locale, { month: 'short', year: 'numeric', timeZone: 'UTC' }).format(d);
  const label = locale.startsWith('pt')
    ? text.replace(/\.?\s+de\s+/, '/').replace(/\.$/, '')
    : text;
  return partialLabel ? `${label} (${partialLabel})` : label;
}
