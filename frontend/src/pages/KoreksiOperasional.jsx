import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { FilePenLine, RefreshCcw, RotateCcw, Search, ShieldAlert, X } from 'lucide-react';
import { toast } from 'sonner';
import api, { apiError } from '../lib/api';
import { useData } from '../context/DataContext';
import { formatNum } from '../mock';
import PaginationControls from '../components/PaginationControls';

const displayDate = (value) => {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString('id-ID', { dateStyle: 'medium', timeStyle: 'short' });
};

const qtyText = (item) => {
  const parts = [];
  if (Number(item.goodQty || 0) > 0) parts.push(`Baik ${formatNum(Number(item.goodQty))}`);
  if (Number(item.damagedQty || 0) > 0) parts.push(`Rusak ${formatNum(Number(item.damagedQty))}`);
  return `${parts.join(' · ') || '0'} ${item.unit || ''}`.trim();
};

const KoreksiOperasional = () => {
  const { fetchAll } = useData();
  const [tab, setTab] = useState('receipt');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState('');
  const [query, setQuery] = useState('');
  const [receipts, setReceipts] = useState([]);
  const [outbound, setOutbound] = useState([]);
  const [receiptCorrection, setReceiptCorrection] = useState(null);
  const [receiptReason, setReceiptReason] = useState('');
  const [qtyEdit, setQtyEdit] = useState(null);
  const [qtyPreview, setQtyPreview] = useState(null);
  const [qtyLocations, setQtyLocations] = useState([]);
  const [outboundCorrection, setOutboundCorrection] = useState(null);
  const [receiptPage, setReceiptPage] = useState(1);
  const [outboundPage, setOutboundPage] = useState(1);

  const loadCorrections = useCallback(async () => {
    setLoading(true);
    try {
      const [receiptRes, outboundRes] = await Promise.all([
        api.get('/operational-corrections/receipts'),
        api.get('/operational-corrections/outbound'),
      ]);
      setReceipts(receiptRes.data || []);
      setOutbound(outboundRes.data || []);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { loadCorrections(); }, [loadCorrections]);

  const filteredReceipts = useMemo(() => {
    const text = query.trim().toLowerCase();
    if (!text) return receipts;
    return receipts.filter((row) => [row.ref, row.poNo, row.party, ...(row.items || []).flatMap((item) => [item.product, item.sku, item.stackCode])]
      .some((value) => String(value || '').toLowerCase().includes(text)));
  }, [receipts, query]);

  const filteredOutbound = useMemo(() => {
    const text = query.trim().toLowerCase();
    if (!text) return outbound;
    return outbound.filter((row) => [row.bonNo, row.antrian, row.party, row.polisi, row.pengambil, ...(row.documents || []), ...(row.items || []).flatMap((item) => [item.name, item.sku, item.stackCode])]
      .some((value) => String(value || '').toLowerCase().includes(text)));
  }, [outbound, query]);

  const pageSize = 10;
  const paginatedReceipts = filteredReceipts.slice((receiptPage - 1) * pageSize, receiptPage * pageSize);
  const paginatedOutbound = filteredOutbound.slice((outboundPage - 1) * pageSize, outboundPage * pageSize);

  useEffect(() => {
    setReceiptPage(1);
    setOutboundPage(1);
  }, [query, tab]);

  useEffect(() => {
    const receiptMax = Math.max(1, Math.ceil(filteredReceipts.length / pageSize));
    const outboundMax = Math.max(1, Math.ceil(filteredOutbound.length / pageSize));
    if (receiptPage > receiptMax) setReceiptPage(receiptMax);
    if (outboundPage > outboundMax) setOutboundPage(outboundMax);
  }, [filteredReceipts.length, filteredOutbound.length, receiptPage, outboundPage]);

  const openOutboundCorrection = (row) => setOutboundCorrection({
    row,
    party: row.party || '',
    polisi: row.polisi || '',
    pengambil: row.pengambil || '',
    keterangan: row.keterangan || '',
    reason: '',
  });

  const submitReceiptCorrection = async () => {
    if (!receiptCorrection || busy) return;
    if (receiptReason.trim().length < 3) return toast.error('Alasan koreksi minimal 3 karakter');
    setBusy(`receipt:${receiptCorrection.operationId}`);
    try {
      await api.post(`/operational-corrections/receipts/${receiptCorrection.operationId}/void`, { reason: receiptReason.trim() });
      toast.success('Penerimaan dibatalkan melalui transaksi reversal. Silakan input ulang penerimaan yang benar.');
      setReceiptCorrection(null);
      setReceiptReason('');
      await Promise.all([loadCorrections(), fetchAll()]);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusy('');
    }
  };

  const openQtyEdit = (row, item) => {
    setQtyPreview(null);
    setQtyLocations([]);
    setQtyEdit({row, item, newQty: String(item.goodQty), reason: '', correctDocumentQty: false, mode: 'normal', sourceMode: 'auto', reductions: {}});
  };
  const runQtyEdit = async (apply = false) => {
    if (!qtyEdit || busy) return;
    const newQty = Number(qtyEdit.newQty);
    if (!Number.isFinite(newQty) || newQty <= 0) return toast.error('Isi kuantitas yang valid');
    if (apply && (!qtyPreview?.allowed || qtyEdit.reason.trim().length < 3)) return toast.error('Periksa simulasi dan isi alasan');
    setBusy('qty-edit');
    const endpoint = `/operational-corrections/receipts/${qtyEdit.row.operationId}/quantity`;
    const payload = {transactionId: qtyEdit.item.transactionId, expectedQty: Number(qtyEdit.item.goodQty), newQty,
      correctDocumentQty: qtyEdit.correctDocumentQty, reason: qtyEdit.reason.trim(), mode: qtyEdit.mode, sourceMode: qtyEdit.sourceMode,
      reductions: Object.entries(qtyEdit.reductions).filter(([,qty]) => Number(qty)>0).map(([location,qty])=>({location,qty:Number(qty)}))};
    try {
      if (apply) {
        await api.put(endpoint, payload);
        toast.success('Kuantitas penerimaan telah dikoreksi');
        setQtyEdit(null); setQtyPreview(null);
        await Promise.all([loadCorrections(), fetchAll()]);
      } else {
        const result = await api.post(endpoint + '/preview', payload);
        setQtyPreview(result.data);
        setQtyLocations(result.data.locations || []);
      }
    } catch (e) { setQtyPreview(null); toast.error(apiError(e)); }
    finally { setBusy(''); }
  };

  const submitOutboundCorrection = async () => {
    if (!outboundCorrection || busy) return;
    if (outboundCorrection.reason.trim().length < 3) return toast.error('Alasan koreksi minimal 3 karakter');
    const id = outboundCorrection.row.id;
    setBusy(`outbound:${id}`);
    try {
      await api.put(`/operational-corrections/outbound/${id}`, {
        reason: outboundCorrection.reason.trim(),
        party: outboundCorrection.party,
        polisi: outboundCorrection.polisi,
        pengambil: outboundCorrection.pengambil,
        keterangan: outboundCorrection.keterangan,
      });
      toast.success('Metadata pengeluaran, Surat Jalan, dan riwayat transaksi sudah disinkronkan');
      setOutboundCorrection(null);
      await Promise.all([loadCorrections(), fetchAll()]);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusy('');
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="label-mono mb-2">SUPERADMIN · AUDIT CONTROL</div>
          <h1 className="font-display text-3xl sm:text-4xl font-bold">Koreksi Operasional</h1>
        </div>
        <button onClick={loadCorrections} disabled={loading} className="inline-flex items-center gap-2 px-4 py-2.5 rounded-lg border border-[#242f3d] text-sm hover:bg-[#141a24] disabled:opacity-50">
          <RefreshCcw size={16} className={loading ? 'animate-spin' : ''} /> Muat Ulang
        </button>
      </div>

      <div className="card-surface p-4 border border-[#7c2d12]/50 bg-[#451a03]/15">
        <div className="flex gap-3 items-start">
          <ShieldAlert size={20} className="text-[#f59e0b] shrink-0 mt-0.5" />
          <div className="text-sm text-[#c7d0dc]"><span className="font-semibold text-[#fbbf24]">Aturan koreksi:</span> penerimaan lama yang tidak menyimpan tumpukan asal akan ditolak otomatis. Ini mencegah sistem mengurangi stok dari tumpukan yang salah.</div>
        </div>
      </div>

      <div className="flex flex-wrap gap-2 items-center">
        <button onClick={() => setTab('receipt')} className={`px-4 py-2.5 rounded-lg text-sm font-semibold border ${tab === 'receipt' ? 'bg-[#2563eb]/15 border-[#2563eb] text-[#60a5fa]' : 'border-[#242f3d] text-[#9aa6b7]'}`}><RotateCcw size={15} className="inline mr-2" />Koreksi Penerimaan</button>
        <button onClick={() => setTab('outbound')} className={`px-4 py-2.5 rounded-lg text-sm font-semibold border ${tab === 'outbound' ? 'bg-[#2563eb]/15 border-[#2563eb] text-[#60a5fa]' : 'border-[#242f3d] text-[#9aa6b7]'}`}><FilePenLine size={15} className="inline mr-2" />Koreksi Pengeluaran Selesai</button>
        <div className="relative flex-1 min-w-[240px] ml-auto">
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7688]" />
          <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Cari PO, dokumen, produk, bon muat, polisi..." className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg pl-9 pr-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" />
        </div>
      </div>

      {loading ? <div className="card-surface p-10 text-center text-[#8b93a1]">Memuat data koreksi...</div> : tab === 'receipt' ? (
        <div className="space-y-3">
          {filteredReceipts.length === 0 && <div className="card-surface p-10 text-center text-[#6b7688]">Tidak ada penerimaan yang cocok.</div>}
          {paginatedReceipts.map((row) => (
            <div key={row.operationId} className="card-surface p-5">
              <div className="flex flex-wrap justify-between gap-4">
                <div>
                  <div className="flex flex-wrap items-center gap-2"><span className="font-mono text-sm text-[#93c5fd]">{row.ref || 'Tanpa referensi'}</span><span className={`text-[10px] font-mono px-2 py-1 rounded ${row.status === 'DIBATALKAN' ? 'bg-[#ef4444]/15 text-[#f87171]' : 'bg-[#22c55e]/15 text-[#4ade80]'}`}>{row.status}</span></div>
                  <div className="text-xs text-[#8b93a1] mt-1">{displayDate(row.time)} · PO {row.poNo || '—'} · {row.party || '—'}</div>
                </div>
                <button disabled={!row.correctable || Boolean(busy)} onClick={() => { setReceiptCorrection(row); setReceiptReason(''); }} className="px-4 py-2 rounded-lg text-sm border border-[#7f1d1d] text-[#fca5a5] hover:bg-[#7f1d1d]/20 disabled:opacity-40 disabled:cursor-not-allowed">Batalkan Penerimaan</button>
              </div>
              <div className="mt-4 grid grid-cols-1 lg:grid-cols-2 gap-2">
                {(row.items || []).map((item, index) => <div key={`${item.transactionId}-${index}`} className="rounded-lg border border-[#202a38] bg-[#0b0f17] p-3"><div className="font-medium text-sm">{item.product}</div><div className="text-xs text-[#8b93a1] mt-1">{item.sku || '—'} · {qtyText(item)} · Lokasi {item.receiptLocation || item.stackCode || '—'}</div>{row.status === 'AKTIF' && Number(item.goodQty) > 0 && <button disabled={Boolean(busy)} onClick={() => openQtyEdit(row, item)} className="mt-2 rounded-lg border border-[#2563eb] px-3 py-2 text-xs text-[#60a5fa]">Edit Kuantitas</button>}</div>)}
              </div>
              {!row.correctable && <div className="mt-3 text-xs text-[#f59e0b]">Tidak dapat dikoreksi otomatis: {row.reason}</div>}
              {row.voidReason && <div className="mt-3 text-xs text-[#8b93a1]">Alasan koreksi: {row.voidReason} · {row.voidedBy || '—'} · {displayDate(row.voidedAt)}</div>}
            </div>
          ))}
          <PaginationControls page={receiptPage} totalItems={filteredReceipts.length} pageSize={pageSize} onChange={setReceiptPage} label="koreksi penerimaan" />
        </div>
      ) : (
        <div className="space-y-3">
          {filteredOutbound.length === 0 && <div className="card-surface p-10 text-center text-[#6b7688]">Tidak ada pengeluaran selesai yang cocok.</div>}
          {paginatedOutbound.map((row) => (
            <div key={row.id} className="card-surface p-5">
              <div className="flex flex-wrap justify-between gap-4">
                <div><div className="flex flex-wrap gap-2 items-center"><span className="font-mono text-sm text-[#93c5fd]">{row.bonNo || 'Bon Muat —'}</span><span className="text-[10px] font-mono px-2 py-1 rounded bg-[#22c55e]/15 text-[#4ade80]">SELESAI</span></div><div className="text-xs text-[#8b93a1] mt-1">{(row.documents || []).join(' · ')} · Antrian {row.antrian || '—'} · {displayDate(row.completedAt)}</div></div>
                <button disabled={Boolean(busy)} onClick={() => openOutboundCorrection(row)} className="px-4 py-2 rounded-lg text-sm border border-[#2563eb] text-[#60a5fa] hover:bg-[#2563eb]/15 disabled:opacity-40">Koreksi Metadata</button>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 mt-4 text-sm"><div><div className="label-mono text-[9px]">Penerima</div><div>{row.party || '—'}</div></div><div><div className="label-mono text-[9px]">Kendaraan</div><div>{row.polisi || '—'} · {row.pengambil || '—'}</div></div><div><div className="label-mono text-[9px]">Surat Jalan</div><div>{row.suratJalanNo || '—'}</div></div></div>
              {(row.correctionHistory || []).length > 0 && <div className="mt-3 text-xs text-[#f59e0b]">Sudah dikoreksi {row.correctionHistory.length} kali. Riwayat lama tetap disimpan.</div>}
            </div>
          ))}
          <PaginationControls page={outboundPage} totalItems={filteredOutbound.length} pageSize={pageSize} onChange={setOutboundPage} label="koreksi pengeluaran" />
        </div>
      )}

      {qtyEdit && <div className="fixed inset-0 z-[120] bg-black/75 overflow-y-auto flex items-start justify-center p-4">
        <div className="card-surface w-full max-w-2xl p-5 space-y-4 border border-[#2563eb] my-2">
          <h2 className="text-xl font-bold">Edit Kuantitas Penerimaan</h2>
          <div className="text-sm">{qtyEdit.row.ref} · {qtyEdit.item.sku} · {displayDate(qtyEdit.row.time)}</div>
          <div className="text-sm">Sebelumnya: {formatNum(Number(qtyEdit.item.goodQty))} {qtyEdit.item.unit}</div>
          <label className="block text-sm">Kuantitas benar
            <input disabled={Boolean(busy)} type="number" min="0.000001" step="any" value={qtyEdit.newQty} onChange={e => {setQtyEdit({...qtyEdit, newQty:e.target.value});setQtyPreview(null);}} className="block w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg p-3 mt-1"/>
          </label>
          <div className="text-sm">Selisih: {formatNum(Number(qtyEdit.newQty || 0) - Number(qtyEdit.item.goodQty))} {qtyEdit.item.unit} · Kuantum baru: {formatNum(Number(qtyEdit.newQty || 0) * Number(qtyEdit.item.weight || 0))}</div>
          <label className="flex gap-2 text-sm"><input type="checkbox" disabled={Boolean(busy)} checked={qtyEdit.correctDocumentQty} onChange={e => {setQtyEdit({...qtyEdit, correctDocumentQty:e.target.checked});setQtyPreview(null);}}/> Koreksi juga kuantitas dokumen PO/TM apabila seluruh penerimaan berasal dari transaksi ini</label>
          <label className="block text-sm">Mode koreksi
            <select disabled={Boolean(busy)} value={qtyEdit.mode} onChange={e=>{setQtyEdit({...qtyEdit,mode:e.target.value,sourceMode:'auto',reductions:{}});setQtyPreview(null);setQtyLocations([]);}} className="block w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg p-3 mt-1">
              <option value="normal">Normal — tumpukan asal</option><option value="historical">Historis — pilih sumber pengurangan</option>
            </select>
          </label>
          {qtyEdit.mode === 'historical' && <div className="space-y-2">
            <label className="block text-sm">Sumber pengurangan stok
              <select disabled={Boolean(busy)} value={qtyEdit.sourceMode} onChange={e=>{setQtyEdit({...qtyEdit,sourceMode:e.target.value});setQtyPreview(null);}} className="block w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg p-3 mt-1">
                <option value="auto">Otomatis — prioritaskan belum terpetakan</option>
                <option value="unmapped">Belum ditempatkan saja</option>
                <option value="origin">Tumpukan asal saja</option>
                <option value="manual">Pilih satu atau beberapa lokasi</option>
              </select>
            </label>
            <p className="text-xs text-[#fbbf24]">Mode otomatis tidak mengurangi tumpukan fisik tanpa pilihan eksplisit. Konflik lot dan kekurangan stok tetap memblokir penyimpanan.</p>
            {qtyEdit.sourceMode === 'manual' && (qtyLocations.length ? <div className="max-h-64 overflow-y-auto rounded-lg border border-[#242f3d]">
              <table className="w-full text-xs"><thead><tr><th className="p-2 text-left">Lokasi</th><th className="p-2 text-right">Tersedia</th><th className="p-2">Pengurangan</th></tr></thead><tbody>
              {qtyLocations.map(loc=><tr key={loc.location} className="border-t border-[#242f3d]"><td className="p-2">{loc.location === 'UNMAPPED' ? 'Belum ditempatkan' : loc.location}</td><td className="p-2 text-right">{formatNum(loc.available)}</td><td className="p-2"><input disabled={Boolean(busy)} type="number" min="0" max={loc.available} step="any" value={qtyEdit.reductions[loc.location] || ''} onChange={e=>{setQtyEdit({...qtyEdit,reductions:{...qtyEdit.reductions,[loc.location]:e.target.value}});setQtyPreview(null);}} className="w-full min-w-[80px] bg-[#0b0f17] border border-[#242f3d] rounded p-2"/></td></tr>)}
              </tbody></table></div> : <p className="text-xs">Klik Simulasi untuk memuat daftar lokasi dan saldo tersedia.</p>)}
          </div>}
          <textarea disabled={Boolean(busy)} rows={3} placeholder="Alasan koreksi wajib" value={qtyEdit.reason} onChange={e=>setQtyEdit({...qtyEdit,reason:e.target.value})} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg p-3"/>
          {qtyPreview && <div className="rounded-lg border border-[#242f3d] p-3 text-sm space-y-2">
            <div className={qtyPreview.allowed ? 'text-green-400' : 'text-amber-400'}>{qtyPreview.allowed ? 'Validasi lolos' : 'Koreksi tidak aman — tidak akan disimpan'}</div>
            <div>Stok produk: {formatNum(qtyPreview.stock)} → {formatNum(qtyPreview.stockAfter)}</div>
            <div>Tumpukan {qtyPreview.stackCode}: {formatNum(qtyPreview.stackQty)} → {formatNum(qtyPreview.stackAfter)}</div>
            <div>Lot telah terpakai: {formatNum(qtyPreview.lotUsed)}</div>
            {qtyPreview.mode === 'historical' && <>
              <div>Terpetakan: {formatNum(qtyPreview.allocated)} → {formatNum(qtyPreview.mappedAfter)}</div>
              <div>Belum terpetakan: {formatNum(qtyPreview.unmappedBefore)} → {formatNum(qtyPreview.unmappedAfter)}</div>
              {(qtyPreview.reductions || []).map(r=><div key={r.location}>Pengurangan {r.location === 'UNMAPPED' ? 'Belum ditempatkan' : r.location}: {formatNum(r.qty)}</div>)}
              <div>Sisa koreksi belum dialokasikan: {formatNum(qtyPreview.remainingReduction)}</div>
              {!!qtyPreview.lotUsage?.length && <details className="border border-[#7c2d12] rounded p-2"><summary className="cursor-pointer text-[#fbbf24]">Dokumen pengeluaran yang memakai lot asal</summary>{qtyPreview.lotUsage.map(l=><div key={l.document} className="text-xs">{l.document}: {formatNum(l.qty)}</div>)}</details>}
              {(qtyPreview.lotConflicts || []).map(c=><details key={c.location} className="border border-[#7c2d12] rounded p-2"><summary className="cursor-pointer text-[#fbbf24]">Rincian konflik lot {c.location}</summary>{c.lots.map(l=><div key={l.id} className="text-xs">{l.sourceRef || l.id}: {formatNum(l.remainingQty)}</div>)}</details>)}
            </>}
            {(qtyPreview.errors || []).map((message,index)=><div key={index} className="text-amber-400">{message}</div>)}
          </div>}
          <div className="flex flex-wrap justify-end gap-2">
            <button disabled={Boolean(busy)} onClick={()=>{setQtyEdit(null);setQtyPreview(null);}} className="px-4 py-2 border rounded-lg">Batal</button>
            <button disabled={Boolean(busy)} onClick={()=>runQtyEdit(false)} className="px-4 py-2 border rounded-lg">Simulasi</button>
            <button disabled={Boolean(busy) || !qtyPreview?.allowed || qtyEdit.reason.trim().length < 3} onClick={()=>runQtyEdit(true)} className="btn-primary px-4 py-2 rounded-lg disabled:opacity-40">Simpan Koreksi</button>
          </div>
        </div>
      </div>}

      {receiptCorrection && <div className="fixed inset-0 z-[120] bg-black/75 overflow-y-auto flex items-start sm:items-center justify-center p-4 sm:p-6">
        <div className="card-surface w-full max-w-2xl p-5 sm:p-6 border border-[#7f1d1d] shadow-2xl">
          <div className="flex items-start justify-between gap-4">
            <div>
              <div className="label-mono text-[9px] text-[#fca5a5] mb-1">KOREKSI PENERIMAAN SELESAI</div>
              <h2 className="font-display text-xl font-bold">Konfirmasi Reversal Penerimaan</h2>
              <p className="text-sm text-[#8b93a1] mt-1">Seluruh penerimaan <span className="font-mono text-[#e7ebf2]">{receiptCorrection.ref}</span> pada operasi ini akan dibalik. Setelah itu input ulang penerimaan dengan data yang benar.</p>
            </div>
            <button disabled={Boolean(busy)} onClick={() => setReceiptCorrection(null)} className="shrink-0 p-2 rounded-lg border border-[#242f3d] hover:bg-[#141a24] disabled:opacity-50" aria-label="Tutup">
              <X size={16} />
            </button>
          </div>

          <div className="mt-4 rounded-lg border border-[#3f1d1d] bg-[#1f0d0d] p-3">
            <div className="text-xs text-[#fca5a5] font-semibold">Data yang akan direversal</div>
            <div className="text-xs text-[#cbd5e1] mt-1">{displayDate(receiptCorrection.time)} · PO {receiptCorrection.poNo || '—'} · {receiptCorrection.party || '—'}</div>
            <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-2">
              {(receiptCorrection.items || []).map((item, index) => (
                <div key={`${item.transactionId}-modal-${index}`} className="rounded-lg border border-[#382020] bg-[#0b0f17] p-3">
                  <div className="font-medium text-sm">{item.product}</div>
                  <div className="text-xs text-[#8b93a1] mt-1">{item.sku || '—'} · {qtyText(item)} · Lokasi {item.receiptLocation || item.stackCode || '—'}</div>
                </div>
              ))}
            </div>
          </div>

          <label className="block text-xs text-[#cbd5e1] mt-4 mb-1.5">Alasan koreksi <span className="text-[#f87171]">*</span></label>
          <textarea autoFocus rows="3" value={receiptReason} onChange={(e) => setReceiptReason(e.target.value)} placeholder="Contoh: salah input kuantum penerimaan kendaraan" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#ef4444]" />
          <div className="text-[10px] text-[#6b7688] mt-1">Minimal 3 karakter. Reversal akan tercatat pada audit trail dan stok/tumpukan dikembalikan secara otomatis.</div>

          <div className="flex flex-col-reverse sm:flex-row gap-2 justify-end mt-5">
            <button disabled={Boolean(busy)} onClick={() => setReceiptCorrection(null)} className="px-4 py-2 rounded-lg border border-[#242f3d] disabled:opacity-50">Batal</button>
            <button disabled={Boolean(busy) || receiptReason.trim().length < 3} onClick={submitReceiptCorrection} className="px-4 py-2 rounded-lg bg-[#b91c1c] text-white disabled:opacity-40 disabled:cursor-not-allowed">
              {busy ? 'Memproses...' : 'Buat Reversal'}
            </button>
          </div>
        </div>
      </div>}

      {tab === 'outbound' && outboundCorrection && <div className="card-surface p-5 border border-[#1d4ed8]">
        <h2 className="font-display text-xl font-bold">Koreksi Metadata Pengeluaran</h2>
        <p className="text-sm text-[#8b93a1] mt-1">Tidak mengubah kuantum, produk, tumpukan, atau dokumen sumber. Perubahan akan diterapkan ke Pengeluaran, Surat Jalan, dan transaksi keluar.</p>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mt-4"><input value={outboundCorrection.party} onChange={(e) => setOutboundCorrection({ ...outboundCorrection, party: e.target.value })} placeholder="Penerima barang" className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /><input value={outboundCorrection.polisi} onChange={(e) => setOutboundCorrection({ ...outboundCorrection, polisi: e.target.value })} placeholder="Nomor polisi" className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /><input value={outboundCorrection.pengambil} onChange={(e) => setOutboundCorrection({ ...outboundCorrection, pengambil: e.target.value })} placeholder="Sopir / pengambil" className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /><input value={outboundCorrection.keterangan} onChange={(e) => setOutboundCorrection({ ...outboundCorrection, keterangan: e.target.value })} placeholder="Keterangan dokumen" className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /></div>
        <textarea rows="3" value={outboundCorrection.reason} onChange={(e) => setOutboundCorrection({ ...outboundCorrection, reason: e.target.value })} placeholder="Alasan koreksi wajib" className="w-full mt-3 bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" />
        <div className="flex gap-2 justify-end mt-3"><button disabled={Boolean(busy)} onClick={() => setOutboundCorrection(null)} className="px-4 py-2 rounded-lg border border-[#242f3d]">Batal</button><button disabled={Boolean(busy)} onClick={submitOutboundCorrection} className="btn-primary px-4 py-2 rounded-lg disabled:opacity-50">{busy ? 'Menyimpan...' : 'Simpan Koreksi'}</button></div>
      </div>}
    </div>
  );
};

export default KoreksiOperasional;
