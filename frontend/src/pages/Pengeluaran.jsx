import React, { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Printer, MonitorSmartphone, Play, CheckCircle2, RotateCcw, Link2, Search } from 'lucide-react';
import { useData } from '../context/DataContext';
import { formatNum, formatDate } from '../mock';
import { toast } from 'sonner';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '../components/ui/dialog';
import api, { apiError, downloadApiFile, printApiFile } from '../lib/api';
import { stackCodes } from '../lib/warehouses';
import { hasPermission } from '../lib/permissions';
import PaginationControls from '../components/PaginationControls';
import { completeThenPrint } from '../lib/outboundCompletion';
import { usePagedRead } from '../lib/usePagedRead';


const STATUS = {
  'Menunggu': { c: '#eab308', bg: 'rgba(234,179,8,.15)' },
  'Sedang Dimuat': { c: '#3b82f6', bg: 'rgba(59,130,246,.15)' },
  'Selesai': { c: '#22c55e', bg: 'rgba(34,197,94,.15)' },
  'Dibatalkan': { c: '#ef4444', bg: 'rgba(239,68,68,.14)' },
};
const escapeHtml = (value) => String(value ?? '')
  .replaceAll('&', '&amp;')
  .replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;')
  .replaceAll("'", '&#039;');

const measureSummary = (items = []) => {
  const totals = {};
  items.forEach((item) => { const unit = item.measureUnit || 'kg'; totals[unit] = (totals[unit] || 0) + Number(item.berat || 0); });
  return Object.entries(totals).filter(([, value]) => Math.abs(value) > 1e-9).map(([unit, value]) => `${formatNum(value)} ${unit}`).join(' + ') || '—';
};

const printDateWib = (value) => {
  try {
    return new Intl.DateTimeFormat('id-ID', {
      timeZone: 'Asia/Jakarta',
      day: '2-digit', month: '2-digit', year: 'numeric',
      hour: '2-digit', minute: '2-digit', hour12: false,
    }).format(new Date(value || Date.now())).replace(',', '');
  } catch (_) {
    return String(value || '');
  }
};

const wibParts = (value = new Date()) => {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Jakarta',
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  }).formatToParts(new Date(value));
  const map = Object.fromEntries(parts.filter((part) => part.type !== 'literal').map((part) => [part.type, part.value]));
  return {
    date: `${map.year}-${map.month}-${map.day}`,
    minutes: Number(map.hour) * 60 + Number(map.minute),
  };
};

const loadingCutoffStatus = (startedAt) => {
  if (!startedAt) return 'NORMAL';
  const started = wibParts(startedAt);
  const current = wibParts();
  if (started.minutes >= 16 * 60) return 'LEMBUR_PENUH';
  if (started.date !== current.date || current.minutes >= 16 * 60) return 'LEMBUR_PARSIAL';
  return 'NORMAL';
};

const DocumentBalance = ({ documentNo }) => {
  const [balance, setBalance] = useState(null);
  const [busy, setBusy] = useState(false);
  const refresh = async () => {
    setBusy(true);
    try {
      const { data } = await api.get('/outbound-document-balance', { params: { documentNo } });
      setBalance(data);
    } catch (error) {
      toast.error(apiError(error));
    } finally {
      setBusy(false);
    }
  };
  return <div className="mt-2 rounded border border-[#263244] p-2">
    <button type="button" disabled={busy} onClick={refresh} className="text-[#93c5fd] text-xs disabled:opacity-50">
      {documentNo} · {busy ? 'Memuat saldo...' : 'Lihat / perbarui kuantum'}
    </button>
    {balance?.exists && balance.items.map((item) => <div key={item.productId} className="mt-1 text-[11px] text-[#aab4c4]">
      {item.name}: Awal {formatNum(item.orderedQty)} · Terambil {formatNum(item.completedQty)} · Reservasi {formatNum(item.reservedQty)} · <b>Sisa {formatNum(item.remainingQty)} {item.unit}</b>
    </div>)}
    {balance && !balance.exists && <div className="mt-1 text-[11px] text-[#fbbf24]">Dokumen lama: kuantum awal belum tercatat. Isi total asli saat pengambilan berikutnya.</div>}
  </div>;
};

