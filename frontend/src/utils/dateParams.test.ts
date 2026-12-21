import { describe, it, expect, vi, afterEach } from 'vitest';
import fc from 'fast-check';
import { getDateParams } from './dateParams';

const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

describe('getDateParams', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('returns no params when there is no range', () => {
    expect(getDateParams(null)).toEqual({});
  });

  it('strips time and offset from an absolute range', () => {
    expect(
      getDateParams({
        type: 'absolute',
        startDate: '2026-11-01T00:00:00-03:00',
        endDate: '2026-11-30T23:59:59-03:00',
      }),
    ).toEqual({ startDate: '2026-11-01', endDate: '2026-11-30' });
  });

  it('keeps a date-only absolute range unchanged', () => {
    expect(
      getDateParams({ type: 'absolute', startDate: '2026-11-01', endDate: '2026-11-30' }),
    ).toEqual({ startDate: '2026-11-01', endDate: '2026-11-30' });
  });

  it('builds YYYY-MM-DD params for a relative range', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-19T12:00:00Z'));
    expect(getDateParams({ type: 'relative', amount: 30, unit: 'day' })).toEqual({
      startDate: '2026-11-19',
      endDate: '2026-12-19',
    });
  });

  it('always emits plain dates for any absolute value the picker can return', () => {
    const isoDate = fc
      .date({ min: new Date('2020-01-01T00:00:00Z'), max: new Date('2035-12-31T00:00:00Z'), noInvalidDate: true })
      .map((d) => d.toISOString().slice(0, 10));
    const time = fc.constantFrom('', 'T00:00:00', 'T23:59:59', 'T12:34:56-03:00', 'T00:00:00+01:00', 'T00:00:00Z');
    fc.assert(
      fc.property(isoDate, time, isoDate, time, (sd, st, ed, et) => {
        const params = getDateParams({ type: 'absolute', startDate: sd + st, endDate: ed + et });
        expect(params.startDate).toMatch(DATE_ONLY);
        expect(params.endDate).toMatch(DATE_ONLY);
        expect(params.startDate).toBe(sd);
        expect(params.endDate).toBe(ed);
      }),
      { numRuns: 100 },
    );
  });
});
