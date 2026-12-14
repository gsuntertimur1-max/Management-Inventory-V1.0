import { hasPermission, roleDestination } from './permissions';

const ENDPOINTS = {
  products: '/products', suppliers: '/suppliers', suratJalan: '/surat-jalan',
  outboundLoads: '/outbound-loads', purchaseOrders: '/purchase-orders-v2',
  users: '/users', transactions: '/transactions', stackAllocations: '/stack-allocations',
  stackTreatments: '/stack-treatments', consignmentStock: '/consignment-stock',
  consignmentLayouts: '/consignment-layouts', consignmentLayoutHistory: '/consignment-layout-history',
  consignmentOpnames: '/consignment-opnames', monitoringStock: '/monitoring-stock',
  consignmentDashboard: '/dashboard-consignment-position', supplierReturns: '/supplier-returns',
  settings: '/settings',
};
const SCOPED = ['products', 'consignmentStock', 'consignmentLayouts', 'consignmentLayoutHistory',
  'consignmentOpnames', 'monitoringStock', 'consignmentDashboard', 'settings'];
const CATAT = ['products', 'suppliers', 'purchaseOrders', 'stackAllocations', 'supplierReturns', 'settings'];
const PAGE_KEYS = {
  '/': ['products', 'consignmentStock', 'monitoringStock', 'consignmentDashboard', 'settings'],
  '/produk': ['products', 'suppliers', 'settings'],
  '/import': ['settings'],
  '/tumpukan': ['products', 'stackAllocations', 'stackTreatments', 'consignmentStock', 'consignmentLayouts', 'consignmentLayoutHistory', 'settings'],
  '/fefo': ['settings'],
  '/area-barang-rusak': ['settings'],
  '/opname-gudang': ['settings'],
  '/opname-konsinyasi': ['consignmentStock', 'settings'],
  '/bazar-operasional': ['consignmentLayouts', 'settings'],
  '/bazar-paket': ['settings'],
  '/bazar-nd-eksternal': ['products', 'settings'],
  '/ecom-operasional': ['consignmentLayouts', 'settings'],
  '/pengaturan/marketplace': ['settings'],
  '/marketplace': ['settings'],
  '/catat': CATAT,
  '/temuan-kerusakan': CATAT,
  '/retur-pemasok': CATAT,
  '/mutasi-tumpukan': ['products', 'stackAllocations', 'settings'],
  '/penerimaan': ['products', 'settings'],
  '/selisih-mitra': ['settings'],
  '/pemenuhan-klaim': ['settings'],
  '/dokumen-pengeluaran': ['products', 'settings'],
  '/pengeluaran': ['stackAllocations', 'settings'],
  '/monitoring-so': ['settings'],
  '/koreksi-operasional': ['settings'],
  '/kontrol-integritas': ['settings'],
  '/riwayat': ['settings'],
  '/laporan-operasional': ['settings'],
  '/riwayat-bazar-ecom': ['settings'],
  '/po': ['purchaseOrders', 'suppliers', 'products', 'settings'],
  '/move-in': ['products', 'suppliers', 'settings'],
  '/supplier': ['suppliers', 'products', 'settings'],
  '/antrian': ['settings'],
  '/pengguna': ['users', 'settings'],
  '/pengaturan': ['settings'],
};

export const pageDataPlan = (path, role) => {
  const scoped = Boolean(roleDestination(role));
  let keys = path == null ? (scoped ? SCOPED : Object.keys(ENDPOINTS)) : (PAGE_KEYS[path] || ['settings']);
  if (scoped) keys = keys.filter((key) => SCOPED.includes(key));
  return keys.filter((key) => key !== 'users' || hasPermission(role, 'users'))
    .map((key) => [key, key === 'products' && scoped ? '/product-catalog' : ENDPOINTS[key]]);
};
export const shouldPollConsignment = (path) => ['/', '/tumpukan', '/opname-konsinyasi',
  '/bazar-operasional', '/bazar-paket', '/bazar-nd-eksternal', '/ecom-operasional'].includes(path);
export const isStockEntryPage = (path) => ['/catat', '/temuan-kerusakan', '/retur-pemasok'].includes(path);
