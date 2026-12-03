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
