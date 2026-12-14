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
const DASHBOARD = ['products', 'consignmentStock', 'monitoringStock', 'consignmentDashboard', 'settings'];
const MAIN_PAGES = {
  '/penerimaan': ['products', 'settings'],
  '/pengeluaran': ['outboundLoads', 'suratJalan', 'stackAllocations', 'settings'],
  '/produk': ['products', 'suppliers', 'settings'],
  '/riwayat': ['transactions', 'outboundLoads', 'settings'],
  '/antrian': ['settings'],
};

// Unreviewed pages keep the legacy full data contract. A null path explicitly
// requests the full refresh (import/reset and existing mutation callers).
export const pageDataPlan = (path, role) => {
  const scoped = Boolean(roleDestination(role));
  let keys = path === '/' ? DASHBOARD
    : scoped ? SCOPED : (MAIN_PAGES[path] || Object.keys(ENDPOINTS));
  if (scoped) keys = keys.filter((key) => SCOPED.includes(key));
  return keys.filter((key) => key !== 'users' || hasPermission(role, 'users'))
    .map((key) => [key, key === 'products' && scoped ? '/product-catalog' : ENDPOINTS[key]]);
};
export const shouldPollConsignment = (path) => Boolean(path)
  && !['/penerimaan', '/pengeluaran', '/produk', '/riwayat', '/antrian'].includes(path);
