import { pageDataPlan, shouldPollConsignment } from './pageDataPlan';
const keys = (path, role = 'Administrator') => pageDataPlan(path, role).map(([key]) => key);
test('dashboard only loads balance data', () => expect(keys('/')).toEqual(['products','consignmentStock','monitoringStock','consignmentDashboard','settings']));
test('all critical menu loads exclude whole history lists', () => {
  for (const path of ['/catat','/temuan-kerusakan','/retur-pemasok','/pengeluaran','/riwayat','/tumpukan','/po','/move-in','/supplier','/penerimaan']) {
    expect(keys(path)).not.toContain('transactions');
    expect(keys(path)).not.toContain('outboundLoads');
    expect(keys(path)).not.toContain('suratJalan');
  }
  expect(keys('/pengeluaran')).toEqual(['stackAllocations','settings']);
  expect(keys('/riwayat')).toEqual(['settings']);
  expect(keys('/po')).toEqual(['purchaseOrders','suppliers','products','settings']);
  expect(keys('/tumpukan')).toContain('stackTreatments');
  expect(keys('/tumpukan')).toContain('consignmentLayoutHistory');
});
test('explicit full refresh stays available, with original permissions', () => {
  expect(keys(null)).toHaveLength(17);
  expect(keys(null, 'Supervisor')).toHaveLength(16);
  expect(keys('/pengguna', 'Supervisor')).not.toContain('users');
  expect(keys('/pengguna')).toContain('users');
  expect(keys('/unknown')).toEqual(['settings']);
});
test('scoped roles never get main warehouse lists', () => {
  for (const role of ['Operator','QC']) {
    expect(pageDataPlan('/', role)).toContainEqual(['products','/product-catalog']);
    expect(keys('/pengeluaran', role)).not.toContain('stackAllocations');
    expect(keys(null, role)).toHaveLength(8);
    expect(keys(null, role)).not.toContain('users');
  }
});
test('consignment polling only on relevant pages', () => {
  for (const path of ['/penerimaan','/pengeluaran','/po','/catat','/riwayat','/supplier']) expect(shouldPollConsignment(path)).toBe(false);
  for (const path of ['/','/tumpukan','/bazar-operasional','/ecom-operasional']) expect(shouldPollConsignment(path)).toBe(true);
});
