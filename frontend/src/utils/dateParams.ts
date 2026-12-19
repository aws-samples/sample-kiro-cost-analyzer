import type { DateRangePickerProps } from '@cloudscape-design/components/date-range-picker';

/** Formats a Date as `YYYY-MM-DD` (UTC). */
export function toDateStr(d: Date): string {
  return d.toISOString().slice(0, 10);
}

/**
 * Keeps only the `YYYY-MM-DD` part of a Cloudscape absolute-range value.
 *
 * The date range picker returns absolute values with a time and offset
 * (e.g. `2026-11-01T00:00:00-03:00`). The API only accepts plain dates.
 */
function dateOnly(value: string): string {
  return value.split('T')[0];
}

/**
 * Converts a date range picker value into the `startDate` / `endDate` query
 * parameters (`YYYY-MM-DD`) expected by the backend.
 */
export function getDateParams(dateRange: DateRangePickerProps.Value | null): Record<string, string> {
  const params: Record<string, string> = {};
  if (!dateRange) return params;
  if (dateRange.type === 'absolute') {
    params.startDate = dateOnly(dateRange.startDate);
    params.endDate = dateOnly(dateRange.endDate);
  } else if (dateRange.type === 'relative') {
    const now = new Date();
    const start = new Date(now);
    const amount = dateRange.amount;
    switch (dateRange.unit) {
      case 'day': start.setDate(start.getDate() - amount); break;
      case 'week': start.setDate(start.getDate() - amount * 7); break;
      case 'month': start.setMonth(start.getMonth() - amount); break;
      case 'year': start.setFullYear(start.getFullYear() - amount); break;
    }
    params.startDate = toDateStr(start);
    params.endDate = toDateStr(now);
  }
  return params;
}
