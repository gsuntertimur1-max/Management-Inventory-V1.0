import { mergeCompletedOutbound, completeThenPrint, hasCompleteOutboundSnapshot } from './outboundCompletion';

const saved = { load: { id: 'L1', status: 'Selesai' }, suratJalan: { id: 'SJ1', no: 'SJ/1' } };
const setup = () => {
  const events = [];
  const callbacks = {
    commit: jest.fn(async () => { events.push('commit'); return saved; }),
    onSaved: jest.fn(() => events.push('saved')),
    print: jest.fn(async () => { events.push('print'); }),
    onPrintError: jest.fn(() => events.push('print-error')),
    refresh: jest.fn(async () => { events.push('refresh'); }),
    onRefreshError: jest.fn(() => events.push('refresh-error')),
  };
  return { events, callbacks };
};

test('server-committed load and SJ are merged without altering stock or history', () => {
  const before = { outboundLoads: [{ id: 'L1', status: 'Sedang Dimuat' }, { id: 'L2' }], suratJalan: [], products: [{ stock: 100 }], transactions: [{ id: 'T1' }] };
  const after = mergeCompletedOutbound(before, saved);
  expect(after.outboundLoads).toEqual([saved.load, { id: 'L2' }]);
  expect(after.suratJalan).toEqual([saved.suratJalan]);
  expect(after.products).toBe(before.products);
  expect(after.transactions).toBe(before.transactions);
  expect(mergeCompletedOutbound(after, saved)).toEqual(after);
  expect(mergeCompletedOutbound(after, {}).outboundLoads).toBe(after.outboundLoads);
});

test('print is dispatched before the slow history refresh', async () => {
  const { events, callbacks } = setup();
  await expect(completeThenPrint(callbacks)).resolves.toBe(saved);
  expect(events).toEqual(['commit', 'saved', 'print', 'refresh']);
  expect(callbacks.print).toHaveBeenCalledWith(saved.suratJalan);
  expect(callbacks.commit).toHaveBeenCalledTimes(1);
});

test('refresh failure is not reported as a failed transaction', async () => {
  const { callbacks } = setup();
  callbacks.refresh.mockRejectedValueOnce(new Error('timeout'));
  await expect(completeThenPrint(callbacks)).resolves.toBe(saved);
  expect(callbacks.onRefreshError).toHaveBeenCalledTimes(1);
  expect(callbacks.commit).toHaveBeenCalledTimes(1);
  expect(callbacks.print).toHaveBeenCalledTimes(1);
});

test('PDF failure still refreshes and never retries the commit', async () => {
  const { callbacks } = setup();
  callbacks.print.mockRejectedValueOnce(new Error('PDF failed'));
  await expect(completeThenPrint(callbacks)).resolves.toBe(saved);
  expect(callbacks.onPrintError).toHaveBeenCalledTimes(1);
  expect(callbacks.refresh).toHaveBeenCalledTimes(1);
  expect(callbacks.commit).toHaveBeenCalledTimes(1);
});

test('commit failure never prints or reports success', async () => {
  const { callbacks } = setup();
  callbacks.commit.mockRejectedValueOnce(new Error('rejected'));
  await expect(completeThenPrint(callbacks)).rejects.toThrow('rejected');
  expect(callbacks.onSaved).not.toHaveBeenCalled();
  expect(callbacks.print).not.toHaveBeenCalled();
  expect(callbacks.refresh).not.toHaveBeenCalled();
});

test('missing SJ never prints an invented document', async () => {
  const { callbacks } = setup();
  callbacks.commit.mockResolvedValueOnce({ load: saved.load, suratJalan: null });
  await completeThenPrint(callbacks);
  expect(callbacks.print).not.toHaveBeenCalled();
  expect(callbacks.refresh).toHaveBeenCalledTimes(1);
});

test('post-commit refresh receives the authoritative response', async () => {
  const { callbacks } = setup();
  await completeThenPrint(callbacks);
  expect(callbacks.refresh).toHaveBeenCalledWith(saved);
});

test('only complete and consistent snapshots can skip the history reload', () => {
  expect(hasCompleteOutboundSnapshot(saved)).toBe(true);
  expect(hasCompleteOutboundSnapshot({ ...saved, suratJalan: null })).toBe(false);
  expect(hasCompleteOutboundSnapshot({ ...saved, load: { ...saved.load, surat_jalan_id: 'other' } })).toBe(false);
  expect(hasCompleteOutboundSnapshot({ ...saved, postCommitWarnings: ['repair'] })).toBe(false);
  expect(hasCompleteOutboundSnapshot({ ...saved, load: { ...saved.load, status: 'Sedang Dimuat' } })).toBe(false);
});
