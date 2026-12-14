// Authoritative server response; never recalculate stock or issue another POST.
const upsert = (rows, row) => {
  if (!row?.id) return rows;
  const list = Array.isArray(rows) ? rows : [];
  return list.some((item) => item.id === row.id)
    ? list.map((item) => item.id === row.id ? row : item)
    : [row, ...list];
};

export const mergeCompletedOutbound = (state, result) => ({
  ...state,
  outboundLoads: upsert(state.outboundLoads, result?.load),
  suratJalan: upsert(state.suratJalan, result?.suratJalan),
});

export const hasCompleteOutboundSnapshot = (result) => Boolean(result?.load?.id && result.load.status === 'Selesai' && result?.suratJalan?.id && (!result.load.surat_jalan_id || result.load.surat_jalan_id === result.suratJalan.id) && !result.postCommitWarnings?.length);

// Only the commit can fail the completion itself. PDF and refresh are distinct
// post-commit actions. Keep the original full refresh after dispatching print.
export const completeThenPrint = async ({ commit, onSaved, print, onPrintError, refresh, onRefreshError }) => {
  const result = await commit();
  onSaved(result);
  if (result?.suratJalan?.id) {
    try {
      await print(result.suratJalan);
    } catch (error) {
      onPrintError(error);
    }
  }
  try {
    await refresh(result);
  } catch (error) {
    onRefreshError(error);
  }
  return result;
};
