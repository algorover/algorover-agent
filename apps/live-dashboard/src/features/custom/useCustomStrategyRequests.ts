import { useCallback, useEffect, useRef, useState } from "react";

export function useCustomStrategyRequests() {
  const requests = useRef({ generation: 0, writing: false, active: true, pendingRead: false });
  const [busy, setBusy] = useState(false);
  const [refreshEpoch, setRefreshEpoch] = useState(0);
  const invalidate = useCallback(() => { requests.current.generation += 1; }, []);

  useEffect(() => {
    const state = requests.current;
    state.active = true;
    return () => {
      state.active = false;
      state.generation += 1;
    };
  }, []);

  const beginRead = useCallback((afterWrite = false) => {
    if (!requests.current.active) return null;
    if (requests.current.writing && !afterWrite) {
      requests.current.pendingRead = true;
      return null;
    }
    requests.current.pendingRead = false;
    const generation = ++requests.current.generation;
    return () => requests.current.active && generation === requests.current.generation;
  }, []);

  const beginWrite = useCallback(() => {
    if (!requests.current.active || requests.current.writing) return false;
    requests.current.writing = true;
    invalidate();
    setBusy(true);
    return true;
  }, [invalidate]);

  const finishWrite = useCallback(() => {
    requests.current.writing = false;
    if (requests.current.active) {
      setBusy(false);
      if (requests.current.pendingRead) setRefreshEpoch((epoch) => epoch + 1);
    }
  }, []);

  return { busy, refreshEpoch, beginRead, beginWrite, finishWrite, invalidate };
}