const Pengeluaran = () => {
  const { user, outboundRevision, settings, stackAllocations, startOutboundLoad, completeOutboundLoad, createConsignmentReturn, createSalesReturn, settleOutboundDocument, settleOutboundDocuments, correctOutboundSettlement, cancelOutboundLoad, editOutboundLoad, recordLoadingFeePayment, changeOutboundVehiclePlate, correctOutboundStack, correctOutboundDocumentNumber, refreshOutboundAfterCompletion } = useData();
  const STACKS = stackCodes(settings?.warehouses);
  const navigate = useNavigate();
  const [filter, setFilter] = useState('Aktif');
  const [query, setQuery] = useState('');
  const [busyId, setBusyId] = useState('');
  const [documentModal, setDocumentModal] = useState(null);
  const [settlementCorrectionModal, setSettlementCorrectionModal] = useState(null);
  const [costBusy, setCostBusy] = useState(false);
  const [paymentModal, setPaymentModal] = useState(null);
  const [cancelModal, setCancelModal] = useState(null);
  const [editModal, setEditModal] = useState(null);
  const [vehiclePlateModal, setVehiclePlateModal] = useState(null);
  const [stackCorrectionModal, setStackCorrectionModal] = useState(null);
  const [documentNumberCorrectionModal, setDocumentNumberCorrectionModal] = useState(null);
  const [loadingCompletionModal, setLoadingCompletionModal] = useState(null);
  const [page, setPage] = useState(1);
  const [summaryOpen, setSummaryOpen] = useState(false);
  const [summaryState, setSummaryState] = useState({ status: 'idle', rows: [] });
  const isSuperadmin = user?.role === 'Administrator' || user?.role === 'Superadmin';
  const canOperateOutbound = hasPermission(user?.role, 'outbound');

  const pageSize = 10;
  const result = usePagedRead('/outbound-loads/page', { page, pageSize, status: filter, q: query.trim().slice(0, 200) },
    { refreshKey: outboundRevision, paused: Boolean(busyId || costBusy), pollMs: 30000 });
  const paginatedList = result.items;
  const suratJalan = result.suratJalan;
  useEffect(() => { setPage(1); }, [filter, query]);
  useEffect(() => {
    if (result.status === 'ready') {
      const maxPage = Math.max(1, Math.ceil(result.total / pageSize));
      if (page > maxPage) setPage(maxPage);
    }
  }, [result.status, result.total, page]);

  useEffect(() => {
    if (!summaryOpen) { setSummaryState({ status: 'idle', rows: [] }); return undefined; }
    const controller = new AbortController();
    setSummaryState({ status: 'loading', rows: [] });
    api.get('/outbound-loads/consignment-summary-sources', { signal: controller.signal })
      .then(({ data }) => { if (!controller.signal.aborted) setSummaryState({ status: 'ready', rows: data }); })
      .catch(() => { if (!controller.signal.aborted) setSummaryState({ status: 'error', rows: [] }); });
    return () => controller.abort();
  }, [summaryOpen, outboundRevision]);

  const findFinalSJ = (load) => suratJalan.find((sj) => sj.id === load.surat_jalan_id || sj.load_id === load.id);
  const printBon = (load) => printApiFile(`/export/bon-muat-v2/${load.id}.pdf`).catch((e) => toast.error(apiError(e)));
  const printSuratJalan = (sj) => sj ? printApiFile(`/export/surat-jalan/${sj.id}.pdf`).catch((e) => toast.error(apiError(e))) : toast.error('Surat Jalan belum tersedia');
  const printWeighingForm = (load) => printApiFile(`/export/weighing-form/outbound/${load.id}.pdf`).catch((e) => toast.error(apiError(e)));
  const sourceDocumentFor = (load, item) => item.documentNo || load.ref || '';
  const linkedUsageFor = (load, sourceDocumentNo, productId) => (load.document_links || []).reduce((total, link) => {
    if (link.type === 'SO' && Array.isArray(link.sources)) {
      return total + link.sources
        .filter((allocation) => allocation.sourceDocumentNo === sourceDocumentNo)
        .reduce((sourceTotal, allocation) => sourceTotal + (allocation.items || [])
          .filter((item) => item.productId === productId)
          .reduce((sum, item) => sum + Number(item.qty || 0), 0), 0);
    }
    const linkSource = link.sourceDocumentNo || load.ref || '';
    if (linkSource !== sourceDocumentNo) return total;
    return total + (link.items || []).filter((item) => item.productId === productId).reduce((sum, item) => sum + (['CR', 'CR_FISIK', 'RETUR'].includes(link.type) ? Number(item.goodQty || 0) + Number(item.damagedQty || 0) : Number(item.qty || 0)), 0);
  }, 0);
  const administrativeCrFor = (load, sourceDocumentNo) => (load.document_links || []).find((link) => (
    link.type === 'CR'
    && link.administrativeOnly
    && (link.sourceDocumentNo || load.ref || '') === sourceDocumentNo
  ));
  const sourceItemsFor = (load, sourceDocumentNo) => {
    const grouped = {};
    (load.items || []).filter((item) => sourceDocumentFor(load, item) === sourceDocumentNo).forEach((item) => { grouped[item.productId] = grouped[item.productId] || { ...item, qty: 0, documentNo: sourceDocumentNo }; grouped[item.productId].qty += Number(item.qty || 0); });
    return Object.values(grouped);
  };
  const sourceHasRemaining = (load, sourceDocumentNo) => sourceItemsFor(load, sourceDocumentNo).some((item) => remainingQty(load, item, sourceDocumentNo) > 1e-9);
  const remainingQty = (load, source, sourceDocumentNo = sourceDocumentFor(load, source)) => Math.max(Number(source.qty || 0) - linkedUsageFor(load, sourceDocumentNo, source.productId), 0);
  const historyQty = (link, item) => ['CR', 'CR_FISIK', 'RETUR', 'SO_RETUR'].includes(link.type)
    ? Number(item.goodQty || 0) + Number(item.damagedQty || 0)
    : Number(item.qty || 0);
  const historyLinksForSource = (load, sourceDocumentNo) => (load.document_links || []).flatMap((link) => {
    if (link.type === 'SO' && Array.isArray(link.sources)) {
      return (link.sources || [])
        .filter((source) => source.sourceDocumentNo === sourceDocumentNo)
        .map((source) => ({ ...link, historyItems: source.items || [], historyCrDocumentNo: source.crDocumentNo || link.crDocumentNo || '' }));
    }
    const linkSource = link.sourceDocumentNo || load.ref || '';
    return linkSource === sourceDocumentNo ? [{ ...link, historyItems: link.items || [] }] : [];
  });
  const consignmentSummary = Object.values(summaryState.rows.filter((load) => ['MEMO', 'ND'].includes(load.document_type) && load.consignment_destination && load.status === 'Selesai').reduce((result, load) => {
    (load.documents || [load.ref]).forEach((sourceDocumentNo) => sourceItemsFor(load, sourceDocumentNo).forEach((item) => {
      const qty = remainingQty(load, item, sourceDocumentNo);
      if (qty <= 0) return;
      const key = `${load.consignment_destination}|${load.consignment_zone || 'Unit 18'}|${item.productId}|${item.channel || ''}`;
      result[key] = result[key] || { destination: load.consignment_destination, zone: load.consignment_zone || 'Unit 18', name: item.name, unit: item.unit, qty: 0 };
      result[key].qty += qty;
    }));
    return result;
  }, {}));
  const isReturnMode = (mode) => ['CR', 'CR_FISIK', 'RETUR', 'SO_RETUR'].includes(mode);
  const salesReturnRemaining = (load, item, sourceDocumentNo) => {
    const returned = (load.document_links || []).filter((link) => link.type === 'SO_RETUR' && link.sourceDocumentNo === sourceDocumentNo).reduce((total, link) => total + (link.items || []).filter((entry) => entry.productId === item.productId).reduce((sum, entry) => sum + Number(entry.goodQty || 0) + Number(entry.damagedQty || 0), 0), 0);
    return Math.max(Number(item.qty || 0) - returned, 0);
  };
  const returnItemsFor = (load, mode, sourceDocumentNo) => sourceItemsFor(load, sourceDocumentNo).map((item) => {
    const remaining = mode === 'SO_RETUR' ? salesReturnRemaining(load, item, sourceDocumentNo) : remainingQty(load, item, sourceDocumentNo);
    return { productId: item.productId, name: item.name, unit: item.unit, sourceQty: Number(item.qty || 0), goodQty: 0, stackCode: item.location || '', placements: [{ goodQty: 0, stackCode: item.location || '' }], damagedQty: 0, remaining };
  });
  const settlementQtyFor = (load, batchId, sourceDocumentNo, productId) => (load.document_links || [])
    .filter((link) => link.type === 'SO' && String(link.settlementBatchId || '') === String(batchId || ''))
    .reduce((total, link) => {
      if (Array.isArray(link.sources)) {
        return total + link.sources
          .filter((source) => source.sourceDocumentNo === sourceDocumentNo)
          .reduce((sourceTotal, source) => sourceTotal + (source.items || [])
            .filter((item) => item.productId === productId)
            .reduce((sum, item) => sum + Number(item.qty || 0), 0), 0);
      }
      if ((link.sourceDocumentNo || load.ref || '') !== sourceDocumentNo) return total;
      return total + (link.items || []).filter((item) => item.productId === productId).reduce((sum, item) => sum + Number(item.qty || 0), 0);
    }, 0);

  const soSourceRowsFor = (anchorLoad, correctionBatchId = '', sourceLoads = []) => {
    const anchorSourceDocument = (anchorLoad.documents || [anchorLoad.ref])[0] || anchorLoad.ref || '';
    return sourceLoads
    .filter((load) => load.status === 'Selesai' && load.document_type === anchorLoad.document_type)
    .flatMap((load) => (load.documents || [load.ref]).flatMap((sourceDocumentNo) => sourceItemsFor(load, sourceDocumentNo).map((item) => {
      const currentQty = correctionBatchId ? settlementQtyFor(load, correctionBatchId, sourceDocumentNo, item.productId) : 0;
      const available = remainingQty(load, item, sourceDocumentNo) + currentQty;
      return {
        loadId: load.id,
        bonNo: load.bon_no,
        sourceDocumentNo,
        productId: item.productId,
        name: item.name,
        unit: item.unit,
        party: (load.document_parties || load.so_document_parties || {})[String(sourceDocumentNo || '').trim().toUpperCase()] || load.party || '',
        remaining: available,
        qty: correctionBatchId ? currentQty : 0,
        currentQty,
        isCurrent: load.id === anchorLoad.id && sourceDocumentNo === anchorSourceDocument,
      };
    }).filter((row) => row.remaining > 0)))
    .sort((a, b) => Number(b.isCurrent) - Number(a.isCurrent) || a.sourceDocumentNo.localeCompare(b.sourceDocumentNo) || a.name.localeCompare(b.name));
  };

  const fillAllSameSource = (modal, setter) => {
    if (!modal) return;
    const sourceDocumentNo = (modal.load.documents || [modal.load.ref])[0] || modal.load.ref || '';
    setter({
      ...modal,
      sources: (modal.sources || []).map((row) => ({
        ...row,
        qty: row.sourceDocumentNo === sourceDocumentNo ? Number(row.remaining || 0) : 0,
      })),
    });
  };

  const openSettlementCorrection = async (load) => {
    if (busyId) return;
    const localLinks = (load.document_links || []).filter((link) => link.type === 'SO' && link.settlementBatchId);
    if (!localLinks.length) {
      toast.error('Tautan SO ini belum memiliki batch koreksi');
      return;
    }
    const link = localLinks[localLinks.length - 1];
    const batchId = link.settlementBatchId;
    setBusyId(load.id);
    try {
    const { data: sourceLoads } = await api.get('/outbound-loads/settlement-sources', { params: { documentType: load.document_type } });
    const batchLinks = sourceLoads.flatMap((row) => (row.document_links || [])
      .filter((entry) => entry.type === 'SO' && entry.settlementBatchId === batchId));
    const sourceDocuments = new Set(batchLinks.flatMap((entry) => {
      if (Array.isArray(entry.sources)) return entry.sources.map((source) => source.sourceDocumentNo).filter(Boolean);
      return [entry.sourceDocumentNo].filter(Boolean);
    }));
    const sources = soSourceRowsFor(load, batchId, sourceLoads).filter((row) => sourceDocuments.has(row.sourceDocumentNo));
    setSettlementCorrectionModal({
      load,
      batchId,
      documentNo: link.no || '',
      party: link.party || load.party || '',
      note: link.note || '',
      reason: '',
      sources,
    });
    } catch (error) { toast.error(apiError(error)); } finally { setBusyId(''); }
  };

  const updateSettlementCorrectionSource = (index, patch) => setSettlementCorrectionModal((prev) => ({
    ...prev,
    sources: prev.sources.map((item, i) => i === index ? { ...item, ...patch } : item),
  }));

  const saveSettlementCorrection = async () => {
    if (!settlementCorrectionModal || busyId) return;
    const documentNo = String(settlementCorrectionModal.documentNo || '').trim();
    const party = String(settlementCorrectionModal.party || '').trim();
    const reason = String(settlementCorrectionModal.reason || '').trim();
    if (!documentNo) return toast.error('Isi nomor SO');
    if (!party) return toast.error('Isi Penerima/Tujuan SO');
    if (reason.length < 3) return toast.error('Isi alasan koreksi minimal 3 karakter');
    const selected = (settlementCorrectionModal.sources || []).filter((row) => Number(row.qty || 0) > 0);
    if (!selected.length) return toast.error('Isi kuantum SO minimal pada satu pemuatan');
    const invalid = selected.find((row) => Number(row.qty || 0) > Number(row.remaining || 0) + 1e-9);
    if (invalid) return toast.error(`Alokasi ${invalid.sourceDocumentNo} melebihi kapasitas yang dapat dikoreksi`);

    const grouped = {};
    selected.forEach((row) => {
      const key = `${row.loadId}|${row.sourceDocumentNo}`;
      grouped[key] = grouped[key] || { loadId: row.loadId, sourceDocumentNo: row.sourceDocumentNo, items: [] };
      grouped[key].items.push({ productId: row.productId, qty: Number(row.qty) });
    });

    if (!window.confirm(`Simpan koreksi penyelesaian ${documentNo}? Koreksi ini hanya mengubah hubungan dokumen dan tidak mengubah stok fisik.`)) return;
    setBusyId(settlementCorrectionModal.load.id);
    try {
      const result = await correctOutboundSettlement(settlementCorrectionModal.batchId, {
        documentNo,
        party,
        note: settlementCorrectionModal.note || '',
        reason,
        cancel: false,
        sources: Object.values(grouped),
      });
      toast.success(`Penyelesaian SO dikoreksi: ${formatNum(result?.oldSettledQty || 0)} → ${formatNum(result?.newSettledQty || 0)}`);
      setSettlementCorrectionModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const cancelSettlementCorrection = async () => {
    if (!settlementCorrectionModal || busyId) return;
    const reason = String(settlementCorrectionModal.reason || '').trim();
    if (reason.length < 3) return toast.error('Isi alasan pembatalan minimal 3 karakter');
    if (!window.confirm(`Batalkan seluruh tautan ${settlementCorrectionModal.documentNo} pada batch ini? Outstanding dokumen sumber akan kembali, stok fisik tidak berubah.`)) return;
    setBusyId(settlementCorrectionModal.load.id);
    try {
      await correctOutboundSettlement(settlementCorrectionModal.batchId, {
        reason,
        cancel: true,
        sources: [],
      });
      toast.success('Tautan SO dibatalkan dan outstanding dokumen sumber dikembalikan');
      setSettlementCorrectionModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const openLinkedDocument = async (load, mode) => {
    if (busyId) return;
    const documents = load.documents || [load.ref];
    let sourceDocumentNo = documents[0] || '';
    if (mode === 'SO') {
      setBusyId(load.id);
      try {
        const { data: sourceLoads } = await api.get('/outbound-loads/settlement-sources', { params: { documentType: load.document_type } });
        setDocumentModal({ load, mode, documentNo: '', party: '', note: '', sources: soSourceRowsFor(load, '', sourceLoads) });
      } catch (error) { toast.error(apiError(error)); } finally { setBusyId(''); }
      return;
    }
    if (mode === 'CR') {
      sourceDocumentNo = documents.find((doc) => !administrativeCrFor(load, doc)) || sourceDocumentNo;
      setDocumentModal({
        load,
        mode,
        documentNo: '',
        note: '',
        sourceDocumentNo,
        items: returnItemsFor(load, mode, sourceDocumentNo),
        administrativeOnly: true,
        physicalRealization: false,
      });
      return;
    }
    if (mode === 'CR_FISIK') {
      sourceDocumentNo = documents.find((doc) => administrativeCrFor(load, doc) && sourceHasRemaining(load, doc)) || sourceDocumentNo;
      const cr = administrativeCrFor(load, sourceDocumentNo);
      if (!cr) return toast.error('Catat nomor CR terlebih dahulu');
      setDocumentModal({
        load,
        mode,
        documentNo: cr.no || '',
        crDocumentNo: cr.no || '',
        note: '',
        sourceDocumentNo,
        items: returnItemsFor(load, mode, sourceDocumentNo),
        administrativeOnly: false,
        physicalRealization: true,
      });
      return;
    }
    setDocumentModal({
      load,
      mode,
      documentNo: '',
      note: '',
      sourceDocumentNo,
      items: returnItemsFor(load, mode, sourceDocumentNo),
      administrativeOnly: false,
      physicalRealization: false,
    });
  };
  const updateDocumentItem = (index, patch) => setDocumentModal((prev) => ({ ...prev, items: prev.items.map((item, i) => i === index ? { ...item, ...patch } : item) }));
  const updateSettlementSource = (index, patch) => setDocumentModal((prev) => ({ ...prev, sources: prev.sources.map((item, i) => i === index ? { ...item, ...patch } : item) }));
  const updateReturnPlacement = (itemIndex, placementIndex, patch) => updateDocumentItem(itemIndex, { placements: documentModal.items[itemIndex].placements.map((placement, index) => index === placementIndex ? { ...placement, ...patch } : placement) });
  const saveLinkedDocument = async () => {
    if (!documentModal?.documentNo.trim()) return toast.error(`Isi nomor dokumen ${documentModal?.mode}`);
    setBusyId(documentModal.load.id);
    try {
      if (documentModal.mode === 'SO') {
        if (!String(documentModal.party || '').trim()) return toast.error('Isi Penerima/Tujuan SO');
        const selected = (documentModal.sources || []).filter((row) => Number(row.qty || 0) > 0);
        if (!selected.length) return toast.error('Isi alokasi kuantum SO pada minimal satu dokumen sumber');
        const invalid = selected.find((row) => Number(row.qty || 0) > Number(row.remaining || 0) + 1e-9);
        if (invalid) return toast.error(`Alokasi ${invalid.sourceDocumentNo} melebihi sisa dokumen`);

        const grouped = {};
        selected.forEach((row) => {
          const key = `${row.loadId}|${row.sourceDocumentNo}`;
          grouped[key] = grouped[key] || { loadId: row.loadId, sourceDocumentNo: row.sourceDocumentNo, items: [] };
          grouped[key].items.push({ productId: row.productId, qty: Number(row.qty) });
        });
        await settleOutboundDocuments({
          documentNo: documentModal.documentNo,
          party: String(documentModal.party || '').trim(),
          note: documentModal.note,
          sources: Object.values(grouped),
        });
      } else {
        const payload = { documentNo: documentModal.documentNo, crDocumentNo: documentModal.crDocumentNo || '', sourceDocumentNo: documentModal.sourceDocumentNo, note: documentModal.note, returnType: documentModal.mode === 'CR_FISIK' ? 'CR' : documentModal.mode, administrativeOnly: Boolean(documentModal.mode === 'CR'), physicalRealization: Boolean(documentModal.mode === 'CR_FISIK'), items: documentModal.items.map((item) => ({ productId: item.productId, goodQty: Number(item.goodQty || 0), damagedQty: Number(item.damagedQty || 0), stackCode: item.stackCode || '', placements: (item.placements || []).map((placement) => ({ goodQty: Number(placement.goodQty || 0), stackCode: placement.stackCode || '' })).filter((placement) => placement.goodQty > 0) })).filter((item) => item.placements.reduce((total, placement) => total + placement.goodQty, 0) + item.goodQty + item.damagedQty > 0) };
        if (documentModal.mode === 'SO_RETUR') await createSalesReturn(documentModal.load.id, { ...payload, sourceDocumentNo: documentModal.sourceDocumentNo });
        else await createConsignmentReturn(documentModal.load.id, payload);
      }
      toast.success(documentModal.mode === 'CR_FISIK' ? 'Realisasi fisik CR berhasil dicatat' : `Dokumen ${documentModal.mode === 'SO_RETUR' ? 'Retur SO' : documentModal.mode} berhasil ditautkan`); setDocumentModal(null);
    } catch (e) { toast.error(e?.response?.data?.detail || 'Gagal menyimpan dokumen'); } finally { setBusyId(''); }
  };

  const writeBonMuat = (load, targetWindow) => {
    const w = targetWindow || window.open('', '_blank', 'width=420,height=760');
    if (!w) {
      toast.error('Popup diblokir browser. Izinkan popup untuk mencetak Bon Muat.');
      return false;
    }

    const logoUrl = `${window.location.origin}/bulog-sunter.png`;
    const itemNames = (load.items || []).map((item) => `<div class="product-name">${escapeHtml(item.name)}</div><div class="field-value">${escapeHtml(item.documentNo || load.ref || '-')} · Tumpukan: ${escapeHtml(item.stackCode || item.location || '-')}</div>`).join('');
    const colly = (load.items || []).map((item) => `${escapeHtml(formatNum(item.qty))} ${escapeHtml(item.unit || '')}`).join(' + ') || '-';

    w.document.open();
    w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>Bon Muat ${escapeHtml(load.antrian || '')}</title><style>
      @page { size: 80mm auto; margin: 2.5mm 3mm 3mm; }
      * { box-sizing: border-box; }
      html, body { margin: 0; padding: 0; }
      body { width: 74mm; margin: 0 auto; color: #000; background:#fff; font-family: Arial, Helvetica, sans-serif; font-size: 10.5px; line-height: 1.25; }
      .logo { width: 46mm; max-height: 18mm; object-fit: contain; display:block; margin:0 auto 1.5mm; }
      .center { text-align:center; }
      .title { font-size: 14px; font-weight: 900; margin: 1mm 0 3mm; }
      .label { font-size: 9px; font-weight: 700; text-transform: uppercase; }
      .bon-no { font-size: 12px; font-weight: 900; margin: .7mm 0 2.5mm; overflow-wrap:anywhere; }
      .queue { font-size: 31px; line-height: 1; font-weight: 900; letter-spacing: 1px; margin: 1mm 0 3mm; }
      .rule { border-top: 1px dashed #000; margin: 2.5mm 0; }
      .field { margin: 1.6mm 0; }
      .field-name { font-size: 9px; font-weight: 700; margin-bottom: .4mm; }
      .field-value { font-size: 10.5px; font-weight: 700; overflow-wrap:anywhere; }
      .product-name { font-size: 11px; font-weight: 900; margin: .7mm 0; }
      .grid { display:grid; grid-template-columns: 18mm 1fr; gap:1.2mm; align-items:start; margin:1mm 0; }
      .grid .k { font-size:9px; }
      .grid .v { font-size:10px; font-weight:700; overflow-wrap:anywhere; }
      .footer { text-align:center; margin-top:3mm; font-size:9.5px; }
      .footer strong { display:block; margin-bottom:1mm; }
    </style></head><body>
      <img class="logo" src="${escapeHtml(logoUrl)}" alt="BULOG" />
      <div class="center title">BON MUAT GBB SUNTER TIMUR I</div>

      <div class="center label">NOMOR BON MUAT</div>
      <div class="center bon-no">${escapeHtml(load.bon_no || '-')}</div>
      <div class="center label">NOMOR ANTRIAN</div>
      <div class="center queue">${escapeHtml(load.antrian || '-')}</div>

      <div class="rule"></div>
      <div class="field"><div class="field-name">Tanggal Cetak:</div><div class="field-value">${escapeHtml(printDateWib(Date.now()))}</div></div>
      <div class="field"><div class="field-name">Nama Barang:</div>${itemNames || '<div class="field-value">-</div>'}</div>

      <div class="grid"><div class="k">Colly:</div><div class="v">${colly}</div></div>
      <div class="grid"><div class="k">Kuantum Fisik:</div><div class="v">${escapeHtml(measureSummary(load.items || []))}</div></div>
      <div class="grid"><div class="k">Lokasi muat:</div><div class="v">${escapeHtml(load.unit_loading || '-')}</div></div>

      <div class="rule"></div>
      <div class="grid"><div class="k">Dokumen ${escapeHtml(load.document_type || 'SO')}:</div><div class="v">${escapeHtml((load.documents || [load.ref]).join(', ') || '-')}</div></div>
      <div class="field"><div class="field-name">Penerima / Tujuan:</div><div class="field-value">${Object.entries(load.document_parties || load.so_document_parties || {}).length ? Object.entries(load.document_parties || load.so_document_parties || {}).map(([doc, recipient]) => `${escapeHtml(doc)} → ${escapeHtml(recipient || '-')}`).join('<br/>') : escapeHtml(load.party || '-')}</div></div>
      <div class="grid"><div class="k">No. Plat:</div><div class="v">${escapeHtml(load.polisi || '-')}</div></div>
      <div class="grid"><div class="k">Pengambil:</div><div class="v">${escapeHtml(load.pengambil || '-')}</div></div>

      <div class="rule"></div>
      <div class="footer"><strong>Serahkan bon ini ke petugas pemuatan</strong>Terima Kasih - GBB Sunter Timur I</div>
    </body></html>`);
    w.document.close();
    w.focus();
    setTimeout(() => { try { w.print(); } catch (_) {} }, 450);
    return true;
  };

  const printSuratJalanPreview = (sj) => {
    if (!sj) {
      toast.error('Surat Jalan belum tersedia');
      return;
    }
    const rows = (sj.items || []).map((item, index) => `<tr><td>${index + 1}</td><td>${escapeHtml(item.name)}</td><td class="right">${escapeHtml(formatNum(item.qty))}</td><td>${escapeHtml(item.unit || '')}</td><td class="right">${escapeHtml(formatNum(item.berat || 0))} ${escapeHtml(item.measureUnit || 'kg')}</td></tr>`).join('');
    const w = window.open('', '_blank', 'width=1000,height=760');
    if (!w) {
      toast.error('Popup diblokir browser. Izinkan popup untuk mencetak Surat Jalan.');
      return;
    }
    const logoUrl = `${window.location.origin}/bulog-sunter.png`;
    w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${escapeHtml(sj.no)}</title><style>
      @page { size: A4; margin: 14mm; } * { box-sizing: border-box; } body { font-family: Arial, sans-serif; color:#111; margin:0; }
      .header { display:flex; justify-content:space-between; align-items:center; border-bottom:2px solid #111; padding-bottom:10px; margin-bottom:14px; }
      .brand { display:flex; align-items:center; gap:12px; } .brand img { width:115px; max-height:58px; object-fit:contain; }
      .warehouse { font-size:11px; margin-top:3px; } .title { font-size:24px; font-weight:800; }
      .meta { display:grid; grid-template-columns:1fr 1fr; gap:7px 24px; margin-bottom:16px; } .meta div { display:grid; grid-template-columns:115px 1fr; font-size:12px; } .meta span { color:#555; }
      table { width:100%; border-collapse:collapse; font-size:12px; } th,td { border:1px solid #333; padding:7px; } th { background:#f0f0f0; text-align:left; } .right{text-align:right;}
      .signatures { display:grid; grid-template-columns:1fr 1fr; gap:80px; margin-top:36px; text-align:center; font-size:12px; } .space { height:70px; }
    </style></head><body>
      <div class="header"><div class="brand"><img src="${escapeHtml(logoUrl)}" alt="BULOG"/><div><b>PERUM BULOG</b><div class="warehouse">Gudang Sunter Timur I & II</div></div></div><div class="title">SURAT JALAN</div></div>
      <div class="meta"><div><span>No. Surat Jalan</span><b>${escapeHtml(sj.no)}</b></div><div><span>Antrian</span><b>${escapeHtml(sj.antrian || '-')}</b></div><div><span>Waktu Terbit</span><b>${escapeHtml(formatDate(sj.time))}</b></div><div><span>Penerima</span><b>${escapeHtml(sj.penerima || '-')}</b></div><div><span>No. Polisi</span><b>${escapeHtml(sj.polisi || '-')}</b></div><div><span>Pengambil</span><b>${escapeHtml(sj.pengambil || '-')}</b></div><div><span>Referensi</span><b>${escapeHtml(sj.ref || '-')}</b></div><div><span>Bon Muat</span><b>${escapeHtml(sj.bon_no || '-')}</b></div></div>
      <table><thead><tr><th>No</th><th>Nama Barang</th><th>Jumlah</th><th>Satuan</th><th>Kuantum Fisik</th></tr></thead><tbody>${rows}</tbody><tfoot><tr><td colspan="2"><b>Total</b></td><td class="right"><b>${escapeHtml(formatNum(sj.unit || 0))}</b></td><td></td><td class="right"><b>${escapeHtml(measureSummary(sj.items || []))}</b></td></tr></tfoot></table>
      <div class="signatures"><div><p>Petugas Gudang</p><div class="space"></div><b>${escapeHtml(sj.operator || '')}</b></div><div><p>Penerima</p><div class="space"></div><b>${escapeHtml(sj.penerima || '')}</b></div></div>
    </body></html>`);
    w.document.close();
    w.focus();
    setTimeout(() => w.print(), 450);
  };

  const saveLoadingPayment = async () => {
    if (!paymentModal) return;
    const amount = Number(paymentModal.amount || 0);
    if (amount <= 0) return toast.error('Nominal pembayaran harus diisi');
    setCostBusy(true);
    try {
      await recordLoadingFeePayment(paymentModal.load.id, {
        amount,
        method: paymentModal.method,
        payer: paymentModal.payer,
        note: paymentModal.note,
      });
      toast.success('Pembayaran biaya muat dicatat');
      setPaymentModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setCostBusy(false);
    }
  };

  const openEdit = (load) => setEditModal({
    load,
    documents: [...(load.documents || [load.ref])],
    polisi: load.polisi || '',
    pengambil: load.pengambil || '',
    items: (load.items || []).map((item) => ({ productId: item.productId, name: item.name, unit: item.unit, qty: item.qty, documentNo: item.documentNo || load.ref || '', documentQty: item.documentQty || 0, stackCode: item.stackCode || '', channel: item.channel || '' })),
  });
  const updateEditItem = (index, patch) => setEditModal((prev) => ({ ...prev, items: prev.items.map((item, i) => i === index ? { ...item, ...patch } : item) }));
  const saveEdit = async () => {
    if (!editModal) return;
    const documents = editModal.documents.map((doc) => doc.trim()).filter(Boolean);
    if (!documents.length || documents.length !== editModal.documents.length) return toast.error('Lengkapi nomor dokumen');
    if (new Set(documents).size !== documents.length) return toast.error('Nomor dokumen tidak boleh sama');
    if (documents.length > 1 && editModal.items.some((item) => !item.documentNo || !documents.includes(item.documentNo))) return toast.error('Pilih dokumen sumber pada semua komoditas');
    if (documents.some((doc) => !editModal.items.some((item) => (item.documentNo || documents[0]) === doc))) return toast.error('Setiap dokumen wajib memiliki komoditas');
    if (editModal.items.some((item) => Number(item.qty) <= 0)) return toast.error('Kuantum harus lebih dari 0');
    setBusyId(editModal.load.id);
    try {
      await editOutboundLoad(editModal.load.id, { documents, polisi: editModal.polisi, pengambil: editModal.pengambil, items: editModal.items.map((item) => ({ productId: item.productId, qty: Number(item.qty), documentNo: item.documentNo || documents[0], documentQty: Number(item.documentQty || 0), stackCode: item.stackCode || '', channel: item.channel || '' })) });
      toast.success('Pengeluaran berhasil dikoreksi');
      setEditModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const openVehiclePlateCorrection = (load) => setVehiclePlateModal({
    load,
    oldPlate: load.polisi || '',
    newPlate: load.polisi || '',
    reason: '',
  });

  const saveVehiclePlateCorrection = async () => {
    if (!vehiclePlateModal || busyId) return;
    const newPlate = String(vehiclePlateModal.newPlate || '').trim().toUpperCase().replace(/\s+/g, ' ');
    const oldPlate = String(vehiclePlateModal.oldPlate || '').trim().toUpperCase().replace(/\s+/g, ' ');
    const reason = String(vehiclePlateModal.reason || '').trim();
    if (!newPlate) return toast.error('Isi plat nomor baru');
    if (newPlate === oldPlate) return toast.error('Plat nomor baru masih sama');
    if (reason.length < 3) return toast.error('Isi alasan pergantian plat minimal 3 karakter');

    setBusyId(vehiclePlateModal.load.id);
    try {
      await changeOutboundVehiclePlate(vehiclePlateModal.load.id, { polisi: newPlate, reason });
      toast.success(`Plat nomor berhasil diganti: ${oldPlate || '—'} → ${newPlate}`);
      setVehiclePlateModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const saveCancellation = async () => {
    if (!cancelModal?.reason?.trim() || cancelModal.reason.trim().length < 3) return toast.error('Isi alasan pembatalan minimal 3 karakter');
    setBusyId(cancelModal.load.id);
    try {
      await cancelOutboundLoad(cancelModal.load.id, { documentNo: cancelModal.documentNo || '', reason: cancelModal.reason.trim() });
      toast.success(cancelModal.documentNo ? `Dokumen ${cancelModal.documentNo} dibatalkan` : 'Antrian pemuatan dibatalkan');
      setCancelModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const openDocumentNumberCorrection = (load) => {
    const docs = [...new Set([...(load.documents || []), ...(load.items || []).map((item) => item.documentNo), load.ref].filter(Boolean))];
    if (!docs.length) {
      toast.error('Nomor dokumen tidak ditemukan pada antrean ini');
      return;
    }
    setDocumentNumberCorrectionModal({
      load,
      oldDocumentNo: docs[0],
      newDocumentNo: docs[0],
      reason: '',
    });
  };

  const saveDocumentNumberCorrection = async () => {
    if (!documentNumberCorrectionModal || busyId) return;
    const oldNo = String(documentNumberCorrectionModal.oldDocumentNo || '').trim().toUpperCase();
    const newNo = String(documentNumberCorrectionModal.newDocumentNo || '').trim().toUpperCase();
    const reason = String(documentNumberCorrectionModal.reason || '').trim();
    if (!oldNo) return toast.error('Pilih nomor dokumen yang salah');
    if (!newNo) return toast.error('Isi nomor dokumen yang benar');
    if (oldNo === newNo) return toast.error('Nomor dokumen baru masih sama dengan nomor lama');
    if (reason.length < 3) return toast.error('Isi alasan koreksi minimal 3 karakter');
    if (!window.confirm(`Ganti ${oldNo} menjadi ${newNo} pada seluruh antrean aktif yang memakai nomor ini? Kuantum, tumpukan, reservasi, dan penerima tidak berubah.`)) return;

    setBusyId(documentNumberCorrectionModal.load.id);
    try {
      const result = await correctOutboundDocumentNumber(documentNumberCorrectionModal.load.id, {
        oldDocumentNo: oldNo,
        newDocumentNo: newNo,
        reason,
      });
      toast.success(`Nomor dokumen dikoreksi pada ${result?.affectedLoads || 0} antrean: ${oldNo} → ${newNo}`);
      setDocumentNumberCorrectionModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const openStackCorrection = (load) => {
    const firstIndex = (load.items || []).findIndex((item) => item.stackCode && Number(item.qty || 0) > 0);
    if (firstIndex < 0) {
      toast.error('Tidak ada tumpukan pengambilan yang dapat dikoreksi');
      return;
    }
    setStackCorrectionModal({ load, itemIndex: firstIndex, stackCode: '', reason: '' });
  };

  const stackCorrectionOptions = (modal) => {
    if (!modal) return [];
    const item = (modal.load.items || [])[Number(modal.itemIndex)];
    if (!item) return [];
    return (stackAllocations || [])
      .filter((row) => row.productId === item.productId
        && String(row.stackCode || '').toUpperCase() !== String(item.stackCode || '').toUpperCase()
        && Number(row.primaryQty || 0) + 1e-9 >= Number(item.qty || 0))
      .sort((a, b) => String(a.stackCode || '').localeCompare(String(b.stackCode || ''), undefined, { numeric: true }));
  };

  const saveStackCorrection = async () => {
    if (!stackCorrectionModal || busyId) return;
    const item = (stackCorrectionModal.load.items || [])[Number(stackCorrectionModal.itemIndex)];
    if (!item) return toast.error('Pilih komoditas yang akan dikoreksi');
    if (!stackCorrectionModal.stackCode) return toast.error('Pilih tumpukan pengambilan yang benar');
    if (!stackCorrectionModal.reason.trim() || stackCorrectionModal.reason.trim().length < 3) return toast.error('Isi alasan koreksi minimal 3 karakter');
    const message = `Ubah sumber pengambilan ${formatNum(item.qty)} ${item.unit || ''} dari ${item.stackCode} menjadi ${stackCorrectionModal.stackCode}? Total stok produk dan kuantum dokumen tidak berubah.`;
    if (!window.confirm(message)) return;
    setBusyId(stackCorrectionModal.load.id);
    try {
      await correctOutboundStack(stackCorrectionModal.load.id, {
        itemIndex: Number(stackCorrectionModal.itemIndex),
        stackCode: stackCorrectionModal.stackCode,
        reason: stackCorrectionModal.reason.trim(),
      });
      toast.success(`Tumpukan pengambilan dikoreksi: ${item.stackCode} → ${stackCorrectionModal.stackCode}`);
      setStackCorrectionModal(null);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setBusyId('');
    }
  };

  const startAndPrint = async (load) => {
    if (busyId) return;
    setBusyId(load.id);
    try {
      const updated = await startOutboundLoad(load.id);
      await printApiFile(`/export/bon-muat-v2/${updated.id}.pdf`);
      toast.success(`Pemuatan ${updated.antrian} dimulai · dialog cetak Bon Pemuatan dibuka`);
    } catch (e) {
      toast.error(apiError(e) || 'Gagal memulai pemuatan');
    } finally {
      setBusyId('');
    }
  };

  const finalizeLoading = async (load, payload = {}) => {
    if (busyId) return;
    setBusyId(load.id);
    try {
      await completeThenPrint({
        commit: () => completeOutboundLoad(load.id, payload, { deferRefresh: true }),
        onSaved: (result) => {
          setLoadingCompletionModal(null);
          if (Array.isArray(result?.postCommitWarnings)) result.postCommitWarnings.forEach((warning) => toast.warning(warning));
          if (result?.suratJalan?.id) {
            toast.success(`Pemuatan selesai · Surat Jalan ${result.suratJalan.no || ''} diterbitkan`);
          } else {
            toast.warning('Penyelesaian diterima server, tetapi Surat Jalan belum tersedia pada respons. Periksa status pemuatan.');
          }
        },
        print: (sj) => printApiFile(`/export/surat-jalan/${sj.id}.pdf`),
        onPrintError: () => toast.warning('Pemuatan sudah tersimpan. Gagal mengambil PDF Surat Jalan; gunakan tombol Cetak Surat Jalan.'),
        refresh: refreshOutboundAfterCompletion,
        onRefreshError: () => toast.warning('Pemuatan sudah tersimpan. Sinkronisasi data belum berhasil; muat ulang sebelum menggunakan saldo atau riwayat.'),
      });
    } catch (e) {
      const detail = e?.response?.data?.detail || 'Status penyelesaian belum dapat dipastikan. Periksa status pemuatan dan Surat Jalan sebelum mencoba lagi.';
      toast.error(detail);
      if (String(detail).includes('pukul 16.00') && !loadingCompletionModal) {
        setLoadingCompletionModal({
          load,
          items: (load.items || []).map((item, index) => ({
            index,
            name: item.name,
            unit: item.unit,
            qty: Number(item.qty || 0),
            normalQtyBefore1600: '',
          })),
        });
      }
    } finally {
      setBusyId('');
    }
  };

  const finishLoading = async (load) => {
    if (busyId) return;
    const cutoffStatus = loadingCutoffStatus(load.started_at);
    if (cutoffStatus === 'LEMBUR_PARSIAL') {
      setLoadingCompletionModal({
        load,
        items: (load.items || []).map((item, index) => ({
          index,
          name: item.name,
          unit: item.unit,
          qty: Number(item.qty || 0),
          normalQtyBefore1600: '',
        })),
      });
      return;
    }
    const label = cutoffStatus === 'LEMBUR_PENUH'
      ? 'Pemuatan dimulai setelah 16.00 sehingga seluruh kuantitas dihitung lembur. Lanjutkan?'
      : `Selesaikan pemuatan ${load.antrian}? Setelah ini stok akan dikurangi dan Surat Jalan diterbitkan.`;
    if (!window.confirm(label)) return;
    await finalizeLoading(load);
  };

  const saveLoadingCompletion = async () => {
    if (!loadingCompletionModal || busyId) return;
    const invalid = loadingCompletionModal.items.some((item) => (
      item.normalQtyBefore1600 === ''
      || Number(item.normalQtyBefore1600) < 0
      || Number(item.normalQtyBefore1600) > Number(item.qty)
    ));
    if (invalid) {
      toast.error('Isi kuantitas selesai sampai 16.00 untuk setiap komoditas, antara 0 dan total pemuatan.');
      return;
    }
    await finalizeLoading(loadingCompletionModal.load, {
      items: loadingCompletionModal.items.map((item) => ({
        index: item.index,
        normalQtyBefore1600: Number(item.normalQtyBefore1600),
      })),
    });
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="label-mono mb-2">Pengiriman Barang</div>
          <h1 className="font-display text-4xl font-bold">Proses Pengeluaran</h1>
        </div>
        <button onClick={() => navigate('/antrian')} className="inline-flex items-center gap-2 text-sm font-medium px-4 py-2.5 rounded-lg border border-[#242f3d] hover:bg-[#141a24]"><MonitorSmartphone size={15} /> Layar Antrian</button>
      </div>

      {<details onToggle={(event) => setSummaryOpen(event.currentTarget.open)} className="card-surface border border-[#1f3657] group">
        <summary className="cursor-pointer list-none p-4 sm:p-5 flex items-center justify-between gap-3 select-none">
          <div>
            <div className="label-mono text-[10px] text-[#93c5fd]">Persediaan di luar stok gudang utama</div>
            <div className="font-display text-base sm:text-lg font-bold mt-1">Stok Konsinyasi Unit 18</div>
          </div>
          <div className="flex items-center gap-2 text-xs text-[#93c5fd]">
            <span>{summaryState.status === 'ready' ? `${consignmentSummary.length} saldo` : 'Buka untuk memuat'}</span>
            <span className="text-lg transition-transform group-open:rotate-180">⌄</span>
          </div>
        </summary>
        <div className="border-t border-[#1f3657] p-4 sm:p-5 pt-3">
          {summaryState.status !== 'ready' ? <div role="status" className="text-xs">{summaryState.status === 'error' ? 'Gagal memuat. Tutup dan buka kembali.' : 'Memuat saldo konsinyasi…'}</div> : <div className="overflow-x-auto"><table className="w-full text-xs tbl"><thead><tr className="text-left border-b border-[#1a222e]"><th className="py-2 pr-4">Tujuan</th><th className="py-2 pr-4">Zona</th><th className="py-2 pr-4">Komoditas</th><th className="py-2 text-right">Sisa Konsinyasi</th></tr></thead><tbody>{consignmentSummary.map((item) => <tr key={`${item.destination}-${item.zone}-${item.name}`} className="border-b border-[#131a24]"><td className="py-2.5 pr-4">{item.destination}</td><td className="py-2.5 pr-4 font-mono text-[#93c5fd]">{item.zone}</td><td className="py-2.5 pr-4">{item.name}</td><td className="py-2.5 text-right font-mono font-semibold">{formatNum(item.qty)} {item.unit}</td></tr>)}</tbody></table></div>}
        </div>
      </details>}

      <div className="card-surface p-6">
        <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
          <div className="relative min-w-[280px] flex-1"><Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7688]" /><input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Cari SO / CT / TM / Memo / produk..." className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg pl-9 pr-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" /></div>
          <select value={filter} onChange={(e) => setFilter(e.target.value)} className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none"><option>Aktif</option><option>Semua Status</option><option>Menunggu</option><option>Sedang Dimuat</option><option>Selesai</option><option>Dibatalkan</option></select>
          
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-sm tbl">
            <thead><tr className="text-left border-b border-[#1a222e]">{['Antrian', 'Bon Muat', 'Waktu', 'Tujuan', 'Pengambil', 'No. Polisi', 'Barang', 'Pemuatan', 'Status', 'Dokumen & Rangkaian', 'Aksi'].map((h) => <th key={h} className="py-2.5 pr-4 font-semibold whitespace-nowrap">{h}</th>)}</tr></thead>
            <tbody>
              {result.status !== 'ready' ? <tr><td colSpan={11} className="py-8 text-center">{result.status === 'error' ? <button className="underline" onClick={result.reload}>Gagal memuat kendaraan. Coba lagi.</button> : 'Memuat kendaraan…'}</td></tr> : paginatedList.length === 0 ? <tr><td colSpan={11} className="py-8 text-center text-[#6b7688]">Tidak ada kendaraan sesuai filter. Pilih Semua Status untuk riwayat.</td></tr> : paginatedList.map((load) => {
                const sj = findFinalSJ(load);
                const st = STATUS[load.status] || STATUS.Menunggu;
                return (
                  <tr key={load.id} className="tbl-row border-b border-[#131a24] align-top">
                    <td className="py-3 pr-4 font-display text-xl font-bold text-[#60a5fa] whitespace-nowrap">{load.antrian}</td>
                    <td className="py-3 pr-4 font-mono text-xs whitespace-nowrap">{load.bon_no || '—'}</td>
                    <td className="py-3 pr-4 whitespace-nowrap text-[#8b93a1]">{formatDate(load.started_at || load.created_at)}</td>
                    <td className="py-3 pr-4 text-[#c7d0dc] min-w-[180px]"><div>{load.party}</div>{load.gst_package && <div className="text-xs text-[#60a5fa]">GST I · {load.gst_package.count} paket · {load.gst_package.name}</div>}{load.consignment_destination && <div className="text-[10px] text-[#93c5fd] mt-1">{load.consignment_destination} · {load.consignment_zone || 'Unit 18'}</div>}</td>
                    <td className="py-3 pr-4 whitespace-nowrap">{load.pengambil || '—'}</td>
                    <td className="py-3 pr-4 font-mono text-xs whitespace-nowrap">{load.polisi || '—'}</td>
                    <td className="py-3 pr-4 text-xs min-w-[250px]">{(load.items || []).map((item, i) => <div key={i} className="text-[#aab4c4]">{item.name} · {formatNum(item.qty)} {item.unit} <span className="text-[#6b7688]">({formatNum(item.berat || 0)} {item.measureUnit || 'kg'})</span></div>)}</td>
                    <td className="py-3 pr-4 whitespace-nowrap">{load.unit_loading || '—'}</td>
                    <td className="py-3 pr-4"><span className="text-xs px-2.5 py-1 rounded-full font-medium whitespace-nowrap" style={{ background: st.bg, color: st.c }}>{load.status}</span></td>
                    <td className="py-3 pr-4 text-xs min-w-[260px]">
                      <div className="font-mono font-semibold text-[#93c5fd]">{load.document_type || 'SO'} · {load.ref || '—'}</div>
                      {Object.entries(load.document_parties || load.so_document_parties || {}).map(([doc, recipient]) => <div key={doc} className="font-mono mt-1 text-[#c7d2fe]">↳ {doc} → {recipient || '—'}</div>)}
                      {(load.documents || [load.ref]).filter(Boolean).map((doc) => <DocumentBalance key={doc} documentNo={doc} />)}
                      {load.request_document && <div className="font-mono mt-1 text-[#fbbf24]">↳ Dasar: {load.request_document}</div>}
                      {(load.document_links || []).map((link) => <div key={link.id} className="font-mono mt-1 text-[#4ade80]">↳ {link.type === 'CR_FISIK' ? 'CR · Realisasi Fisik' : link.type} · {link.no}{link.administrativeOnly ? ' · Dokumen Payung' : ''}{(link.crDocumentNo || (link.crDocumentNos || [])[0]) ? ` · via ${link.crDocumentNo || (link.crDocumentNos || [])[0]}` : ''}{link.party ? ` · ${link.party}` : ''}</div>)}
                      {['CT', 'MEMO', 'ND'].includes(load.document_type) && <details className="mt-2 rounded-lg border border-[#263244] bg-[#0b0f17]">
                        <summary className="cursor-pointer select-none px-3 py-2 text-[11px] font-semibold text-[#93c5fd]">History Dokumen · {(load.document_links || []).length} rangkaian</summary>
                        <div className="border-t border-[#263244] px-3 py-2 space-y-3">
                          {(load.documents || [load.ref]).map((sourceDocumentNo) => {
                            const sourceItems = sourceItemsFor(load, sourceDocumentNo);
                            const historyLinks = historyLinksForSource(load, sourceDocumentNo);
                            return <div key={sourceDocumentNo} className="rounded-md border border-[#1d2735] p-2">
                              <div className="font-mono font-semibold text-[#c7d2fe]">{sourceDocumentNo}</div>
                              <div className="mt-1 space-y-1">{sourceItems.map((item) => <div key={item.productId} className="text-[10px] text-[#9aa6b7]">
                                {item.name}: Awal <b>{formatNum(item.qty)} {item.unit}</b> · {administrativeCrFor(load, sourceDocumentNo) ? 'Sisa CR' : 'Sisa'} <b className="text-[#fbbf24]">{formatNum(remainingQty(load, item, sourceDocumentNo))} {item.unit}</b>
                              </div>)}</div>
                              {historyLinks.length > 0 ? <div className="mt-2 space-y-1 border-t border-[#1d2735] pt-2">{historyLinks.map((link, linkIndex) => <div key={`${link.id || link.no}-${linkIndex}`} className="text-[10px]">
                                <div className="font-mono text-[#4ade80]">{link.type === 'CR_FISIK' ? 'CR · Realisasi Fisik' : link.type} · {link.no}{link.administrativeOnly ? ' · Dokumen Payung' : ''}{link.historyCrDocumentNo ? ` · via ${link.historyCrDocumentNo}` : ''}{link.party ? ` → ${link.party}` : ''}</div>
                                {link.administrativeOnly
                                  ? (link.historyItems || []).map((item, itemIndex) => <div key={`${item.productId || item.name}-${itemIndex}`} className="pl-2 text-[#8b93a1]">↳ {item.name || sourceItems.find((row) => row.productId === item.productId)?.name || 'Komoditi'} · CR {formatNum(item.administrativeQty ?? item.qty ?? sourceItems.find((row) => row.productId === item.productId)?.qty ?? 0)} {item.unit || sourceItems.find((row) => row.productId === item.productId)?.unit || ''} · belum menambah stok</div>)
                                  : (link.historyItems || []).map((item, itemIndex) => <div key={`${item.productId || item.name}-${itemIndex}`} className="pl-2 text-[#8b93a1]">↳ {item.name || sourceItems.find((row) => row.productId === item.productId)?.name || 'Komoditi'} · {formatNum(historyQty(link, item))} {item.unit || sourceItems.find((row) => row.productId === item.productId)?.unit || ''}</div>)}
                              </div>)}</div> : <div className="mt-2 text-[10px] text-[#6b7688]">Belum ada SO/CR/Retur yang ditautkan.</div>}
                            </div>;
                          })}
                        </div>
                      </details>}
                      <div className="mt-1 text-[#6b7688]">{load.document_status || (load.status === 'Selesai' ? 'Selesai' : 'Menunggu pemuatan')} · SJ {load.surat_jalan_no || 'belum terbit'}</div>
                      {Number(load.loading_cost?.chargeable || 0) > 0 && <div className={`mt-2 font-semibold ${load.loading_fee_payment_status === 'LUNAS' ? 'text-[#4ade80]' : load.loading_fee_payment_status === 'SEBAGIAN' ? 'text-[#fbbf24]' : 'text-[#ef4444]'}`}>Biaya muat {load.loading_fee_payment_status === 'LUNAS' ? 'sudah dibayar' : load.loading_fee_payment_status === 'SEBAGIAN' ? 'dibayar sebagian' : 'belum dibayar'} · Rp {formatNum(Math.max(Number(load.loading_cost?.chargeable || 0) - Number(load.loading_fee_payment_total || 0), 0))}</div>}
                      {load.items?.some((item) => item.loadingFee?.mode === 'TERMASUK') ? <div className="mt-2 text-[#8b93a1]">Biaya muat sudah dibayar langsung / termasuk SO · tidak masuk rekap pembayaran Buruh/UH</div> : load.loading_cost?.total > 0 && load.loading_cost?.chargeable <= 0 ? <div className="mt-2 text-[#8b93a1]">Biaya muat tidak ditagihkan</div> : null}
                    </td>
                    <td className="py-3 pr-4"><div className="flex flex-wrap gap-2 min-w-[270px]">
                      {load.status === 'Menunggu' && canOperateOutbound && <>{isSuperadmin && <><button title={load.gst_package ? "Batalkan antrean dan buat ulang untuk mengubah komposisi paket" : undefined} disabled={busyId === load.id || Boolean(load.gst_package)} onClick={() => openEdit(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#f59e0b] text-[#fbbf24] hover:bg-[#f59e0b]/10 disabled:opacity-50">Edit</button><button disabled={busyId === load.id} onClick={() => openDocumentNumberCorrection(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#a855f7] text-[#c084fc] hover:bg-[#a855f7]/10 disabled:opacity-50">Koreksi Nomor</button></>}<button disabled={busyId === load.id} onClick={() => startAndPrint(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#2563eb] text-[#60a5fa] hover:bg-[#2563eb]/10 disabled:opacity-50"><Play size={13} /> Mulai Muat & Cetak Bon</button>{load.weighing_form && <button onClick={() => printWeighingForm(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#294263] text-[#93c5fd]"><Printer size={13} /> Cetak Timbangan</button>}<button disabled={busyId === load.id} onClick={() => setCancelModal({ load, documentNo: '', reason: '' })} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#ef4444] text-[#f87171] hover:bg-[#ef4444]/10 disabled:opacity-50">Batalkan</button></>}
                      {load.status === 'Sedang Dimuat' && <>{isSuperadmin && <button disabled={busyId === load.id} onClick={() => openDocumentNumberCorrection(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#a855f7] text-[#c084fc] hover:bg-[#a855f7]/10 disabled:opacity-50">Koreksi Nomor</button>}{canOperateOutbound && <button disabled={busyId === load.id} onClick={() => openVehiclePlateCorrection(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#0ea5e9] text-[#7dd3fc] hover:bg-[#0ea5e9]/10 disabled:opacity-50">Ganti Plat</button>}<button onClick={() => printBon(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#242f3d] hover:bg-[#141a24]"><Printer size={13} /> Cetak Bon</button>{load.weighing_form && <button onClick={() => printWeighingForm(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#294263] text-[#93c5fd]"><Printer size={13} /> Cetak Ulang Timbangan</button>}{canOperateOutbound && <><button disabled={busyId === load.id} onClick={() => finishLoading(load)} className="btn-primary inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg disabled:opacity-50"><CheckCircle2 size={13} /> Selesai Muat</button><button disabled={busyId === load.id} onClick={() => setCancelModal({ load, documentNo: '', reason: '' })} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#ef4444] text-[#f87171] hover:bg-[#ef4444]/10 disabled:opacity-50">Batalkan</button></>}</>}
                      {load.status === 'Selesai' && <>{isSuperadmin && <button disabled={busyId === load.id} onClick={() => openDocumentNumberCorrection(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#a855f7] text-[#c084fc] hover:bg-[#a855f7]/10 disabled:opacity-50">Koreksi Nomor</button>}{canOperateOutbound && <>{Number(load.loading_cost?.chargeable || 0) > Number(load.loading_fee_payment_total || 0) && <button onClick={() => setPaymentModal({ load, amount: Math.max(Number(load.loading_cost?.chargeable || 0) - Number(load.loading_fee_payment_total || 0), 0), method: 'TUNAI', payer: load.pengambil || load.party || '', note: '' })} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#f59e0b] text-[#fbbf24]"><CheckCircle2 size={13} /> Catat Bayar Muat</button>}{load.document_type === 'SO' && <button onClick={() => openLinkedDocument(load, 'SO_RETUR')} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#f59e0b] text-[#fbbf24]"><RotateCcw size={13} /> Catat Retur SO</button>}{load.document_type === 'CT' && (load.documents || [load.ref]).some((doc) => !administrativeCrFor(load, doc)) && <button onClick={() => openLinkedDocument(load, 'CR')} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#f59e0b] text-[#fbbf24]"><RotateCcw size={13} /> Catat CR</button>}{load.document_type === 'CT' && (load.documents || [load.ref]).some((doc) => administrativeCrFor(load, doc) && sourceHasRemaining(load, doc)) && <button onClick={() => openLinkedDocument(load, 'CR_FISIK')} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#16a34a] text-[#86efac] hover:bg-[#16a34a]/10"><RotateCcw size={13} /> Realisasi Fisik CR</button>}{['MEMO', 'ND'].includes(load.document_type) && <button onClick={() => openLinkedDocument(load, 'RETUR')} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#f59e0b] text-[#fbbf24]"><RotateCcw size={13} /> Catat Retur</button>}{['CT', 'MEMO', 'ND'].includes(load.document_type) && (load.documents || [load.ref]).some((doc) => sourceHasRemaining(load, doc)) && <button onClick={() => openLinkedDocument(load, 'SO')} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#2563eb] text-[#60a5fa]"><Link2 size={13} /> Tautkan SO</button>}{isSuperadmin && ['CT', 'MEMO', 'ND'].includes(load.document_type) && (load.document_links || []).some((link) => link.type === 'SO' && link.settlementBatchId) && <button onClick={() => openSettlementCorrection(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#a855f7] text-[#d8b4fe] hover:bg-[#a855f7]/10">Koreksi SO</button>}</>}{isSuperadmin && String(load.kondisi || 'BAIK').toUpperCase() === 'BAIK' && (load.items || []).some((item) => item.stackCode) && <button disabled={busyId === load.id} onClick={() => openStackCorrection(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#a855f7] text-[#c084fc] hover:bg-[#a855f7]/10 disabled:opacity-50">Koreksi Tumpukan</button>}<button onClick={() => printBon(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#242f3d] hover:bg-[#141a24]"><Printer size={13} /> Cetak Bon</button><button onClick={() => printSuratJalan(sj)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#22c55e] text-[#4ade80] hover:bg-[#22c55e]/10"><Printer size={13} /> Cetak Surat Jalan</button>{load.weighing_form && <button onClick={() => printWeighingForm(load)} className="inline-flex items-center gap-1.5 text-xs font-semibold px-3 py-2 rounded-lg border border-[#294263] text-[#93c5fd]"><Printer size={13} /> Cetak Ulang Timbangan</button>}</>}
                    </div></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <PaginationControls page={page} totalItems={result.total} pageSize={pageSize} onChange={setPage} label="pengeluaran" />
      </div>
      <Dialog open={Boolean(loadingCompletionModal)} onOpenChange={(open) => { if (!open && !busyId) setLoadingCompletionModal(null); }}>
        <DialogContent className="max-w-xl border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]">
          <DialogHeader>
            <DialogTitle>Selesaikan Pemuatan · Lembur Parsial</DialogTitle>
            <DialogDescription className="text-[#8b93a1]">
              Mulai {printDateWib(loadingCompletionModal?.load?.started_at)} · batas lembur 16.00 WIB. Isi jumlah yang sudah selesai dimuat sampai pukul 16.00; sisanya otomatis menjadi kuantitas lembur.
            </DialogDescription>
          </DialogHeader>
          {loadingCompletionModal && <div className="space-y-3">
            {loadingCompletionModal.items.map((item, index) => {
              const normal = Number(item.normalQtyBefore1600 || 0);
              const overtime = item.normalQtyBefore1600 === '' ? null : Math.max(Number(item.qty || 0) - normal, 0);
              return <div key={item.index} className="rounded-lg border border-[#263244] bg-[#0b0f17] p-3">
                <div className="flex justify-between gap-3"><div><div className="font-semibold text-sm">{item.name}</div><div className="text-xs text-[#8b93a1]">Total {formatNum(item.qty)} {item.unit}</div></div>{overtime !== null && <div className="text-right text-xs"><div className="text-[#8b93a1]">Lembur</div><div className="font-mono font-bold text-[#fbbf24]">{formatNum(overtime)} {item.unit}</div></div>}</div>
                <label className="text-xs text-[#93c5fd] block mt-3 mb-1">Sudah selesai sampai 16.00</label>
                <input type="number" min="0" max={item.qty} step="any" value={item.normalQtyBefore1600} onChange={(e) => setLoadingCompletionModal((prev) => ({ ...prev, items: prev.items.map((row, rowIndex) => rowIndex === index ? { ...row, normalQtyBefore1600: e.target.value } : row) }))} className="w-full bg-[#0d121b] border border-[#294263] rounded-lg px-3 py-2.5 font-mono" placeholder={`0 – ${item.qty}`} />
              </div>;
            })}
            <div className="rounded-lg border border-[#78350f] bg-[#1c1408] p-3 text-xs text-[#fcd34d]">Biaya dasar tetap dihitung untuk seluruh kuantitas. Tambahan lembur hanya dikenakan pada sisa setelah kuantitas di atas.</div>
          </div>}
          <DialogFooter><button disabled={Boolean(busyId)} onClick={() => setLoadingCompletionModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button><button disabled={Boolean(busyId)} onClick={saveLoadingCompletion} className="btn-primary px-4 py-2 rounded-lg disabled:opacity-50">{busyId ? 'Menyimpan...' : 'Simpan & Selesaikan Muat'}</button></DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog open={Boolean(vehiclePlateModal)} onOpenChange={(open) => { if (!open && !busyId) setVehiclePlateModal(null); }}>
        <DialogContent className="max-w-md border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]">
          <DialogHeader>
            <DialogTitle>Ganti Plat Nomor Kendaraan</DialogTitle>
            <DialogDescription className="text-[#8b93a1]">
              Hanya tersedia saat status Sedang Dimuat. Perubahan tidak mengubah stok, kuantum, tumpukan, biaya, atau nomor dokumen. Surat Jalan yang terbit setelah pemuatan selesai akan memakai plat terbaru.
            </DialogDescription>
          </DialogHeader>
          {vehiclePlateModal && <div className="space-y-4">
            <div className="rounded-lg border border-[#263244] bg-[#0b0f17] p-3 text-xs">
              <div><b>{vehiclePlateModal.load.bon_no || 'Bon Muat'}</b> · {vehiclePlateModal.load.antrian || '—'} · {vehiclePlateModal.load.ref || '—'}</div>
              <div className="mt-1 text-[#8b93a1]">Plat saat ini: <span className="font-mono text-[#e7ebf2]">{vehiclePlateModal.oldPlate || '—'}</span></div>
            </div>
            <div>
              <label className="text-sm block mb-1">Plat nomor baru</label>
              <input autoFocus value={vehiclePlateModal.newPlate} onChange={(e) => setVehiclePlateModal({ ...vehiclePlateModal, newPlate: e.target.value.toUpperCase() })} className="w-full bg-[#0b0f17] border border-[#0ea5e9] rounded-lg px-3 py-2.5 font-mono text-lg tracking-wide" placeholder="Contoh: B 9123 XYZ" />
            </div>
            <div>
              <label className="text-sm block mb-1">Alasan pergantian</label>
              <textarea rows="3" value={vehiclePlateModal.reason} onChange={(e) => setVehiclePlateModal({ ...vehiclePlateModal, reason: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm" placeholder="Contoh: kendaraan diganti saat proses pemuatan" />
            </div>
            {String(vehiclePlateModal.newPlate || '').trim() && String(vehiclePlateModal.newPlate || '').trim().toUpperCase() !== String(vehiclePlateModal.oldPlate || '').trim().toUpperCase() && <div className="rounded-lg border border-[#075985] bg-[#07151d] p-3 text-xs text-[#bae6fd]">
              {String(vehiclePlateModal.oldPlate || '—').toUpperCase()} → {String(vehiclePlateModal.newPlate || '').trim().toUpperCase()}
            </div>}
          </div>}
          <DialogFooter>
            <button disabled={Boolean(busyId)} onClick={() => setVehiclePlateModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button>
            <button disabled={Boolean(busyId)} onClick={saveVehiclePlateCorrection} className="px-4 py-2 rounded-lg bg-[#0284c7] text-white disabled:opacity-50">{busyId ? 'Menyimpan...' : 'Simpan Plat Baru'}</button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog open={Boolean(documentNumberCorrectionModal)} onOpenChange={(open) => { if (!open && !busyId) setDocumentNumberCorrectionModal(null); }}>
        <DialogContent className="max-w-lg border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]">
          <DialogHeader>
            <DialogTitle>Koreksi Nomor Dokumen</DialogTitle>
            <DialogDescription className="text-[#8b93a1]">
              Tersedia untuk Menunggu, Sedang Dimuat, atau Selesai khusus Superadmin. Koreksi hanya mengganti referensi nomor dokumen dan audit trail; kuantum, stok, tumpukan, biaya, Bon Muat, dan nomor Surat Jalan tidak berubah.
            </DialogDescription>
          </DialogHeader>
          {documentNumberCorrectionModal && <div className="space-y-4">
            <div className="rounded-lg border border-[#263244] bg-[#0b0f17] p-3 text-xs">
              <div><b>{documentNumberCorrectionModal.load.bon_no}</b> · {documentNumberCorrectionModal.load.antrian} · {documentNumberCorrectionModal.load.status}</div>
              <div className="mt-1 text-[#8b93a1]">Kuantum, tumpukan, biaya, penerima, dan reservasi stok tidak diubah.</div>
            </div>
            <div>
              <label className="text-sm block mb-1">Nomor dokumen yang salah</label>
              <select value={documentNumberCorrectionModal.oldDocumentNo} onChange={(e) => setDocumentNumberCorrectionModal({ ...documentNumberCorrectionModal, oldDocumentNo: e.target.value, newDocumentNo: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 font-mono text-sm">
                {[...new Set([...(documentNumberCorrectionModal.load.documents || []), ...(documentNumberCorrectionModal.load.items || []).map((item) => item.documentNo), documentNumberCorrectionModal.load.ref].filter(Boolean))].map((doc) => <option key={doc} value={doc}>{doc}</option>)}
              </select>
            </div>
            <div>
              <label className="text-sm block mb-1">Nomor dokumen yang benar</label>
              <input value={documentNumberCorrectionModal.newDocumentNo} onChange={(e) => setDocumentNumberCorrectionModal({ ...documentNumberCorrectionModal, newDocumentNo: e.target.value })} className="w-full bg-[#0b0f17] border border-[#a855f7] rounded-lg px-3 py-2.5 font-mono text-sm" placeholder="Contoh: SO/10366/09/2026/09001" />
            </div>
            <div>
              <label className="text-sm block mb-1">Alasan koreksi</label>
              <textarea rows="3" value={documentNumberCorrectionModal.reason} onChange={(e) => setDocumentNumberCorrectionModal({ ...documentNumberCorrectionModal, reason: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm" placeholder="Contoh: salah ketik titik pada nomor SO" />
            </div>
            {String(documentNumberCorrectionModal.oldDocumentNo || '').trim() !== String(documentNumberCorrectionModal.newDocumentNo || '').trim() && <div className="rounded-lg border border-[#3b2b58] bg-[#171021] p-3 text-xs text-[#d8b4fe]">
              {String(documentNumberCorrectionModal.oldDocumentNo || '').toUpperCase()} → {String(documentNumberCorrectionModal.newDocumentNo || '').toUpperCase()}
            </div>}
          </div>}
          <DialogFooter>
            <button disabled={Boolean(busyId)} onClick={() => setDocumentNumberCorrectionModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button>
            <button disabled={Boolean(busyId)} onClick={saveDocumentNumberCorrection} className="px-4 py-2 rounded-lg bg-[#7e22ce] text-white disabled:opacity-50">{busyId ? 'Mengoreksi...' : 'Simpan Koreksi Nomor'}</button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog open={Boolean(stackCorrectionModal)} onOpenChange={(open) => { if (!open && !busyId) setStackCorrectionModal(null); }}>
        <DialogContent className="max-w-lg border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]">
          <DialogHeader>
            <DialogTitle>Koreksi Tumpukan Pengambilan</DialogTitle>
            <DialogDescription className="text-[#8b93a1]">
              Khusus transaksi yang sudah Selesai Muat. Koreksi hanya memindahkan sumber fisik tumpukan; total stok produk dan kuantum dokumen tetap sama.
            </DialogDescription>
          </DialogHeader>
          {stackCorrectionModal && (() => {
            const selectedItem = (stackCorrectionModal.load.items || [])[Number(stackCorrectionModal.itemIndex)];
            const options = stackCorrectionOptions(stackCorrectionModal);
            return <div className="space-y-4">
              <div className="rounded-lg border border-[#263244] bg-[#0b0f17] p-3 text-xs">
                <div><b>{stackCorrectionModal.load.bon_no}</b> · {stackCorrectionModal.load.antrian}</div>
                <div className="mt-1 text-[#8b93a1]">Nomor antrean dan Bon Muat tetap sebagai histori awal; yang dikoreksi adalah tumpukan sumber fisik.</div>
              </div>
              <div>
                <label className="text-sm block mb-1">Komoditas / tumpukan yang salah</label>
                <select value={stackCorrectionModal.itemIndex} onChange={(e) => setStackCorrectionModal({ ...stackCorrectionModal, itemIndex: Number(e.target.value), stackCode: '' })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm">
                  {(stackCorrectionModal.load.items || []).map((item, index) => item.stackCode && Number(item.qty || 0) > 0 ? <option key={index} value={index}>{item.name} · {formatNum(item.qty)} {item.unit} · saat ini {item.stackCode}</option> : null)}
                </select>
              </div>
              {selectedItem && <div>
                <label className="text-sm block mb-1">Tumpukan pengambilan yang benar</label>
                <select value={stackCorrectionModal.stackCode} onChange={(e) => setStackCorrectionModal({ ...stackCorrectionModal, stackCode: e.target.value })} className="w-full bg-[#0b0f17] border border-[#a855f7] rounded-lg px-3 py-2.5 text-sm">
                  <option value="">Pilih tumpukan...</option>
                  {options.map((row) => <option key={row.id || row.stackCode} value={row.stackCode}>{row.stackCode} · tersedia fisik {formatNum(row.primaryQty)} {selectedItem.unit}</option>)}
                </select>
                {options.length === 0 && <div className="mt-1 text-xs text-[#fbbf24]">Tidak ada tumpukan lain dengan saldo fisik yang cukup untuk kuantum ini.</div>}
              </div>}
              <div>
                <label className="text-sm block mb-1">Alasan koreksi</label>
                <textarea rows="3" value={stackCorrectionModal.reason} onChange={(e) => setStackCorrectionModal({ ...stackCorrectionModal, reason: e.target.value })} placeholder="Contoh: barang secara fisik dimuat dari RTR/A01, bukan 18/C01" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm" />
              </div>
              {selectedItem && stackCorrectionModal.stackCode && <div className="rounded-lg border border-[#3b2b58] bg-[#171021] p-3 text-xs text-[#d8b4fe]">
                {selectedItem.stackCode} akan dikembalikan {formatNum(selectedItem.qty)} {selectedItem.unit}; {stackCorrectionModal.stackCode} akan dikurangi dengan kuantum yang sama. Total stok produk tidak berubah.
              </div>}
            </div>;
          })()}
          <DialogFooter>
            <button disabled={Boolean(busyId)} onClick={() => setStackCorrectionModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button>
            <button disabled={Boolean(busyId) || !stackCorrectionModal?.stackCode} onClick={saveStackCorrection} className="px-4 py-2 rounded-lg bg-[#7e22ce] text-white disabled:opacity-50">{busyId ? 'Mengoreksi...' : 'Simpan Koreksi Tumpukan'}</button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog open={Boolean(editModal)} onOpenChange={(open) => { if (!open && !busyId) setEditModal(null); }}><DialogContent className="max-w-2xl border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]"><DialogHeader><DialogTitle>Koreksi Pengeluaran</DialogTitle><DialogDescription className="text-[#8b93a1]">Khusus Superadmin · hanya tersedia sebelum pemuatan dimulai. Riwayat koreksi tetap disimpan.</DialogDescription></DialogHeader>{editModal && <div className="space-y-4"><div className="grid grid-cols-1 sm:grid-cols-2 gap-3"><div><label className="text-sm block mb-1">Nomor Polisi</label><input value={editModal.polisi} onChange={(e) => setEditModal({ ...editModal, polisi: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /></div><div><label className="text-sm block mb-1">Nama Sopir / Pengambil</label><input value={editModal.pengambil} onChange={(e) => setEditModal({ ...editModal, pengambil: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /></div></div><div><label className="text-sm block mb-1">Nomor Dokumen</label>{editModal.documents.map((doc, index) => <input key={index} value={doc} onChange={(e) => { const documents = [...editModal.documents]; documents[index] = e.target.value; setEditModal({ ...editModal, documents }); }} className="w-full mb-2 bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 font-mono text-sm" />)}</div><div className="space-y-2">{editModal.items.map((item, index) => <div key={index} className="grid grid-cols-1 sm:grid-cols-[1fr_110px_190px] gap-2 rounded-lg border border-[#202a38] bg-[#0b0f17] p-3"><div><div className="text-sm font-semibold">{item.name}</div><div className="text-xs text-[#8b93a1]">{item.unit}</div></div><div><label className="text-xs text-[#8b93a1]">Kuantum awal dokumen</label><input aria-label="Kuantum awal dokumen" type="number" min="0.01" step="any" value={item.documentQty || ''} onChange={(e) => updateEditItem(index, { documentQty: e.target.value })} placeholder="Total asli" className="w-full mt-1 mb-2 bg-[#0d121b] border border-[#242f3d] rounded-lg px-3 py-2" /><label className="text-xs text-[#8b93a1]">Kuantum muat</label><input type="number" min="0.01" step="any" value={item.qty} onChange={(e) => updateEditItem(index, { qty: e.target.value })} className="w-full mt-1 bg-[#0d121b] border border-[#242f3d] rounded-lg px-3 py-2" /></div><div><label className="text-xs text-[#8b93a1]">Dokumen sumber</label><select value={item.documentNo || editModal.documents[0] || ''} onChange={(e) => updateEditItem(index, { documentNo: e.target.value })} className="w-full mt-1 bg-[#0d121b] border border-[#242f3d] rounded-lg px-2 py-2 text-xs">{editModal.documents.map((doc) => <option key={doc} value={doc}>{doc || 'Isi dokumen...'}</option>)}</select></div></div>)}</div></div>}<DialogFooter><button disabled={Boolean(busyId)} onClick={() => setEditModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button><button disabled={Boolean(busyId)} onClick={saveEdit} className="btn-primary px-4 py-2 rounded-lg disabled:opacity-50">{busyId ? 'Menyimpan...' : 'Simpan Koreksi'}</button></DialogFooter></DialogContent></Dialog>
      <Dialog open={Boolean(cancelModal)} onOpenChange={(open) => { if (!open && !busyId) setCancelModal(null); }}><DialogContent className="max-w-md border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]"><DialogHeader><DialogTitle>Batalkan Dokumen Pengeluaran</DialogTitle><DialogDescription className="text-[#8b93a1]">Pembatalan sebelum Selesai Muat tidak mengurangi stok dan melepaskan reservasi dokumen/barang yang dibatalkan. Riwayat pembatalan tetap disimpan. Dokumen yang sudah selesai harus dikoreksi melalui retur atau dokumen balik.</DialogDescription></DialogHeader>{cancelModal && <div className="space-y-3"><div><label className="text-sm block mb-1">Dokumen yang dibatalkan</label><select value={cancelModal.documentNo} onChange={(e) => setCancelModal({ ...cancelModal, documentNo: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5"><option value="">Semua dokumen pada antrian</option>{(cancelModal.load.documents || [cancelModal.load.ref]).map((doc) => <option key={doc} value={doc}>{doc}</option>)}</select><p className="text-xs text-[#8b93a1] mt-1">Pilih satu dokumen untuk pembatalan sebagian pada pemuatan multi-dokumen. Jika pemuatan sudah dimulai, dokumen lain tetap berstatus Sedang Dimuat.</p></div><div><label className="text-sm block mb-1">Alasan pembatalan</label><textarea rows="3" value={cancelModal.reason} onChange={(e) => setCancelModal({ ...cancelModal, reason: e.target.value })} placeholder="Contoh: permintaan dibatalkan oleh penerima" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /></div></div>}<DialogFooter><button disabled={Boolean(busyId)} onClick={() => setCancelModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Kembali</button><button disabled={Boolean(busyId)} onClick={saveCancellation} className="px-4 py-2 rounded-lg bg-[#dc2626] text-white disabled:opacity-50">{busyId ? 'Membatalkan...' : 'Simpan Pembatalan'}</button></DialogFooter></DialogContent></Dialog>
      <Dialog open={Boolean(paymentModal)} onOpenChange={(open) => { if (!open && !costBusy) setPaymentModal(null); }}><DialogContent className="max-w-md border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]"><DialogHeader><DialogTitle>Pembayaran Biaya Pemuatan</DialogTitle><DialogDescription className="text-[#8b93a1]">Dokumen {paymentModal?.load?.ref} · biaya ini hanya catatan internal.</DialogDescription></DialogHeader>{paymentModal && <div className="space-y-3"><div><label className="text-sm block mb-1">Nominal diterima</label><input type="number" min="1" value={paymentModal.amount} onChange={(e) => setPaymentModal({ ...paymentModal, amount: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 font-mono" /></div><div><label className="text-sm block mb-1">Metode</label><select value={paymentModal.method} onChange={(e) => setPaymentModal({ ...paymentModal, method: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5"><option value="TUNAI">Tunai</option><option value="TRANSFER">Transfer</option><option value="PIUTANG">Piutang / Disetujui</option></select></div><div><label className="text-sm block mb-1">Nama pembayar</label><input value={paymentModal.payer} onChange={(e) => setPaymentModal({ ...paymentModal, payer: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /></div><textarea rows="2" value={paymentModal.note} onChange={(e) => setPaymentModal({ ...paymentModal, note: e.target.value })} placeholder="Catatan (opsional)" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" /></div>}<DialogFooter><button onClick={() => setPaymentModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button><button disabled={costBusy} onClick={saveLoadingPayment} className="btn-primary px-4 py-2 rounded-lg">{costBusy ? 'Menyimpan...' : 'Simpan Pembayaran'}</button></DialogFooter></DialogContent></Dialog>
      <Dialog open={Boolean(settlementCorrectionModal)} onOpenChange={(open) => { if (!open && !busyId) setSettlementCorrectionModal(null); }}>
        <DialogContent className="max-w-2xl max-h-[calc(100dvh-2rem)] sm:max-h-[90vh] overflow-y-auto border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]">
          <DialogHeader>
            <DialogTitle>Koreksi Penyelesaian SO</DialogTitle>
            <DialogDescription className="text-[#8b93a1]">
              Koreksi ini hanya mengubah hubungan SO dengan Memo/ND/CT. Stok fisik, tumpukan, Bon Muat, dan Surat Jalan tidak berubah.
            </DialogDescription>
          </DialogHeader>
          {settlementCorrectionModal && <div className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-sm block mb-1">Nomor SO</label>
                <input value={settlementCorrectionModal.documentNo} onChange={(e) => setSettlementCorrectionModal({ ...settlementCorrectionModal, documentNo: e.target.value })} className="w-full bg-[#0b0f17] border border-[#a855f7] rounded-lg px-3 py-2.5 font-mono" />
              </div>
              <div>
                <label className="text-sm block mb-1">Penerima / Tujuan</label>
                <input value={settlementCorrectionModal.party} onChange={(e) => setSettlementCorrectionModal({ ...settlementCorrectionModal, party: e.target.value })} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" />
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={() => fillAllSameSource(settlementCorrectionModal, setSettlementCorrectionModal)} className="rounded-lg border border-[#2563eb] px-3 py-2 text-xs font-semibold text-[#93c5fd] hover:bg-[#2563eb]/10">
                Ambil Semua Sisa {settlementCorrectionModal.load.document_type}
              </button>
              <span className="self-center text-[10px] text-[#8b93a1]">Kapasitas tiap baris sudah termasuk alokasi SO lama yang sedang dikoreksi.</span>
            </div>
            <div className="space-y-2">
              {(settlementCorrectionModal.sources || []).map((row, index) => <div key={`${row.loadId}-${row.sourceDocumentNo}-${row.productId}`} className="rounded-lg border border-[#263244] bg-[#0b0f17] p-3">
                <div className="flex flex-wrap justify-between gap-2">
                  <div>
                    <div className="font-mono text-xs text-[#93c5fd]">{row.sourceDocumentNo}</div>
                    <div className="text-sm font-semibold">{row.name}</div>
                    <div className="text-[10px] text-[#8b93a1]">Pemuatan {row.bonNo || row.loadId}</div>
                  </div>
                  <div className="text-right text-xs">
                    <div className="text-[#8b93a1]">Alokasi sebelumnya</div>
                    <div className="font-mono">{formatNum(row.currentQty || 0)} {row.unit}</div>
                    <div className="text-[#8b93a1] mt-1">Maksimum koreksi</div>
                    <div className="font-mono text-[#fbbf24]">{formatNum(row.remaining)} {row.unit}</div>
                  </div>
                </div>
                <input type="number" min="0" max={row.remaining} step="any" value={row.qty} onChange={(e) => updateSettlementCorrectionSource(index, { qty: e.target.value })} className="w-full mt-3 bg-[#0d121b] border border-[#a855f7]/60 rounded-lg px-3 py-2 font-mono" />
              </div>)}
            </div>
            <div className="flex justify-between rounded-lg border border-[#263244] bg-[#101722] px-3 py-2 text-sm">
              <span>Total penyelesaian setelah koreksi</span>
              <span className="font-mono font-semibold text-[#d8b4fe]">{formatNum((settlementCorrectionModal.sources || []).reduce((sum, row) => sum + Number(row.qty || 0), 0))}</span>
            </div>
            <div>
              <label className="text-sm block mb-1">Alasan koreksi / pembatalan</label>
              <textarea rows="3" value={settlementCorrectionModal.reason} onChange={(e) => setSettlementCorrectionModal({ ...settlementCorrectionModal, reason: e.target.value })} placeholder="Contoh: kuantum SO yang diterbitkan berbeda dari input sebelumnya" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" />
            </div>
            <textarea rows="2" value={settlementCorrectionModal.note} onChange={(e) => setSettlementCorrectionModal({ ...settlementCorrectionModal, note: e.target.value })} placeholder="Catatan SO (opsional)" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" />
          </div>}
          <DialogFooter className="flex-wrap">
            <button disabled={Boolean(busyId)} onClick={() => setSettlementCorrectionModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Tutup</button>
            <button disabled={Boolean(busyId)} onClick={cancelSettlementCorrection} className="px-4 py-2 border border-[#ef4444] text-[#f87171] rounded-lg disabled:opacity-50">Batalkan Tautan SO</button>
            <button disabled={Boolean(busyId)} onClick={saveSettlementCorrection} className="px-4 py-2 bg-[#7e22ce] text-white rounded-lg disabled:opacity-50">{busyId ? 'Menyimpan...' : 'Simpan Koreksi SO'}</button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog open={Boolean(documentModal)} onOpenChange={(open) => { if (!open && !busyId) setDocumentModal(null); }}>
        <DialogContent className="max-w-2xl max-h-[calc(100dvh-2rem)] sm:max-h-[90vh] overflow-y-auto overscroll-contain touch-pan-y border-[#242f3d] bg-[#0d121b] text-[#e7ebf2]">
          <DialogHeader>
            <DialogTitle>{documentModal?.mode === 'SO_RETUR' ? 'Retur Barang dari SO' : documentModal?.mode === 'CR_FISIK' ? 'Realisasi Fisik CR' : documentModal?.mode === 'CR' ? 'Catat CR (Dokumen Payung)' : documentModal?.mode === 'RETUR' ? 'Retur Barang Memo' : 'Tautkan Dokumen Penjualan (SO)'}</DialogTitle>
            <DialogDescription className="text-[#8b93a1]">
              {documentModal?.mode === 'SO'
                ? `Satu nomor SO dapat mengambil saldo dari beberapa ${documentModal?.load?.document_type || 'dokumen'} sekaligus. Isi kuantum pada sumber yang digunakan.`
                : `Dokumen induk: ${documentModal?.load?.document_type} · ${documentModal?.load?.ref}. Riwayat dokumen lama tidak akan ditimpa.`}
            </DialogDescription>
          </DialogHeader>
          {documentModal && <div className="space-y-4">
            {documentModal.mode !== 'SO' && (documentModal.load.documents || [documentModal.load.ref]).length > 1 && <div>
              <label className="text-sm block mb-1">Dokumen sumber</label>
              <select value={documentModal.sourceDocumentNo} onChange={(e) => {
                const sourceDocumentNo = e.target.value;
                const cr = administrativeCrFor(documentModal.load, sourceDocumentNo);
                setDocumentModal({ ...documentModal, sourceDocumentNo, items: returnItemsFor(documentModal.load, documentModal.mode, sourceDocumentNo), administrativeOnly: documentModal.mode === 'CR', physicalRealization: documentModal.mode === 'CR_FISIK', documentNo: documentModal.mode === 'CR_FISIK' ? (cr?.no || '') : documentModal.documentNo, crDocumentNo: documentModal.mode === 'CR_FISIK' ? (cr?.no || '') : '' });
              }} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5">
                {(documentModal.load.documents || [documentModal.load.ref]).map((doc) => <option key={doc} value={doc}>{doc}</option>)}
              </select>
            </div>}

            {documentModal.mode === 'SO' ? <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-sm block mb-1">Nomor SO</label>
                <input value={documentModal.documentNo} onChange={(e) => setDocumentModal({ ...documentModal, documentNo: e.target.value })} placeholder="SO/xxxx/mm/09001" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" />
              </div>
              <div>
                <label className="text-sm block mb-1">Penerima / Tujuan</label>
                <input value={documentModal.party || ''} onChange={(e) => setDocumentModal({ ...documentModal, party: e.target.value })} placeholder="Nama penerima / tujuan SO" className="w-full bg-[#0b0f17] border border-[#294263] rounded-lg px-3 py-2.5" />
              </div>
            </div> : <div>
              <label className="text-sm block mb-1">Nomor Dokumen {documentModal.mode === 'SO_RETUR' ? 'Retur' : documentModal.mode === 'CR_FISIK' ? 'CR' : documentModal.mode}</label>
              <input disabled={documentModal.mode === 'CR_FISIK'} value={documentModal.documentNo} onChange={(e) => setDocumentModal({ ...documentModal, documentNo: e.target.value })} placeholder={documentModal.mode === 'CR' || documentModal.mode === 'CR_FISIK' ? 'CR/...' : isReturnMode(documentModal.mode) ? 'RT/... atau RM/...' : 'SO/xxxx/mm/09001'} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 disabled:opacity-70" />
            </div>}

            {documentModal.mode === 'SO' ? <div className="space-y-3">
              <div className="rounded-lg border border-[#1d4ed8]/40 bg-[#0b1424] px-3 py-2 text-xs text-[#93c5fd]">
                Alokasi SO dapat dibagi ke beberapa dokumen sumber. Contoh: ND1 sisa 100 + ND2 sisa 100 = SO 200 dengan nomor SO yang sama.
              </div>
              <div className="flex flex-wrap gap-2">
                <button type="button" onClick={() => fillAllSameSource(documentModal, setDocumentModal)} className="inline-flex items-center gap-2 rounded-lg border border-[#2563eb] px-3 py-2 text-xs font-semibold text-[#93c5fd] hover:bg-[#2563eb]/10">
                  Ambil Semua Sisa {documentModal.load.document_type}
                </button>
                <span className="self-center text-[10px] text-[#8b93a1]">Mengisi otomatis seluruh sisa pemuatan yang memakai nomor {((documentModal.load.documents || [documentModal.load.ref])[0] || documentModal.load.ref || '')}.</span>
              </div>
              {(documentModal.sources || []).length ? (documentModal.sources || []).map((row, index) => <div key={`${row.loadId}-${row.sourceDocumentNo}-${row.productId}`} className={`rounded-lg border p-3 ${row.isCurrent ? 'border-[#2563eb]/60 bg-[#0b1424]' : 'border-[#202a38] bg-[#0b0f17]'}`}>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <div className="font-mono text-xs font-semibold text-[#93c5fd]">{row.sourceDocumentNo}</div>
                    <div className="text-sm font-semibold mt-1">{row.name}</div>
                    {row.party && <div className="text-[10px] text-[#8b93a1]">{row.party}</div>}
                  </div>
                  <div className="text-right">
                    <div className="text-[10px] text-[#8b93a1]">Sisa dokumen</div>
                    <div className="font-mono text-sm">{formatNum(row.remaining)} {row.unit}</div>
                  </div>
                </div>
                <div className="mt-3">
                  <label className="text-xs text-[#8b93a1]">Dipakai untuk SO ini</label>
                  <input type="number" min="0" max={row.remaining} step="any" value={row.qty} onChange={(e) => updateSettlementSource(index, { qty: e.target.value })} className="w-full mt-1 bg-[#0d121b] border border-[#294263] rounded-lg px-3 py-2 font-mono" />
                </div>
              </div>) : <div className="rounded-lg border border-[#7f1d1d] bg-[#1c0c0c] p-3 text-sm text-[#fca5a5]">Tidak ada saldo dokumen sumber yang masih dapat ditautkan.</div>}
              <div className="flex justify-between rounded-lg border border-[#263244] bg-[#101722] px-3 py-2 text-sm">
                <span>Total kuantum SO</span>
                <span className="font-mono font-semibold text-[#60a5fa]">{formatNum((documentModal.sources || []).reduce((sum, row) => sum + Number(row.qty || 0), 0))}</span>
              </div>
            </div> : <div className="space-y-3">
              {documentModal.mode === 'CR' && documentModal.administrativeOnly
                ? <div className="rounded-lg border border-[#166534] bg-[#07170f] p-4">
                    <div className="text-sm font-semibold text-[#86efac]">CR sebagai dokumen payung administratif</div>
                    <div className="mt-1 text-xs text-[#a7f3d0]">CR dicatat sekarang tanpa menambah stok. Setelah itu saldo CR dapat ditutup oleh SO dan/atau Realisasi Fisik CR. Hanya realisasi fisik yang menambah stok/tumpukan.</div>
                    <div className="mt-3 space-y-1">{documentModal.items.map((item) => <div key={item.productId} className="flex justify-between gap-3 text-xs"><span>{item.name}</span><span className="font-mono text-[#86efac]">CR {formatNum(item.sourceQty)} {item.unit}</span></div>)}</div>
                  </div>
                : documentModal.items.map((item, index) => <div key={item.productId} className="rounded-lg border border-[#202a38] bg-[#0b0f17] p-3">
                    <div className="flex justify-between gap-3 mb-2"><span className="text-sm font-semibold">{item.name}</span><span className="text-xs text-[#8b93a1]">{documentModal.mode === 'CR_FISIK' ? 'Sisa CR' : 'Sisa'} {formatNum(item.remaining)} {item.unit}</span></div>
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                      <div><label className="text-xs text-[#8b93a1]">Kembali Good</label><input type="number" min="0" max={item.remaining} value={item.goodQty} onChange={(e) => updateDocumentItem(index, { goodQty: e.target.value })} className="w-full mt-1 bg-[#0d121b] border border-[#242f3d] rounded-lg px-3 py-2" /></div>
                      <div><label className="text-xs text-[#8b93a1]">Kembali Damage</label><input type="number" min="0" max={item.remaining} value={item.damagedQty} onChange={(e) => updateDocumentItem(index, { damagedQty: e.target.value })} className="w-full mt-1 bg-[#0d121b] border border-[#242f3d] rounded-lg px-3 py-2" /></div>
                      <div><label className="text-xs text-[#8b93a1]">Tumpukan barang Good</label><select value={item.stackCode} onChange={(e) => updateDocumentItem(index, { stackCode: e.target.value })} className="w-full mt-1 bg-[#0d121b] border border-[#242f3d] rounded-lg px-2 py-2"><option value="">Pilih lokasi...</option>{STACKS.map((code) => <option key={code}>{code}</option>)}</select></div>
                    </div>
                  </div>)}
            </div>}

            <textarea rows="2" value={documentModal.note} onChange={(e) => setDocumentModal({ ...documentModal, note: e.target.value })} placeholder="Catatan (opsional)" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5" />
          </div>}
          <DialogFooter>
            <button disabled={Boolean(busyId)} onClick={() => setDocumentModal(null)} className="px-4 py-2 border border-[#242f3d] rounded-lg">Batal</button>
            <button disabled={Boolean(busyId)} onClick={saveLinkedDocument} className="btn-primary px-4 py-2 rounded-lg disabled:opacity-50">{busyId ? 'Menyimpan...' : documentModal?.mode === 'SO' ? 'Simpan Alokasi SO' : documentModal?.mode === 'CR' ? 'Simpan Nomor CR' : documentModal?.mode === 'CR_FISIK' ? 'Simpan Realisasi Fisik' : 'Simpan Dokumen'}</button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
};

export default Pengeluaran;
