import React, { useEffect, useState } from 'react';
import './App.css';
import { BrowserRouter, Routes, Route, Navigate, useLocation } from 'react-router-dom';
import { Toaster } from 'sonner';
import { DataProvider, useData } from './context/DataContext';
import Layout from './components/Layout';
import PengeluaranReservationPanel from './components/PengeluaranReservationPanel';
import OutboundDocumentIntegrityPanel from './components/OutboundDocumentIntegrityPanel';
import MainWarehouseE2EPanel from './components/MainWarehouseE2EPanel';
import Login from './pages/Login';
import PublicStackView from './pages/PublicStackView';
import DashboardUnified from './pages/DashboardUnified';
import DaftarProduk from './pages/DaftarProduk';
import CatatStok from './pages/CatatStok';
import Riwayat from './pages/Riwayat';
import LaporanOperasional from './pages/LaporanOperasional';
import RiwayatConsignment from './pages/RiwayatConsignment';
import Pengeluaran from './pages/Pengeluaran';
import DokumenPengeluaran from './pages/DokumenPengeluaran';
import Penerimaan from './pages/Penerimaan';
import PemenuhanKlaim from './pages/PemenuhanKlaim';
import SelisihMitra from './pages/SelisihMitra';
import MonitorSO from './pages/MonitorSO';
import PurchaseOrder from './pages/PurchaseOrder';
import MoveIn from './pages/MoveIn';
import Supplier from './pages/Supplier';
import LayarAntrianEnhanced from './pages/LayarAntrianEnhanced';
import Pengguna from './pages/Pengguna';
import Pengaturan from './pages/Pengaturan';
import ImportData from './pages/ImportData';
import TumpukanUnified from './pages/TumpukanUnified';
import MutasiTumpukan from './pages/MutasiTumpukan';
import OpnameKonsinyasi from './pages/OpnameKonsinyasi';
import BazarOperasional from './pages/BazarOperasional';
import BazarPaket from './pages/BazarPaket';
import BazarNDExternal from './pages/BazarNDExternal';
import EcomOperasional from './pages/EcomOperasional';
import MarketplaceIntegration from './pages/MarketplaceIntegration';
import KoreksiOperasional from './pages/KoreksiOperasional';
import KontrolIntegritas from './pages/KontrolIntegritas';
import OpnameGudang from './pages/OpnameGudang';
import FefoLot from './pages/FefoLot';
import AreaBarangRusak from './pages/AreaBarangRusak';
import { hasPermission, roleLabel } from './lib/permissions';
import { captureConnectorDraft } from './lib/connectorImport';

captureConnectorDraft();

const Loading = () => (
  <div className="app-bg flex items-center justify-center min-h-screen">
    <div className="text-[#8b93a1] text-sm animate-pulse">Memuat...</div>
  </div>
);

const AccessDenied = ({ userRole }) => (
  <div className="card-surface p-8 text-center max-w-xl mx-auto">
    <div className="label-mono mb-2">Akses Terbatas</div>
    <h1 className="font-display text-2xl font-bold">Menu tidak tersedia untuk peran ini</h1>
    <p className="text-[#8b93a1] mt-2">Peran Anda ({roleLabel(userRole)}) tidak memiliki hak untuk membuka proses ini.</p>
  </div>
);

// Only the current menu's required data blocks its forms; Dashboard may show
// independent balances while its own lightweight requests are pending.
const PageDataBoundary = ({ path, children }) => {
  const { loadRouteData } = useData();
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState('starting');
  useEffect(() => {
    const controller = new AbortController();
    setStatus('loading');
    loadRouteData(path, controller.signal).then((ok) => {
      if (!controller.signal.aborted) setStatus(ok ? 'ready' : 'error');
    }).catch(() => {
      if (!controller.signal.aborted) setStatus('error');
    });
    return () => controller.abort();
  }, [path, attempt, loadRouteData]);
  if (status === 'error') return <div className="space-y-4">
    <section className="card-surface p-4" role="alert">Data menu belum berhasil dimuat. <button type="button" className="underline text-[#93c5fd]" onClick={() => { setStatus('starting'); setAttempt((n) => n + 1); }}>Coba lagi</button></section>
    {path === '/' ? children : null}
  </div>;
  if (status === 'ready' || (path === '/' && status === 'loading')) return children;
  return <div className="card-surface p-6 text-sm" role="status">Memuat data menu…</div>;
};

const Protected = ({ children, permission }) => {
  const { user, checking } = useData();
  const { pathname } = useLocation();
  if (checking) return <Loading />;
  if (!user) return <Navigate to="/login" replace />;
  if (permission && !hasPermission(user.role, permission)) {
    return <Layout><AccessDenied userRole={user.role} /></Layout>;
  }
  return <Layout><PageDataBoundary key={pathname} path={pathname}>{children}</PageDataBoundary></Layout>;
};

