import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import api, { setToken, apiError } from '../lib/api';
import { hasPermission, roleDestination, roleLabel } from '../lib/permissions';
import { DEFAULT_CATEGORIES } from '../mock';
import { mergeCompletedOutbound, hasCompleteOutboundSnapshot } from '../lib/outboundCompletion';
import { toast } from 'sonner';
import { pageDataPlan, shouldPollConsignment, isStockEntryPage } from '../lib/pageDataPlan';

const DataContext = createContext(null);
export const useData = () => useContext(DataContext);

const DEFAULT_SETTINGS = {
  warehouse: 'Gudang Sunter Timur I & II',
  address: 'Jl. Sunter Agung, Jakarta Utara',
  categories: DEFAULT_CATEGORIES,
  lowAlert: true,
  expAlert: true,
  autoQueue: true,
};

const EMPTY = {
  products: [],
  suppliers: [],
  suratJalan: [],
  outboundLoads: [],
  purchaseOrders: [],
  users: [],
  transactions: [],
  stackAllocations: [],
  stackTreatments: [],
  consignmentStock: [],
  consignmentLayouts: [],
  consignmentLayoutHistory: [],
  consignmentOpnames: [],
  monitoringStock: [],
  consignmentDashboard: null,
  supplierReturns: [],
  settings: DEFAULT_SETTINGS,
};

