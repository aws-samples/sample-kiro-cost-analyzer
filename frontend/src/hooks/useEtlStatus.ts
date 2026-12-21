import { useCallback, useEffect, useRef, useState } from 'react';
import { get } from '../api/client';
import type { AppConfig } from '../types';

export function useEtlStatus() {
  // An absent response hides the badge. A successful empty response means no run.
  const [status, setStatus] = useState<string | null>();
  const latestRequest = useRef<Promise<AppConfig> | null>(null);

  const refresh = useCallback(async () => {
    const request = get<AppConfig>('/api/config');
    latestRequest.current = request;
    try {
      const config = await request;
      if (request === latestRequest.current) setStatus(config.etlStatus?.status ?? null);
    } catch {
      // Keep the last known status until a subsequent refresh succeeds.
    }
  }, []);

  useEffect(() => {
    const refreshWhenVisible = () => {
      if (!document.hidden) void refresh();
    };
    refreshWhenVisible();
    const timer = window.setInterval(refreshWhenVisible, 60_000);
    document.addEventListener('visibilitychange', refreshWhenVisible);
    return () => {
      latestRequest.current = null;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refreshWhenVisible);
    };
  }, [refresh]);

  return { status, refresh };
}