function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/" element={<Protected><DashboardUnified /></Protected>} />
      <Route path="/produk" element={<Protected permission="mainInventory"><DaftarProduk /></Protected>} />
      <Route path="/import" element={<Protected permission="masterWrite"><ImportData /></Protected>} />
      <Route path="/tumpukan" element={<Protected permission="mainInventory"><TumpukanUnified /></Protected>} />
      <Route path="/fefo" element={<Protected permission="mainInventory"><FefoLot /></Protected>} />
      <Route path="/area-barang-rusak" element={<Protected permission="mainInventory"><AreaBarangRusak /></Protected>} />
      <Route path="/opname-gudang" element={<Protected permission="mainInventory"><OpnameGudang /></Protected>} />
      <Route path="/opname-konsinyasi" element={<Protected permission="consignmentView"><OpnameKonsinyasi /></Protected>} />
      <Route path="/bazar-operasional" element={<Protected permission="bazarOps"><BazarOperasional /></Protected>} />
      <Route path="/bazar-paket" element={<Protected permission="bazarOps"><BazarPaket /></Protected>} />
      <Route path="/bazar-nd-eksternal" element={<Protected permission="bazarOps"><BazarNDExternal /></Protected>} />
      <Route path="/ecom-operasional" element={<Protected permission="ecomOps"><EcomOperasional /></Protected>} />
      <Route path="/pengaturan/marketplace" element={<Protected permission="settings"><MarketplaceIntegration /></Protected>} />
      <Route path="/marketplace" element={<Protected permission="settings"><Navigate to="/pengaturan/marketplace" replace /></Protected>} />
      <Route path="/catat" element={<Protected permission="operations"><CatatStok /></Protected>} />
      <Route path="/mutasi-tumpukan" element={<Protected permission="operations"><MutasiTumpukan /></Protected>} />
      <Route path="/temuan-kerusakan" element={<Protected permission="operations"><CatatStok panel="damage" /></Protected>} />
      <Route path="/retur-pemasok" element={<Protected permission="operations"><CatatStok panel="supplier-return" /></Protected>} />
      <Route path="/penerimaan" element={<Protected permission="inbound"><Penerimaan /></Protected>} />
      <Route path="/selisih-mitra" element={<Protected permission="inbound"><SelisihMitra /></Protected>} />
      <Route path="/pemenuhan-klaim" element={<Protected permission="inbound"><PemenuhanKlaim /></Protected>} />
      <Route path="/dokumen-pengeluaran" element={<Protected permission="outboundPage"><DokumenPengeluaran /></Protected>} />
      <Route path="/pengeluaran" element={<Protected permission="outboundPage"><><PengeluaranReservationPanel /><Pengeluaran /></></Protected>} />
      <Route path="/monitoring-so" element={<Protected permission="outboundPage"><MonitorSO /></Protected>} />
      <Route path="/koreksi-operasional" element={<Protected permission="corrections"><KoreksiOperasional /></Protected>} />
      <Route path="/kontrol-integritas" element={<Protected permission="masterWrite"><><OutboundDocumentIntegrityPanel /><MainWarehouseE2EPanel /><KontrolIntegritas /></></Protected>} />
      <Route path="/riwayat" element={<Protected permission="mainInventory"><Riwayat /></Protected>} />
      <Route path="/laporan-operasional" element={<Protected permission="mainInventory"><LaporanOperasional /></Protected>} />
      <Route path="/riwayat-bazar-ecom" element={<Protected permission="consignmentHistory"><RiwayatConsignment /></Protected>} />
      <Route path="/po" element={<Protected permission="mainInventory"><PurchaseOrder /></Protected>} />
      <Route path="/move-in" element={<Protected permission="inbound"><MoveIn /></Protected>} />
      <Route path="/supplier" element={<Protected permission="mainInventory"><Supplier /></Protected>} />
      <Route path="/antrian" element={<Protected permission="mainInventory"><LayarAntrianEnhanced /></Protected>} />
      <Route path="/pengguna" element={<Protected permission="users"><Pengguna /></Protected>} />
      <Route path="/pengaturan" element={<Protected permission="settings"><Pengaturan /></Protected>} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}

function AppShell() {
  const { theme } = useData();
  return <><Toaster theme={theme} position="bottom-right" richColors /><BrowserRouter><AppRoutes /></BrowserRouter></>;
}

function App() {
  // QR mode is a standalone, read-only surface: no auth bootstrap, menu
  // loader, operational context, or polling from the main application.
  if (window.location.pathname.replace(/\/$/, '') === '/lihat-tumpukan') return <PublicStackView />;
  return <DataProvider><AppShell /></DataProvider>;
}

export default App;
