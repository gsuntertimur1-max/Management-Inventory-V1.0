import { pageDataPlan, shouldPollConsignment } from './pageDataPlan';

const keys = (path, role = 'Administrator') => pageDataPlan(path, role).map(([key]) => key);
test('dashboard loads only balances, monitoring and settings', () => {
  expect(keys('/')).toEqual(['products','consignmentStock','monitoringStock','consignmentDashboard','settings']);
  expect(keys('/')).not.toContain('transactions');
  expect(keys('/')).not.toContain('outboundLoads');
});
test('inbound does not load outbound or transaction history', () => {
  expect(keys('/penerimaan')).toEqual(['products','settings']);
});
test('outbound retains complete load and Surat Jalan snapshots', () => {
  expect(keys('/pengeluaran')).toEqual(['outboundLoads','suratJalan','stackAllocations','settings']);
});
test('history retains both complete lists for document and payment totals', () => {
  expect(keys('/riwayat')).toEqual(['transactions','outboundLoads','settings']);
});
test('legacy pages retain original data dependencies and user permissions', () => {
  expect(keys('/po')).toHaveLength(17);
  expect(keys('/po', 'Supervisor')).toHaveLength(16);
  expect(keys(null)).toHaveLength(17);
});
test('scoped roles never get main warehouse lists through route plan', () => {
  for (const role of ['Operator','QC']) {
    expect(pageDataPlan('/', role)).toContainEqual(['products','/product-catalog']);
    expect(keys('/pengeluaran', role)).not.toContain('outboundLoads');
    expect(keys(null, role)).toHaveLength(8);
    expect(keys(null, role)).not.toContain('users');
  }
});
test('unrelated operational pages do not poll consignment', () => {
  expect(shouldPollConsignment('/penerimaan')).toBe(false);
  expect(shouldPollConsignment('/pengeluaran')).toBe(false);
  expect(shouldPollConsignment('/')).toBe(true);
  expect(shouldPollConsignment('/bazar-operasional')).toBe(true);
});