export const DataProvider = ({ children }) => {
  const [user, setUser] = useState(null);
  const [checking, setChecking] = useState(true);
  const [state, setState] = useState(EMPTY);
  const [theme, setThemeState] = useState(() => localStorage.getItem('bulog_theme') || 'dark');
  const [consignmentLastSync, setConsignmentLastSync] = useState(null);
  const [consignmentSyncing, setConsignmentSyncing] = useState(false);
  const consignmentSyncInFlight = useRef(false);
  const outboundSnapshotVersion = useRef(0);
  const [dashboardPreview, setDashboardPreview] = useState(null);
  const [initialDataReady, setInitialDataReady] = useState(false);
  const [initialDataError, setInitialDataError] = useState(false);
  const fetchAllVersion = useRef(0);
  const initialDataReadyRef = useRef(false);
  const sessionVersion = useRef(0);
  const [activeRoute, setActiveRoute] = useState(null);
  const activeRouteRef = useRef(null);
  const [outboundRevision, setOutboundRevision] = useState(0);

  const setTheme = useCallback((nextTheme) => {
    setThemeState(nextTheme === 'light' ? 'light' : 'dark');
  }, []);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem('bulog_theme', theme);
  }, [theme]);

  const loadData = useCallback(async (path, signal) => {
    const version = ++fetchAllVersion.current;
    const session = sessionVersion.current;
    const snapshotVersion = outboundSnapshotVersion.current;
    const isCurrent = () => !signal?.aborted && version === fetchAllVersion.current && session === sessionVersion.current;
    setInitialDataError(false);
    try {
      const entries = await Promise.all(pageDataPlan(path, user?.role).map(async ([key, url]) => {
        const response = await api.get(url, signal ? { signal } : undefined);
        const value = key === 'settings' ? { ...DEFAULT_SETTINGS, ...response.data } : response.data;
        if (path === '/' && isCurrent()) setDashboardPreview((previous) => ({ ...previous, [key]: value }));
        return [key, value];
      }));
      if (!isCurrent()) return false;
      const patch = Object.fromEntries(entries);
      setState((previous) => {
        if (!isCurrent()) return previous;
        const next = { ...previous, ...patch };
        if (snapshotVersion !== outboundSnapshotVersion.current) {
          next.outboundLoads = previous.outboundLoads;
          next.suratJalan = previous.suratJalan;
        }
        return next;
      });
      initialDataReadyRef.current = true;
      setInitialDataReady(true);
      setDashboardPreview(null);
      return true;
    } catch (error) {
      if (isCurrent()) {
        setInitialDataError(true);
        console.error('menu data load failed', error);
      }
      return false;
    }
  }, [user?.role]);

  // Refresh only the currently visible route.
  const fetchAll = useCallback(() => loadData(activeRouteRef.current), [loadData]);
  const loadRouteData = useCallback((path, signal) => {
    activeRouteRef.current = path;
    setActiveRoute(path);
    outboundSnapshotVersion.current += 1;
    initialDataReadyRef.current = false;
    setInitialDataReady(false);
    setDashboardPreview(null);
    if (path === '/') setConsignmentLastSync(null);
    return loadData(path, signal);
  }, [loadData]);

  const refreshInboundPage = useCallback(async () => {
    const version = fetchAllVersion.current;
    const session = sessionVersion.current;
    const { data } = await api.get('/products');
    setState((prev) => version === fetchAllVersion.current && session === sessionVersion.current ? ({ ...prev, products: data }) : prev);
  }, []);

  const refreshProducts = useCallback(async () => {
    const [productsRes, monitoringRes] = await Promise.all([
      api.get('/products'),
      api.get('/monitoring-stock'),
    ]);
    setState((prev) => ({ ...prev, products: productsRes.data, monitoringStock: monitoringRes.data }));
  }, []);

  const refreshInventoryFlow = useCallback(async () => {
    if (isStockEntryPage(activeRouteRef.current)) {
      const session = sessionVersion.current;
      const version = fetchAllVersion.current;
      const results = await Promise.allSettled([['products','/products'],['purchaseOrders','/purchase-orders-v2'],['stackAllocations','/stack-allocations'],['supplierReturns','/supplier-returns']].map(async ([key, url]) => [key, (await api.get(url)).data]));
      if (session === sessionVersion.current && version === fetchAllVersion.current) {
        const entries = results.filter(result => result.status === 'fulfilled').map(result => result.value);
        setState(prev => session === sessionVersion.current && version === fetchAllVersion.current ? { ...prev, ...Object.fromEntries(entries) } : prev);
        if (results.some(result => result.status === 'rejected')) toast.warning('Transaksi tersimpan. Sebagian data tampilan belum tersinkron; buka ulang menu sebelum transaksi berikutnya.');
      }
      return;
    }
    const [productsRes, transactionsRes, poRes, stacksRes, monitoringRes, supplierReturnsRes] = await Promise.all([
      api.get('/products'),
      api.get('/transactions'),
      api.get('/purchase-orders-v2'),
      api.get('/stack-allocations'),
      api.get('/monitoring-stock'),
      api.get('/supplier-returns'),
    ]);
    setState((prev) => ({
      ...prev,
      products: productsRes.data,
      transactions: transactionsRes.data,
      purchaseOrders: poRes.data,
      stackAllocations: stacksRes.data,
      monitoringStock: monitoringRes.data,
      supplierReturns: supplierReturnsRes.data,
    }));
  }, []);

  const refreshOutboundFlow = useCallback(async () => {
    if (activeRouteRef.current === '/pengeluaran') {
      const session = sessionVersion.current;
      const version = fetchAllVersion.current;
      setOutboundRevision(n => n + 1);
      try {
        const { data } = await api.get('/stack-allocations');
        setState(prev => session === sessionVersion.current && version === fetchAllVersion.current ? { ...prev, stackAllocations: data } : prev);
      } catch (error) {
        // The mutation is already committed; page refresh has its own retry state.
        console.warn('post-commit stack refresh failed', error);
        if (session === sessionVersion.current && version === fetchAllVersion.current) toast.warning('Transaksi tersimpan. Data tumpukan belum tersinkron; buka ulang menu.');
      }
      return;
    }
    const [loadsRes, sjRes, productsRes, transactionsRes, stacksRes, consignmentRes, monitoringRes] = await Promise.all([
      api.get('/outbound-loads'),
      api.get('/surat-jalan'),
      api.get('/products'),
      api.get('/transactions'),
      api.get('/stack-allocations'),
      api.get('/consignment-stock'),
      api.get('/monitoring-stock'),
    ]);
    setState((prev) => ({
      ...prev,
      outboundLoads: loadsRes.data,
      suratJalan: sjRes.data,
      products: productsRes.data,
      transactions: transactionsRes.data,
      stackAllocations: stacksRes.data,
      consignmentStock: consignmentRes.data,
      monitoringStock: monitoringRes.data,
    }));
  }, []);

  const refreshOutboundLoads = useCallback(async () => {
    if (activeRouteRef.current === '/pengeluaran') { setOutboundRevision(n => n + 1); return []; }
    const { data } = await api.get('/outbound-loads');
    setState((prev) => ({ ...prev, outboundLoads: data }));
    return data;
  }, []);

  const refreshOutboundSnapshot = useCallback(async () => {
    const version = outboundSnapshotVersion.current;
    const [loadsRes, sjRes] = await Promise.all([
      api.get('/outbound-loads'),
      api.get('/surat-jalan'),
    ]);
    // An older poll must not overwrite a just-committed vehicle or Surat Jalan.
    if (version === outboundSnapshotVersion.current) {
      setState((prev) => version === outboundSnapshotVersion.current
        ? { ...prev, outboundLoads: loadsRes.data, suratJalan: sjRes.data }
        : prev);
    }
    return loadsRes.data;
  }, []);

  const refreshOutboundAfterCompletion = useCallback(async (result) => {
    if (activeRouteRef.current === '/pengeluaran') {
      setOutboundRevision(n => n + 1);
      const session = sessionVersion.current;
      const version = fetchAllVersion.current;
      const { data } = await api.get('/stack-allocations');
      setState(prev => session === sessionVersion.current && version === fetchAllVersion.current ? { ...prev, stackAllocations: data } : prev);
      return;
    }
    const version = fetchAllVersion.current;
    const session = sessionVersion.current;
    const refreshAllocation = async () => {
      const { data } = await api.get('/stack-allocations');
      setState((prev) => version === fetchAllVersion.current && session === sessionVersion.current ? ({ ...prev, stackAllocations: data }) : prev);
    };
    if (hasCompleteOutboundSnapshot(result)) await refreshAllocation();
    else await Promise.all([refreshAllocation(), refreshOutboundSnapshot()]);
  }, [refreshOutboundSnapshot]);

  const refreshPurchaseOrders = useCallback(async () => {
    const { data } = await api.get('/purchase-orders-v2');
    setState((prev) => ({ ...prev, purchaseOrders: data }));
  }, []);

  const refreshSuratJalan = useCallback(async () => {
    const { data } = await api.get('/surat-jalan');
    setState((prev) => ({ ...prev, suratJalan: data }));
  }, []);

  const refreshStacks = useCallback(async () => {
    const { data } = await api.get('/stack-allocations');
    setState((prev) => ({ ...prev, stackAllocations: data }));
  }, []);

  const refreshTreatments = useCallback(async () => {
    const { data } = await api.get('/stack-treatments');
    setState((prev) => ({ ...prev, stackTreatments: data }));
  }, []);

  const refreshConsignmentFlow = useCallback(async ({ includeMain = false } = {}) => {
    if (consignmentSyncInFlight.current) return null;
    const version = sessionVersion.current;
    consignmentSyncInFlight.current = true;
    setConsignmentSyncing(true);
    try {
      const [stockRes, monitoringRes, dashboardRes, mainRes] = await Promise.all([
        api.get('/consignment-stock'),
        api.get('/monitoring-stock'),
        api.get('/dashboard-consignment-position'),
        includeMain ? api.get('/products') : Promise.resolve(null),
      ]);
      if (version !== sessionVersion.current) return null;
      setState((prev) => version === sessionVersion.current ? ({
        ...prev,
        consignmentStock: stockRes.data,
        monitoringStock: monitoringRes.data,
        consignmentDashboard: dashboardRes.data,
        ...(mainRes ? { products: mainRes.data } : {}),
      }) : prev);
      setConsignmentLastSync(new Date());
      return stockRes.data;
    } finally {
      if (version === sessionVersion.current) {
        consignmentSyncInFlight.current = false;
        setConsignmentSyncing(false);
      }
    }
  }, []);

  const refreshConsignmentLayouts = useCallback(async () => {
    const [layoutsRes, historyRes] = await Promise.all([
      api.get('/consignment-layouts'),
      api.get('/consignment-layout-history'),
    ]);
    setState((prev) => ({
      ...prev,
      consignmentLayouts: layoutsRes.data,
      consignmentLayoutHistory: historyRes.data,
    }));
  }, []);

  const refreshConsignmentOpnames = useCallback(async () => {
    const { data } = await api.get('/consignment-opnames');
    setState((prev) => ({ ...prev, consignmentOpnames: data }));
  }, []);

  useEffect(() => {
    // Auth utama memakai cookie HttpOnly. Bearer lama tetap dibaca interceptor
    // selama masa transisi, tetapi tidak lagi menjadi syarat untuk memulihkan sesi.
    api.get('/auth/me')
      .then((r) => {
        setUser(r.data);
        setToken(null);
      })
      .catch(() => setToken(null))
      .finally(() => setChecking(false));
  }, []);

  useEffect(() => {
    if (!user || !initialDataReady || !shouldPollConsignment(activeRoute) || !hasPermission(user?.role, 'consignmentView')) return undefined;

    const CONSIGNMENT_AUTO_SYNC_INTERVAL = roleDestination(user?.role) ? 15000 : 30000;
    let timerId = null;

    const syncIfVisible = () => {
      if (document.visibilityState !== 'visible' || !navigator.onLine) return;
      refreshConsignmentFlow({ includeMain: activeRoute === '/' && !roleDestination(user?.role) }).catch((error) => {
        if (process.env.NODE_ENV !== 'production') console.debug('consignment auto-sync skipped', error);
      });
    };

    const startTimer = () => {
      if (timerId) window.clearInterval(timerId);
      timerId = window.setInterval(syncIfVisible, CONSIGNMENT_AUTO_SYNC_INTERVAL);
    };

    const handleVisibility = () => {
      if (document.visibilityState === 'visible') {
        syncIfVisible();
        startTimer();
      } else if (timerId) {
        window.clearInterval(timerId);
        timerId = null;
      }
    };

    const handleOnline = () => {
      syncIfVisible();
      startTimer();
    };

    // fetchAll() sudah memuat snapshot konsinyasi saat sesi dibuka.
    // Hindari tiga request duplikat pada startup; auto-sync pertama berjalan setelah interval.
    startTimer();
    document.addEventListener('visibilitychange', handleVisibility);
    window.addEventListener('online', handleOnline);

    return () => {
      if (timerId) window.clearInterval(timerId);
      document.removeEventListener('visibilitychange', handleVisibility);
      window.removeEventListener('online', handleOnline);
    };
  }, [user, activeRoute, initialDataReady, refreshConsignmentFlow]);


  const login = async (username, password) => {
    try {
      const { data } = await api.post('/auth/login', { username, password });
      // Token baru disimpan hanya pada cookie HttpOnly dari server.
      setToken(null);
      setUser(data.user);
      return { ok: true };
    } catch (e) {
      return { ok: false, error: apiError(e) };
    }
  };

  const logout = () => {
    api.post('/auth/logout').catch(() => {});
    setToken(null);
    sessionVersion.current += 1;
    consignmentSyncInFlight.current = false;
    setConsignmentLastSync(null);
    setConsignmentSyncing(false);
    activeRouteRef.current = null;
    setActiveRoute(null);
    setOutboundRevision(0);
    fetchAllVersion.current += 1;
    outboundSnapshotVersion.current += 1;
    initialDataReadyRef.current = false;
    setInitialDataReady(false);
    setInitialDataError(false);
    setDashboardPreview(null);
    setUser(null);
    setState(EMPTY);
  };

  const addProduct = async (p) => { await api.post('/products-master', p); await refreshProducts(); };
  const updateProduct = async (id, patch) => { await api.put(`/products-master/${id}`, patch); await refreshProducts(); };
  const deleteProduct = async (id) => { await api.delete(`/products-master/${id}`); await refreshProducts(); };
  const addTransaction = async (payload) => { await api.post('/transactions', payload); await refreshInventoryFlow(); };
  const addReceipt = async (payload) => { const { data } = await api.post('/receipts', payload); await refreshInventoryFlow(); return data; };
  const recordStockDamage = async (payload) => { const { data } = await api.post('/stock-damage-discoveries', payload); await refreshInventoryFlow(); return data; };
  const createSupplierReturn = async (payload) => { const { data } = await api.post('/supplier-returns', payload); await refreshInventoryFlow(); return data; };
  const receiveSupplierReplacement = async (id, payload) => { const { data } = await api.post(`/supplier-returns/${id}/replacement`, payload); await refreshInventoryFlow(); return data; };

  const createOutboundLoad = async (payload) => {
    const { data } = await api.post('/outbound-loads', payload);
    setState((prev) => ({ ...prev, outboundLoads: [data, ...prev.outboundLoads] }));
    return data;
  };

  const startOutboundLoad = async (id) => {
    const { data } = await api.post(`/outbound-loads/${id}/start`);
    setOutboundRevision(n => n + 1);
    setState((prev) => ({
      ...prev,
      outboundLoads: prev.outboundLoads.map((item) => item.id === id ? data : item),
    }));
    return data;
  };

  const completeOutboundLoad = async (id, payload = {}, { deferRefresh = false } = {}) => {
    const { data } = await api.post(`/outbound-loads/${id}/complete`, payload);
    outboundSnapshotVersion.current += 1;
    setOutboundRevision(n => n + 1);
    setState((prev) => mergeCompletedOutbound(prev, data));
    // Existing callers retain their refresh contract; the print flow explicitly
    // opts out so it can use the authoritative Surat Jalan returned by the POST.
    if (!deferRefresh) await refreshOutboundFlow();
    return data;
  };
  const createConsignmentReturn = async (id, payload) => { const { data } = await api.post(`/outbound-loads/${id}/return`, payload); await refreshOutboundFlow(); return data; };
  const createSalesReturn = async (id, payload) => { const { data } = await api.post(`/outbound-loads/${id}/sales-return`, payload); await refreshOutboundFlow(); return data; };
  const settleOutboundDocument = async (id, payload) => { const { data } = await api.post(`/outbound-loads/${id}/settle`, payload); await refreshOutboundFlow(); return data; };
  const settleOutboundDocuments = async (payload) => { const { data } = await api.post('/outbound-settlements/so', payload); await refreshOutboundFlow(); return data; };
  const correctOutboundSettlement = async (batchId, payload) => { const { data } = await api.put(`/outbound-settlements/so/${encodeURIComponent(batchId)}`, payload); await refreshOutboundFlow(); return data; };

  const updateSJStatus = async (id, status) => { await api.put(`/surat-jalan/${id}/status`, { status }); await refreshSuratJalan(); };
  const cancelOutboundLoad = async (id, payload) => { const { data } = await api.post(`/outbound-loads/${id}/cancel`, payload); await refreshOutboundLoads(); return data; };
  const editOutboundLoad = async (id, payload) => { const { data } = await api.put(`/outbound-loads/${id}/edit`, payload); await refreshOutboundLoads(); return data; };
  const recordLoadingFeePayment = async (id, payload) => {
    const { data } = await api.post(`/outbound-loads/${id}/loading-fee-payment`, payload);
    setOutboundRevision(n => n + 1);
    setState((prev) => ({
      ...prev,
      outboundLoads: prev.outboundLoads.map((item) => item.id === id ? data : item),
    }));
    return data;
  };
  const changeOutboundVehiclePlate = async (id, payload) => { const { data } = await api.put(`/outbound-loads/${id}/vehicle-plate`, payload); await refreshOutboundLoads(); return data; };
  const correctOutboundStack = async (id, payload) => { const { data } = await api.put(`/operational-corrections/outbound/${id}/stack`, payload); await refreshOutboundFlow(); return data; };
  const correctOutboundDocumentNumber = async (id, payload) => { const { data } = await api.put(`/operational-corrections/outbound/${id}/document-number`, payload); await refreshOutboundFlow(); return data; };
  const cancelPurchaseOrder = async (id, payload) => { const { data } = await api.post(`/purchase-orders-v2/${id}/cancel`, payload); await refreshPurchaseOrders(); return data; };

  const addSupplier = async (sup) => {
    const { data } = await api.post('/suppliers', sup);
    setState((prev) => ({ ...prev, suppliers: [...prev.suppliers, data] }));
    return data;
  };

  const addPO = async (po) => {
    const { data } = await api.post('/purchase-orders-v2', po);
    setState((prev) => ({ ...prev, purchaseOrders: [data, ...prev.purchaseOrders] }));
    return data;
  };

  const addUser = async (u) => {
    const { data } = await api.post('/users', u);
    setState((prev) => ({ ...prev, users: [...prev.users, data] }));
    return data;
  };
  const updateUser = async (id, patch) => {
    const { data } = await api.put(`/users/${id}`, patch);
    setState((prev) => ({
      ...prev,
      users: prev.users.map((item) => item.id === id ? data : item),
    }));
    return data;
  };
  const deleteUser = async (id) => {
    await api.delete(`/users/${id}`);
    setState((prev) => ({ ...prev, users: prev.users.filter((item) => item.id !== id) }));
  };
  const changeUserPassword = async (id, password) => { await api.put(`/users/${id}/password`, { password }); };
  const updateSettings = async (payload) => {
    const { data } = await api.put('/settings', payload);
    setState((prev) => ({ ...prev, settings: { ...DEFAULT_SETTINGS, ...data } }));
    return data;
  };
  const resetData = async () => { await api.post('/admin/reset-data'); await fetchAll(); };
  const importCsv = async (file) => {
    const fd = new FormData();
    fd.append('file', file);
    const { data } = await api.post('/import/master-xlsx', fd, { headers: { 'Content-Type': 'multipart/form-data' } });
    await fetchAll();
    return data;
  };
  const addStackAllocation = async (payload) => { await api.post('/stack-allocations', payload); await refreshStacks(); };
  const updateStackAllocation = async (id, payload) => { await api.put(`/stack-allocations/${id}`, payload); await refreshStacks(); };
  const deleteStackAllocation = async (id) => { await api.delete(`/stack-allocations/${id}`); await refreshStacks(); };
  const addStackTreatment = async (payload) => { await api.post('/stack-treatments', payload); await refreshTreatments(); };
  const saveConsignmentLayout = async (payload) => { const { data } = await api.put('/consignment-layouts', payload); await refreshConsignmentLayouts(); return data; };
  const deleteConsignmentLayout = async (id) => { await api.delete(`/consignment-layouts/${id}`); await refreshConsignmentLayouts(); };
  const addConsignmentOpname = async (payload) => { await api.post('/consignment-opnames', payload); await refreshConsignmentOpnames(); };

  return (
    <DataContext.Provider value={{
      user,
      checking,
      roleLabel: roleLabel(user?.role),
      canWrite: hasPermission(user?.role, 'currentWrite'),
      canManageMasterData: hasPermission(user?.role, 'masterWrite'),
      canInbound: hasPermission(user?.role, 'inbound'),
      canOutbound: hasPermission(user?.role, 'outbound'),
      canRebagging: hasPermission(user?.role, 'rebagging'),
      canQC: hasPermission(user?.role, 'qc'),
      canManageUsers: hasPermission(user?.role, 'users'),
      canManageSettings: hasPermission(user?.role, 'settings'),
      theme, setTheme,
      consignmentLastSync, consignmentSyncing, outboundRevision,
      login, logout, ...state, fetchAll, loadRouteData, dashboardPreview, initialDataReady, initialDataError, refreshInventoryFlow, refreshInboundPage,
      addProduct, updateProduct, deleteProduct, addTransaction, addReceipt, recordStockDamage, createSupplierReturn, receiveSupplierReplacement,
      createOutboundLoad, refreshOutboundLoads, refreshOutboundSnapshot, refreshOutboundFlow, refreshOutboundAfterCompletion, startOutboundLoad, completeOutboundLoad, createConsignmentReturn, createSalesReturn, settleOutboundDocument, settleOutboundDocuments, correctOutboundSettlement, updateSJStatus, cancelOutboundLoad, editOutboundLoad, recordLoadingFeePayment, changeOutboundVehiclePlate, correctOutboundStack, correctOutboundDocumentNumber, cancelPurchaseOrder,
      addSupplier, addPO, addUser, updateUser, deleteUser, changeUserPassword, updateSettings, resetData, importCsv,
      addStackAllocation, updateStackAllocation, deleteStackAllocation,
      addStackTreatment,
      saveConsignmentLayout,
      deleteConsignmentLayout,
      addConsignmentOpname,
      refreshConsignmentFlow,
      refreshConsignmentLayouts,
      refreshPurchaseOrders,
    }}>
      {children}
    </DataContext.Provider>
  );
};

export default DataContext;
