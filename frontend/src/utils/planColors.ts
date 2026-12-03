import type { UtilizationBucket } from '../types';

/** One fixed color per plan, as in the customer dashboard: Pro blue, Pro+ purple, Pro Max pink, Power wine. */
export const PLAN_COLORS: Record<string, string> = {
  PRO: '#3b4fd8',
  PRO_PLUS: '#8a3ffc',
  PRO_MAX: '#d6336c',
  POWER: '#7a1030',
};
const FALLBACK_PLAN_COLOR = '#5f6b7a';

export function planColor(code: string): string {
  return PLAN_COLORS[code] ?? FALLBACK_PLAN_COLOR;
}

/** Sequential palette for utilization bands, light (low use) to dark (high use). Unrelated to the plan colors. */
export const BAND_COLORS: Record<UtilizationBucket, string> = {
  '0-25': '#cfe9ee',
  '25-50': '#8fd0da',
  '50-75': '#4aa8b9',
  '75-100': '#1f7b8d',
  '100+': '#0b4656',
};
/** The merged ">75% to 100%+" band uses the 75-100 shade. */
export const BAND_MERGED_COLOR = BAND_COLORS['75-100'];

/** Readable text color (black or white) for a hex background. */
export function textOn(hex: string): string {
  const n = parseInt(hex.slice(1), 16);
  const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.4 ? '#0f1b2a' : '#ffffff';
}

/** Whole-number axis ticks from 0 up to a value at or above `max` (never fractions of a person). */
export function integerTicks(max: number, maxTicks = 6): number[] {
  const top = Math.max(1, Math.ceil(max));
  const steps = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000, 10000, 100000];
  const step = steps.find((s) => Math.ceil(top / s) <= maxTicks) ?? Math.ceil(top / maxTicks);
  const ticks: number[] = [];
  for (let v = 0; v < top + step; v += step) {
    ticks.push(v);
    if (v >= top) break;
  }
  return ticks;
}
