import { useEffect, useState } from 'react';
import api from './api';

// Page state remains local: a paginated result never replaces global totals or
// the complete source list used by other operations. Ignore superseded requests.
export const usePagedRead = (url, params, { refreshKey = 0, paused = false, pollMs = 0 } = {}) => {
  const paramsKey = JSON.stringify(params);
  const key = JSON.stringify([paramsKey, refreshKey]);
  const [result, setResult] = useState({ key: null, status: 'loading', items: [], total: 0, suratJalan: [] });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (paused) return undefined;
    let disposed = false;
    let controller = null;
    const read = async () => {
      if (disposed || controller) return;
      const request = new AbortController();
      controller = request;
      setResult(previous => previous.key === key && previous.status === 'ready' ? previous : { key, status: 'loading', items: [], total: 0, suratJalan: [] });
      try {
        const { data } = await api.get(url, { params: JSON.parse(paramsKey), signal: request.signal });
        if (!disposed && !request.signal.aborted) {
          if (!Array.isArray(data?.items) || !Number.isFinite(data?.total)) throw new Error('Invalid page response');
          setResult({ key, status: 'ready', items: data.items, total: data.total, suratJalan: data.suratJalan || [] });
        }
      } catch (error) {
        if (!disposed && !request.signal.aborted) setResult({ key, status: 'error', items: [], total: 0, suratJalan: [] });
      } finally { if (controller === request) controller = null; }
    };
    const initial = window.setTimeout(read, 180);
    const poll = () => { if (document.visibilityState === 'visible' && navigator.onLine) read(); };
    const timer = pollMs ? window.setInterval(poll, pollMs) : null;
    if (pollMs) {
      window.addEventListener('online', poll);
      document.addEventListener('visibilitychange', poll);
    }
    return () => {
      disposed = true;
      controller?.abort();
      window.clearTimeout(initial);
      if (timer) window.clearInterval(timer);
      window.removeEventListener('online', poll);
      document.removeEventListener('visibilitychange', poll);
    };
  }, [url, key, paramsKey, attempt, paused, pollMs]);
  const current = result.key === key ? result : { status: 'loading', items: [], total: 0, suratJalan: [] };
  return { ...current, reload: () => setAttempt(value => value + 1) };
};
