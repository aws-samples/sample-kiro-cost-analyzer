import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { get } from '../api/client';
import { useEtlStatus } from '../hooks/useEtlStatus';
import { etlStatusDisplay } from '../utils/etlStatus';

vi.mock('../api/client', () => ({ get: vi.fn() }));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.mocked(get).mockReset();
});

it.each([
  ['SUCCESS', 'success', 'dashboard.etl.success'],
  ['ERROR', 'error', 'dashboard.etl.error'],
  ['success', 'success', 'dashboard.etl.success'],
  ['Failed', 'error', 'dashboard.etl.error'],
  ['IN_PROGRESS', 'info', 'dashboard.etl.running'],
  ['NOT_RUN', 'stopped', 'dashboard.etl.noExecution'],
  [null, 'stopped', 'dashboard.etl.noExecution'],
  [undefined, 'stopped', 'dashboard.etl.noExecution'],
])('displays the ETL status %s', (status, type, label) => {
  expect(etlStatusDisplay(status)).toEqual({ type, label });
});

it('polls the visible dashboard, preserves its status on error, and stops on unmount', async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.mocked(get)
    .mockResolvedValueOnce({ etlStatus: {} })
    .mockResolvedValueOnce({ etlStatus: { status: 'SUCCESS' } })
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ etlStatus: { status: 'ERROR' } });
  const { result, unmount } = renderHook(useEtlStatus);
  await act(async () => {});
  expect(result.current.status).toBeNull();

  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(result.current.status).toBe('SUCCESS');
  await act(() => result.current.refresh());
  expect(result.current.status).toBe('SUCCESS');

  hidden.mockReturnValue(true);
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(get).toHaveBeenCalledTimes(3);
  hidden.mockReturnValue(false);
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
  expect(result.current.status).toBe('ERROR');

  unmount();
  await vi.advanceTimersByTimeAsync(60_000);
  document.dispatchEvent(new Event('visibilitychange'));
  expect(get).toHaveBeenCalledTimes(4);
});

it('keeps a manual refresh when an older request finishes later', async () => {
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  let finishInitial!: () => void;
  const initial = new Promise(resolve => {
    finishInitial = () => resolve({ etlStatus: { status: 'SUCCESS' } });
  });
  vi.mocked(get)
    .mockReturnValueOnce(initial)
    .mockResolvedValueOnce({ etlStatus: { status: 'ERROR' } });
  const { result } = renderHook(useEtlStatus);
  await act(() => result.current.refresh());
  await act(async () => { finishInitial(); });
  expect(result.current.status).toBe('ERROR');
});
