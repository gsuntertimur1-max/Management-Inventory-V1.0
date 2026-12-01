import React, { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { Plus, X, Trash2, PackageCheck, Search, FileDown, PencilLine } from 'lucide-react';
import { useData } from '../context/DataContext';
import api, { apiError, downloadApiFile } from '../lib/api';
import { formatRp, formatDate, formatNum } from '../mock';
import { toast } from 'sonner';
import { packagingText, quantityFromInput, quantityIsValid, totalWeight } from '../lib/packaging';
import SearchableProductSelect from '../components/SearchableProductSelect';
import PaginationControls from '../components/PaginationControls';

const STATUS = {
  'Belum Diterima': '#eab308',
  'Sebagian': '#3b82f6',
  'Selesai': '#22c55e',
  'Draft': '#8b93a1',
  'Menunggu': '#eab308',
  'Dikirim': '#3b82f6',
  'Diterima': '#22c55e',
  'Dibatalkan': '#ef4444',
  'Diterima Sebagian · Sisa Dibatalkan': '#f97316',
};

const newRow = () => ({ productId: '', inputMode: 'QTY', inputValue: 1, qty: 1 });

const PurchaseOrder = () => {
  const { purchaseOrders, suppliers, products, addPO, cancelPurchaseOrder, refreshPurchaseOrders, canManageMasterData, canInbound } = useData();
  const navigate = useNavigate();
  const [inboundReservations, setInboundReservations] = useState({});
  const [modal, setModal] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState({ supplier: '', no: '', items: [newRow()] });
  const [query, setQuery] = useState('');
  const [downloadingId, setDownloadingId] = useState('');
  const [page, setPage] = useState(1);
  const [quantityCorrection, setQuantityCorrection] = useState(null);
  const [quantityCorrectionSaving, setQuantityCorrectionSaving] = useState(false);

  const setItem = (index, patch) => {
    setForm((prev) => ({
      ...prev,
      items: prev.items.map((item, i) => {
        if (i !== index) return item;
        const next = { ...item, ...patch };
        const product = products.find((candidate) => candidate.id === next.productId);
        return { ...next, qty: quantityFromInput(next.inputValue, next.inputMode, product) };
      }),
    }));
  };

  const addItem = () => setForm((prev) => ({ ...prev, items: [...prev.items, newRow()] }));
  const removeItem = (index) => setForm((prev) => ({
    ...prev,
    items: prev.items.length === 1 ? prev.items : prev.items.filter((_, i) => i !== index),
  }));

  const selectedItems = useMemo(() => form.items.map((item) => ({
    ...item,
    product: products.find((p) => p.id === item.productId),
  })), [form.items, products]);

  const total = selectedItems.reduce((sum, item) => sum + (item.product?.cost || 0) * Number(item.qty || 0), 0);
  const normalizedQuery = query.trim().toLowerCase();
  const filteredPurchaseOrders = useMemo(() => purchaseOrders.filter((po) => po.sourceType !== 'MOVE_IN').filter((po) => {
    if (!normalizedQuery) return true;
    const text = [
      po.no,
      po.supplier,
      po.status,
      po.date,
      ...(po.items || []).flatMap((item) => [item.name, item.sku, item.unit]),
    ].filter(Boolean).join(' ').toLowerCase();
    return text.includes(normalizedQuery);
  }), [purchaseOrders, normalizedQuery]);
  const pageSize = 10;
  const paginatedPurchaseOrders = filteredPurchaseOrders.slice((page - 1) * pageSize, page * pageSize);

  useEffect(() => {
    setPage(1);
  }, [query]);

  useEffect(() => {
    let cancelled = false;
    api.get('/inbound-loads/reservations')
      .then(({ data }) => { if (!cancelled) setInboundReservations(data || {}); })
      .catch(() => { if (!cancelled) setInboundReservations({}); });
    return () => { cancelled = true; };
  }, [purchaseOrders]);

  useEffect(() => {
    const maxPage = Math.max(1, Math.ceil(filteredPurchaseOrders.length / pageSize));
    if (page > maxPage) setPage(maxPage);
  }, [filteredPurchaseOrders.length, page]);

  const downloadReceivingRecap = async (po) => {
    if (downloadingId) return;
    setDownloadingId(po.id);
    try {
      const safeNo = String(po.no || 'PO-TM').replace(/[^a-zA-Z0-9_-]+/g, '-');
      await downloadApiFile(`/export/purchase-order/${po.id}/receiving-recap.pdf`, `rekap_penerimaan_${safeNo}.pdf`);
      toast.success(`Rekap penerimaan ${po.no} berhasil diunduh`);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setDownloadingId('');
    }
  };

  const cancelRemaining = async (po) => {
    const reason = window.prompt(`Alasan pembatalan sisa PO ${po.no}:`);
    if (reason === null) return;
    if (reason.trim().length < 3) return toast.error('Alasan pembatalan minimal 3 karakter');
    try {
      await cancelPurchaseOrder(po.id, { reason: reason.trim() });
      toast.success(`Sisa PO ${po.no} dibatalkan dan riwayat tersimpan`);
    } catch (e) {
      toast.error(apiError(e));
    }
  };

  const openQuantityCorrection = (po) => {
    setQuantityCorrection({
      po,
      reason: '',
      items: (po.items || []).map((item) => ({
        productId: item.productId,
        qty: Number(item.qty || 0),
      })),
    });
  };

  const setCorrectionQty = (productId, value) => {
    setQuantityCorrection((prev) => ({
      ...prev,
      items: prev.items.map((item) => item.productId === productId ? { ...item, qty: value } : item),
    }));
  };

  const saveQuantityCorrection = async () => {
    if (!quantityCorrection || quantityCorrectionSaving) return;
    const reason = quantityCorrection.reason.trim();
    if (reason.length < 3) return toast.error('Alasan koreksi minimal 3 karakter');

    for (const correctionItem of quantityCorrection.items) {
      const poItem = (quantityCorrection.po.items || []).find((item) => item.productId === correctionItem.productId);
      const qty = Number(correctionItem.qty);
      const received = Number(poItem?.receivedQty || 0);
      const pending = Number((inboundReservations[quantityCorrection.po.id] || {})[correctionItem.productId] || 0);
      const minimum = received + pending;
      if (!Number.isFinite(qty) || qty <= 0) return toast.error('Kuantum PO harus lebih besar dari 0');
      if (qty + 1e-9 < minimum) {
        return toast.error('Kuantum ' + (poItem?.name || 'produk') + ' minimal ' + formatNum(minimum) + ' ' + (poItem?.unit || '') + ' karena sudah diterima/dalam proses');
      }
      if (poItem && !quantityIsValid(qty, poItem)) {
        return toast.error('Kuantum ' + poItem.name + ' tidak sesuai satuan kemasan');
      }
    }

    setQuantityCorrectionSaving(true);
    try {
      await api.put('/purchase-orders-v2/' + quantityCorrection.po.id + '/quantity', {
        reason,
        items: quantityCorrection.items.map((item) => ({ productId: item.productId, qty: Number(item.qty) })),
      });
      toast.success('Kuantum ' + quantityCorrection.po.no + ' berhasil dikoreksi');
      setQuantityCorrection(null);
      await refreshPurchaseOrders();
      try {
        const { data } = await api.get('/inbound-loads/reservations');
        setInboundReservations(data || {});
      } catch (_) {}
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setQuantityCorrectionSaving(false);
    }
  };

  const save = async () => {
    if (!form.supplier) {
      toast.error('Pilih supplier');
      return;
    }
    if (selectedItems.some((item) => !item.product || Number(item.qty) <= 0)) {
      toast.error('Lengkapi produk dan jumlah pesanan');
      return;
    }
    if (selectedItems.some((item) => !quantityIsValid(item.qty, item.product))) {
      toast.error('Berat harus menghasilkan jumlah kemasan primer/pack yang utuh');
      return;
    }
    const ids = selectedItems.map((item) => item.productId);
    if (new Set(ids).size !== ids.length) {
      toast.error('Produk yang sama tidak boleh ditambahkan dua kali');
      return;
    }
    if (saving) return;

    setSaving(true);
    try {
      await addPO({
        supplier: form.supplier,
        no: form.no.trim(),
        date: new Date().toISOString(),
        items: selectedItems.map((item) => ({ productId: item.productId, qty: Number(item.qty) })),
      });
      toast.success('Purchase Order dibuat. Stok belum berubah sampai barang diterima.');
      setModal(false);
      setForm({ supplier: '', no: '', items: [newRow()] });
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="label-mono mb-2">Pengadaan</div>
          <h1 className="font-display text-4xl font-bold">Purchase Order</h1>
        </div>
        {canManageMasterData && <button data-testid="create-po-btn" onClick={() => setModal(true)} className="btn-primary inline-flex items-center gap-2 text-sm font-semibold px-4 py-2.5 rounded-lg"><Plus size={15} /> Buat PO Baru</button>}
      </div>

      <div className="card-surface p-6">
        <div className="flex flex-wrap items-center justify-between gap-3 mb-5">
          <div className="relative w-full sm:max-w-md">
            <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7688]" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Cari nomor PO/TM, supplier, barang, SKU..."
              className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg pl-9 pr-10 py-2.5 text-sm outline-none focus:border-[#2563eb]"
            />
            {query && <button type="button" onClick={() => setQuery('')} className="absolute right-3 top-1/2 -translate-y-1/2 text-[#6b7688] hover:text-white" title="Hapus pencarian"><X size={14} /></button>}
          </div>
          <div className="text-xs text-[#6b7688]">{formatNum(filteredPurchaseOrders.length)} PO/TM ditemukan</div>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm tbl">
            <thead><tr className="text-left border-b border-[#1a222e]">{['No. PO', 'Tanggal', 'Supplier', 'Barang Dipesan', 'Progres Penerimaan', 'Total Nilai', 'Status', ...((canManageMasterData || canInbound) ? ['Aksi'] : [])].map((h) => <th key={h} className="py-2.5 pr-4 font-semibold whitespace-nowrap">{h}</th>)}</tr></thead>
            <tbody>
              {filteredPurchaseOrders.length === 0 ? <tr><td colSpan={(canManageMasterData || canInbound) ? 8 : 7} className="py-8 text-center text-[#6b7688]">{purchaseOrders.length === 0 ? 'Belum ada PO. Buat PO baru untuk mencatat rencana pengadaan.' : 'PO/TM yang dicari tidak ditemukan.'}</td></tr> : paginatedPurchaseOrders.map((po) => {
                const ordered = (po.items || []).reduce((a, it) => a + Number(it.qty || 0), 0);
                const received = (po.items || []).reduce((a, it) => a + Number(it.receivedQty || 0), 0);
                const pct = ordered > 0 ? Math.min((received / ordered) * 100, 100) : 0;
                const color = STATUS[po.status] || '#8b93a1';
                return (
                  <tr key={po.id} className="tbl-row border-b border-[#131a24] align-top">
                    <td className="py-3 pr-4 font-mono text-xs">{po.no}</td>
                    <td className="py-3 pr-4 whitespace-nowrap text-[#8b93a1]">{formatDate(po.date)}</td>
                    <td className="py-3 pr-4 text-[#c7d0dc]">{po.supplier}</td>
                    <td className="py-3 pr-4 text-xs min-w-[260px]">
                      {(po.items || []).map((it, i) => (
                        <div key={i} className="mb-1.5 last:mb-0">
                          <div>{it.name} × <span className="font-mono">{formatNum(it.qty)} {it.unit || ''}</span></div>
                          {(packagingText(it.qty, it, formatNum) || Number(it.weight || 0) > 0) && <div className="text-[#7892b5]">{packagingText(it.qty, it, formatNum)}{packagingText(it.qty, it, formatNum) && Number(it.weight || 0) > 0 ? ' · ' : ''}{Number(it.weight || 0) > 0 ? `${formatNum(totalWeight(it.qty, it))} kg` : ''}</div>}
                          {(() => { const pending = Number((inboundReservations[po.id] || {})[it.productId] || 0); const remaining = Math.max(Number(it.qty || 0) - Number(it.receivedQty || 0) - Number(it.cancelledQty || 0), 0); const schedulable = Math.max(remaining - pending, 0); return <><div className="text-[#6b7688]">Diterima {formatNum(it.receivedQty || 0)} · Sisa PO {formatNum(remaining)} {it.unit || ''}{Number(it.cancelledQty || 0) > 0 ? ` · Dibatalkan ${formatNum(it.cancelledQty)}` : ''}</div>{pending > 0 && <div className="text-[#fbbf24]">Dalam proses kendaraan {formatNum(pending)} · Bisa dijadwalkan {formatNum(schedulable)} {it.unit || ''}</div>}</>; })()}
                        </div>
                      ))}
                    </td>
                    <td className="py-3 pr-4 min-w-[170px]">
                      <div className="flex justify-between text-xs mb-1.5"><span>{formatNum(received)}</span><span>{formatNum(ordered)}</span></div>
                      <div className="h-2 rounded-full bg-[#151d28] overflow-hidden"><div className="h-full rounded-full bg-[#2563eb]" style={{ width: `${pct}%` }} /></div>
                      <div className="text-[10px] text-[#6b7688] mt-1">{pct.toFixed(0)}% diterima</div>
                    </td>
                    <td className="py-3 pr-4 font-mono whitespace-nowrap">{formatRp(po.total)}</td>
                    <td className="py-3 pr-4"><span className="text-xs px-2.5 py-1 rounded-full font-medium whitespace-nowrap" style={{ background: `${color}22`, color }}>{po.status}</span></td>
                    {(canManageMasterData || canInbound) && <td className="py-3 pr-4"><div className="flex flex-wrap gap-2">{canInbound && !['Selesai', 'Dibatalkan', 'Diterima Sebagian · Sisa Dibatalkan'].includes(po.status) && <button onClick={() => navigate('/catat?mode=masuk')} className="text-xs px-3 py-2 rounded-lg border border-[#2563eb] text-[#60a5fa] hover:bg-[#2563eb]/10">Tambah Kendaraan</button>}{canInbound && <button onClick={() => navigate('/penerimaan')} className="text-xs px-3 py-2 rounded-lg border border-[#294263] text-[#93c5fd] hover:bg-[#2563eb]/10">Kelola Bongkar</button>}{canInbound && received > 0 && <button disabled={downloadingId === po.id} onClick={() => downloadReceivingRecap(po)} className="inline-flex items-center gap-1.5 text-xs px-3 py-2 rounded-lg border border-[#22c55e]/60 text-[#4ade80] hover:bg-[#22c55e]/10 disabled:opacity-50"><FileDown size={13} /> {downloadingId === po.id ? 'Menyiapkan...' : 'Download PDF'}</button>}{canManageMasterData && !['Dibatalkan', 'Diterima Sebagian · Sisa Dibatalkan'].includes(po.status) && <button onClick={() => openQuantityCorrection(po)} className="inline-flex items-center gap-1.5 text-xs px-3 py-2 rounded-lg border border-[#a855f7]/60 text-[#c084fc] hover:bg-[#a855f7]/10"><PencilLine size={13} /> Koreksi Kuantum</button>}{canManageMasterData && !['Selesai', 'Dibatalkan', 'Diterima Sebagian · Sisa Dibatalkan'].includes(po.status) && <button onClick={() => cancelRemaining(po)} className="text-xs px-3 py-2 rounded-lg border border-[#ef4444] text-[#f87171] hover:bg-[#ef4444]/10">Batalkan Sisa</button>}</div></td>}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <PaginationControls page={page} totalItems={filteredPurchaseOrders.length} pageSize={pageSize} onChange={setPage} label="purchase order" />
      </div>

      {quantityCorrection && createPortal(
        <div className="fixed inset-0 z-[110] flex items-center justify-center bg-black/75 p-4 sm:p-6 overflow-y-auto">
          <div className="card-surface w-full max-w-2xl p-6 fade-up max-h-[calc(100dvh-3rem)] overflow-y-auto border border-[#7e22ce]/60">
            <div className="flex items-start justify-between gap-4 mb-5">
              <div>
                <div className="label-mono text-[9px] text-[#c084fc] mb-1">KOREKSI KUANTUM PO</div>
                <h2 className="font-display text-xl font-bold">{quantityCorrection.po.no}</h2>
                <p className="text-xs text-[#8b93a1] mt-1">{quantityCorrection.po.supplier}</p>
              </div>
              <button onClick={() => !quantityCorrectionSaving && setQuantityCorrection(null)} disabled={quantityCorrectionSaving} className="text-[#8b93a1] hover:text-white disabled:opacity-50"><X size={20} /></button>
            </div>

            <div className="rounded-lg border border-[#4c1d6f] bg-[#1a0d24] px-3 py-2.5 text-xs text-[#d8b4fe] mb-4">
              Koreksi ini hanya mengubah kuantum PO. Jumlah yang sudah diterima, stok, tumpukan, BS, dan histori kendaraan tidak diubah. Kuantum baru tidak boleh lebih kecil dari jumlah yang sudah diterima ditambah kendaraan yang masih dalam proses.
            </div>

            <div className="space-y-3">
              {(quantityCorrection.po.items || []).map((poItem) => {
                const correctionItem = quantityCorrection.items.find((item) => item.productId === poItem.productId);
                const pending = Number((inboundReservations[quantityCorrection.po.id] || {})[poItem.productId] || 0);
                const received = Number(poItem.receivedQty || 0);
                const minimum = received + pending;
                const nextQty = Number(correctionItem?.qty || 0);
                return (
                  <div key={poItem.productId} className="rounded-lg border border-[#242f3d] bg-[#0b0f17] p-4">
                    <div className="font-medium text-sm">{poItem.name}</div>
                    <div className="font-mono text-[10px] text-[#8b93a1] mt-1">{poItem.sku || '—'} · {poItem.unit || ''}</div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 mt-3 text-xs">
                      <div><div className="text-[#6b7688]">Kuantum lama</div><div className="font-mono mt-0.5">{formatNum(poItem.qty || 0)}</div></div>
                      <div><div className="text-[#6b7688]">Sudah diterima</div><div className="font-mono mt-0.5">{formatNum(received)}</div></div>
                      <div><div className="text-[#6b7688]">Dalam proses</div><div className="font-mono mt-0.5">{formatNum(pending)}</div></div>
                      <div><div className="text-[#6b7688]">Minimum aman</div><div className="font-mono mt-0.5 text-[#fbbf24]">{formatNum(minimum)}</div></div>
                    </div>
                    <label className="text-xs font-medium text-[#d8b4fe] block mt-4 mb-1.5">Kuantum PO baru ({poItem.unit || 'unit'})</label>
                    <input type="number" min={minimum || 0.01} step="any" value={correctionItem?.qty ?? ''} onChange={(e) => setCorrectionQty(poItem.productId, e.target.value)} className="w-full bg-[#080b11] border border-[#7e22ce]/70 rounded-lg px-3 py-2.5 font-mono outline-none focus:border-[#c084fc]" />
                    <div className="mt-2 text-[10px] text-[#8b93a1]">
                      Sisa setelah koreksi: <span className="font-mono text-[#93c5fd]">{formatNum(Math.max(nextQty - received, 0))} {poItem.unit || ''}</span>
                      {Number(poItem.weight || 0) > 0 && <> · Total PO baru <span className="font-mono">{formatNum(nextQty * Number(poItem.weight || 0))} kg</span></>}
                    </div>
                  </div>
                );
              })}
            </div>

            <label className="text-xs font-medium text-[#cbd5e1] block mt-4 mb-1.5">Alasan koreksi <span className="text-[#f87171]">*</span></label>
            <textarea autoFocus rows={3} value={quantityCorrection.reason} onChange={(e) => setQuantityCorrection((prev) => ({ ...prev, reason: e.target.value }))} placeholder="Contoh: koreksi kuantum sesuai PO resmi terbaru" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#a855f7]" />

            <div className="flex flex-col-reverse sm:flex-row justify-end gap-2 mt-5">
              <button onClick={() => setQuantityCorrection(null)} disabled={quantityCorrectionSaving} className="px-4 py-2.5 rounded-lg border border-[#242f3d] text-sm disabled:opacity-50">Batal</button>
              <button onClick={saveQuantityCorrection} disabled={quantityCorrectionSaving || quantityCorrection.reason.trim().length < 3} className="px-5 py-2.5 rounded-lg bg-[#7e22ce] text-white text-sm font-semibold disabled:opacity-40 disabled:cursor-not-allowed">{quantityCorrectionSaving ? 'Menyimpan…' : 'Simpan Koreksi Kuantum'}</button>
            </div>
          </div>
        </div>,
        document.body
      )}

      {modal && createPortal(
        <div className="fixed inset-0 z-[100] flex items-center justify-center bg-black/75 p-4 sm:p-6 overflow-y-auto">
          <div className="card-surface w-full max-w-2xl p-6 fade-up max-h-[calc(100dvh-3rem)] overflow-y-auto">
            <div className="flex items-center justify-between mb-5">
              <div>
                <h2 className="font-display text-xl font-bold">Buat Purchase Order</h2>
                
              </div>
              <button onClick={() => !saving && setModal(false)} disabled={saving} className="text-[#8b93a1] hover:text-white disabled:opacity-50"><X size={20} /></button>
            </div>

            <div className="space-y-5">
              <div>
                <label className="text-xs font-medium mb-1 block text-[#8b93a1]">Nomor PO</label>
                <input value={form.no || ''} onChange={(e) => setForm((prev) => ({ ...prev, no: e.target.value }))} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" placeholder="Tulis nomor PO manual (opsional)" />
                
              </div>
              <div>
                <label className="text-xs font-medium mb-1 block text-[#8b93a1]">Supplier</label>
                <select data-testid="po-supplier-select" value={form.supplier} onChange={(e) => setForm((prev) => ({ ...prev, supplier: e.target.value }))} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]">
                  <option value="">Pilih supplier...</option>
                  {suppliers.map((supplier) => <option key={supplier.id}>{supplier.name}</option>)}
                </select>
              </div>

              <div>
                <div className="flex items-center justify-between mb-2">
                  <label className="text-xs font-medium text-[#8b93a1]">Daftar Barang</label>
                  <button type="button" onClick={addItem} className="inline-flex items-center gap-1.5 text-xs text-[#60a5fa] hover:text-[#93c5fd]"><Plus size={13} /> Tambah Barang</button>
                </div>
                <div className="space-y-3">
                  {selectedItems.map((item, index) => (
                    <div key={index} className="grid grid-cols-1 sm:grid-cols-[minmax(180px,1fr)_105px_145px_40px] gap-2 items-end p-3 rounded-lg bg-[#0b0f17] border border-[#1a222e]">
                      <div>
                        <label className="text-[10px] text-[#6b7688] mb-1 block">Produk</label>
                        <SearchableProductSelect
                          products={products}
                          value={item.productId}
                          onChange={(productId) => setItem(index, { productId, inputMode: 'QTY', inputValue: 1 })}
                          placeholder="Ketik nama / SKU produk..."
                          getDescription={(product) => `${product.category || 'Produk'} · ${product.unit || ''}`}
                          dataTestId={`po-product-select-${index}`}
                        />
                      </div>
                      <div>
                        <label className="text-[10px] text-[#6b7688] mb-1 block">Input Berdasarkan</label>
                        <select value={item.inputMode || 'QTY'} onChange={(e) => setItem(index, { inputMode: e.target.value, inputValue: e.target.value === 'WEIGHT' ? totalWeight(item.qty, item.product) : item.qty })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-2 py-2.5 text-xs outline-none focus:border-[#2563eb]">
                          <option value="QTY">Jumlah</option>
                          <option value="WEIGHT" disabled={!Number(item.product?.weight || 0)}>Berat</option>
                        </select>
                      </div>
                      <div>
                        <label className="text-[10px] text-[#6b7688] mb-1 block">{item.inputMode === 'WEIGHT' ? 'Berat Pesanan (kg)' : `Jumlah (${item.product?.unit || 'unit'})`}</label>
                        <input data-testid={`po-qty-input-${index}`} type="number" min="0.01" step="any" value={item.inputValue} onChange={(e) => setItem(index, { inputValue: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" />
                      </div>
                      <button type="button" title="Hapus barang" onClick={() => removeItem(index)} className="w-10 h-[42px] rounded-lg border border-[#242f3d] flex items-center justify-center text-[#ef4444] hover:bg-[#ef4444]/10"><Trash2 size={15} /></button>
                      {item.product && Number(item.qty || 0) > 0 && <div className="sm:col-span-4 text-[10px] text-[#60a5fa]">{formatNum(item.qty)} {item.product.unit} · {formatNum(totalWeight(item.qty, item.product))} kg{packagingText(item.qty, item.product, formatNum) ? ` · ${packagingText(item.qty, item.product, formatNum)}` : ''}</div>}
                    </div>
                  ))}
                </div>
              </div>

              <div className="rounded-lg border border-[#1a222e] bg-[#0b0f17] p-4 flex items-center justify-between gap-3">
                <div className="flex items-center gap-2 text-sm text-[#aab4c4]"><PackageCheck size={16} className="text-[#60a5fa]" /> Estimasi nilai PO</div>
                <div className="font-mono font-semibold">{formatRp(total)}</div>
              </div>
            </div>

            <div className="flex justify-end gap-2 mt-6">
              <button onClick={() => setModal(false)} disabled={saving} className="px-4 py-2.5 rounded-lg border border-[#242f3d] text-sm hover:bg-[#141a24] disabled:opacity-50">Batal</button>
              <button data-testid="po-save-btn" onClick={save} disabled={saving} className="btn-primary px-5 py-2.5 rounded-lg text-sm font-semibold disabled:opacity-60 disabled:cursor-wait">{saving ? 'Menyimpan…' : 'Simpan PO'}</button>
            </div>
          </div>
        </div>,
        document.body
      )}
    </div>
  );
};

export default PurchaseOrder;
