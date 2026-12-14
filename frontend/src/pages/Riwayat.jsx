import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { Search, Download, DollarSign, Printer, X, CheckCircle2, AlertTriangle, CreditCard } from 'lucide-react';
import { useData } from '../context/DataContext';
import api, { apiError, downloadApiFile, printApiFile } from '../lib/api';
import { formatNum, formatDate, formatRp } from '../mock';
import { toast } from 'sonner';
import { packagingText, totalWeight } from '../lib/packaging';
import PaginationControls from '../components/PaginationControls';
import { usePagedRead } from '../lib/usePagedRead';
import { hasPermission } from '../lib/permissions';

const typeBadge = (type) => {
  if (type === 'MASUK') return { background: 'rgba(34,197,94,.15)', color: '#22c55e' };
  if (type === 'KELUAR') return { background: 'rgba(239,68,68,.15)', color: '#ef4444' };
  if (type === 'KOREKSI') return { background: 'rgba(245,158,11,.15)', color: '#f59e0b' };
  if (type === 'PENYESUAIAN') return { background: 'rgba(59,130,246,.15)', color: '#60a5fa' };
  return { background: 'rgba(148,163,184,.15)', color: '#94a3b8' };
};

const transactionChannel = (transaction) => {
  if (transaction.channel) return transaction.channel;
  return transaction.type === 'KOREKSI' ? '' : 'KOM';
};

const normalizeUnloadingGroup = (value) => {
  const text = String(value || '').toUpperCase();
  if (!text || text.includes('RTR')) return '';
  if (text.includes('GRUP 2') || text.includes('MANDOR 2') || text.includes('MP1') || /21-24/.test(text)) {
    return 'MANDOR 2 - MP1/GBB 21-24';
  }
  if (text.includes('GRUP 1') || text.includes('MANDOR 1') || /17-20/.test(text)) {
    return 'MANDOR 1 - GBB 17-20';
  }
  return '';
};

const normalizeLoadingGroup = (value) => {
  const text = String(value || '').trim().toUpperCase();
  if (!text) return '';
  if (text.includes('RTR') || text.includes('GRUP 3')) return 'GRUP 3 - RTR';
  if (text.includes('GRUP 2') || text.includes('MP1') || /21\s*[-/]\s*24/.test(text) || /\b(21|22|23|24)\b/.test(text)) {
    return 'GRUP 2 - MP1/21-24';
  }
  if (text.includes('GRUP 1') || /17\s*-\s*20/.test(text) || /\b(17|18|19|20)\b/.test(text)) {
    return 'GRUP 1 - GBB 17-20';
  }
  return text;
};

const loadingUhLabel = (group) => ({
  'GRUP 1 - GBB 17-20': 'UH 1 - GBB 17-20',
  'GRUP 2 - MP1/21-24': 'UH 2 - MP1/21-24',
  'GRUP 3 - RTR': 'UH 3 - RTR',
}[group] || group || 'UH');

const unloadingUhLabel = (group) => ({
  'MANDOR 1 - GBB 17-20': 'UH 1 - GBB 17-20',
  'MANDOR 2 - MP1/GBB 21-24': 'UH 2 - MP1/GBB 21-24',
}[group] || group || 'UH');

const settlementEligibleFee = (fee) => {
  const row = fee || {};
  return String(row.mode || '').trim().toUpperCase() !== 'TERMASUK' && !row.settlementExcluded;
};

const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;',
}[char]));

const Riwayat = () => {
  const { user, recordLoadingFeePayment, canWrite } = useData();
  const canViewCosts = hasPermission(user?.role, 'costView');
  const [transactions, setTransactions] = useState([]);
  const [outboundLoads, setOutboundLoads] = useState([]);
  const [reportBusy, setReportBusy] = useState('');
  const [summary, setSummary] = useState(null);
  const [q, setQ] = useState('');
  const [type, setType] = useState('SEMUA');
  const [kondisi, setKondisi] = useState('SEMUA');
  const [channel, setChannel] = useState('SEMUA');
  const [exporting, setExporting] = useState(false);
  const todayText = (() => {
    const now = new Date();
    const pad = (value) => String(value).padStart(2, '0');
    return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  })();
  const [exportStartDate, setExportStartDate] = useState(todayText);
  const [exportEndDate, setExportEndDate] = useState(todayText);
  const [unloadingOpen, setUnloadingOpen] = useState(false);
  const [loadingOpen, setLoadingOpen] = useState(false);
  const [costSettlements, setCostSettlements] = useState({ loading: [], unloading: [] });
  const [feePayment, setFeePayment] = useState(null);
  const [settlementModal, setSettlementModal] = useState(null);
  const [savingPayment, setSavingPayment] = useState(false);
  const [page, setPage] = useState(1);

  const printInboundWeighing = async (transaction) => {
    if (!transaction?.operation_id || !transaction?.weighing_form) {
      toast.error('Bukti timbang tidak tersedia untuk penerimaan ini');
      return;
    }
    try {
      await printApiFile(`/export/weighing-form/inbound/${transaction.operation_id}.pdf`);
    } catch (error) {
      toast.error(apiError(error));
    }
  };

  const loadCostSettlements = useCallback(async () => {
    try {
      const { data } = await api.get('/cost-settlements');
      setCostSettlements({ loading: data.loading || [], unloading: data.unloading || [] });
    } catch (error) {
      console.error('cost settlements failed', error);
      throw error;
    }
  }, []);

  const pageSize = 10;
  const pageData = usePagedRead('/transactions/page', { page, pageSize, kind: type, kondisi, channel, q: q.slice(0, 200) }, { pollMs: 30000 });
  const paginatedTransactions = pageData.items;
  const loadSummary = useCallback(async (signal) => {
    try {
      const { data } = await api.get('/transactions/summary', { signal });
      if (!signal?.aborted) setSummary(data);
    } catch (error) { if (!signal?.aborted) setSummary(null); }
  }, []);
  useEffect(() => {
    let controller = null;
    let disposed = false;
    const refresh = async () => {
      if (disposed || controller || document.visibilityState !== 'visible' || !navigator.onLine) return;
      const request = new AbortController();
      controller = request;
      try { await loadSummary(request.signal); }
      finally { if (controller === request) controller = null; }
    };
    refresh();
    const timer = window.setInterval(refresh, 60000);
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('online', refresh);
    return () => {
      disposed = true;
      controller?.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refresh);
      document.removeEventListener('online', refresh);
    };
  }, [loadSummary]);
  useEffect(() => { setPage(1); }, [q, type, kondisi, channel]);
  useEffect(() => {
    if (pageData.status === 'ready' && page > Math.max(1, Math.ceil(pageData.total / pageSize))) setPage(Math.max(1, Math.ceil(pageData.total / pageSize)));
  }, [pageData.status, pageData.total, page]);
  const openCostReport = async (kind) => {
    if (reportBusy || !canViewCosts) return;
    setReportBusy(kind);
    try {
      const endpoint = kind === 'loading' ? '/outbound-loads/loading-cost-rows' : '/transactions/unloading-cost-rows';
      const [{ data }] = await Promise.all([api.get(endpoint), loadCostSettlements()]);
      if (!Array.isArray(data)) throw new Error('Data rekap tidak lengkap');
      if (kind === 'loading') { setOutboundLoads(data); setLoadingOpen(true); }
      else { setTransactions(data); setUnloadingOpen(true); }
    } catch (error) { toast.error(apiError(error)); }
    finally { setReportBusy(''); }
  };

  const unloadingDays = useMemo(() => {
    const days = {};
    transactions
      .filter((t) => t.type === 'MASUK' && !t.voided && settlementEligibleFee(t.unloading_cost) && Number(t.unloading_cost?.total || 0) > 0)
      .forEach((t) => {
        const group = normalizeUnloadingGroup(t.unloading_group);
        if (!group) return;
        const date = t.operational_date || String(t.time || '').slice(0, 10) || '-';
        const day = days[date] || {
          date,
          totals: { labor: 0, daily: 0, warehouse: 0, total: 0, chargeable: 0 },
          groups: {},
          items: [],
        };
        const groupTotals = day.groups[group] || { labor: 0, daily: 0, warehouse: 0, total: 0, chargeable: 0 };
        ['labor', 'daily', 'warehouse', 'total', 'chargeable'].forEach((key) => {
          const value = Number(t.unloading_cost?.[key] || 0);
          day.totals[key] += value;
          groupTotals[key] += value;
        });
        day.groups[group] = groupTotals;
        day.items.push({ ...t, unloading_group: group });
        days[date] = day;
      });
    return Object.values(days).sort((a, b) => String(b.date).localeCompare(String(a.date)));
  }, [transactions]);

  const unloadingGrandTotal = unloadingDays.reduce((sum, day) => sum + Number(day.totals.total || 0), 0);

  const loadingDays = useMemo(() => {
    const days = {};
    (outboundLoads || [])
      .filter((load) => load.status === 'Selesai')
      .forEach((load) => {
        const eligibleItems = (load.items || []).filter((item) => settlementEligibleFee(item.loadingFee));
        const eligibleCost = Object.fromEntries(
          ['labor', 'daily', 'warehouse', 'total', 'chargeable'].map((key) => [
            key,
            eligibleItems.reduce((sum, item) => sum + Number(item.loadingFee?.[key] || 0), 0),
          ]),
        );
        if (Number(eligibleCost.total || 0) <= 0) return;

        const date = load.operational_date || String(load.completed_at || load.created_at || '').slice(0, 10) || '-';
        const day = days[date] || {
          date,
          totals: { labor: 0, daily: 0, warehouse: 0, total: 0, chargeable: 0, collected: 0, outstanding: 0 },
          groups: {},
          items: [],
          loads: [],
        };

        ['labor', 'daily', 'warehouse', 'total', 'chargeable'].forEach((key) => {
          day.totals[key] += Number(eligibleCost[key] || 0);
        });
        const collected = Math.min(Number(load.loading_fee_payment_total || 0), Number(eligibleCost.chargeable || 0));
        day.totals.collected += collected;
        day.totals.outstanding += Math.max(Number(eligibleCost.chargeable || 0) - collected, 0);

        eligibleItems.forEach((item, index) => {
          const group = item.crewGroup || 'TANPA GRUP BIAYA';
          const fee = item.loadingFee || {};
          const groupTotals = day.groups[group] || { labor: 0, daily: 0, warehouse: 0, total: 0, chargeable: 0 };
          ['labor', 'daily', 'warehouse', 'total', 'chargeable'].forEach((key) => {
            groupTotals[key] += Number(fee[key] || 0);
          });
          day.groups[group] = groupTotals;
          day.items.push({
            id: `${load.id}-${index}`,
            loadId: load.id,
            antrian: load.antrian || '',
            bonNo: load.bon_no || '',
            suratJalanNo: load.surat_jalan_no || '',
            documentNo: item.documentNo || load.ref || '',
            product: item.name || '',
            sku: item.sku || '',
            qty: Number(item.qty || 0),
            unit: item.unit || '',
            stackCode: item.stackCode || item.location || '',
            crewGroup: group,
            fee,
            work: item.loadingWork || {},
            pengambil: load.pengambil || load.party || '',
            paymentStatus: load.loading_fee_payment_status || (Number(eligibleCost.chargeable || 0) > 0 ? 'BELUM_DIBAYAR' : 'TIDAK_DITAGIH'),
            outstanding: Math.max(Number(eligibleCost.chargeable || 0) - Number(load.loading_fee_payment_total || 0), 0),
            payments: load.loading_fee_payments || [],
            isFirstLoadItem: index === 0,
          });
        });

        day.loads.push(load);
        days[date] = day;
      });
    return Object.values(days).sort((a, b) => String(b.date).localeCompare(String(a.date)));
  }, [outboundLoads]);

  const loadingGrandTotal = loadingDays.reduce((sum, day) => sum + Number(day.totals.total || 0), 0);

  const settlementIndex = useMemo(() => {
    const index = { loading: {}, unloading: {} };
    ['loading', 'unloading'].forEach((kind) => {
      (costSettlements[kind] || []).forEach((row) => {
        const canonicalGroup = kind === 'loading'
          ? normalizeLoadingGroup(row.group)
          : normalizeUnloadingGroup(row.group);
        index[kind][`${row.date}:${row.recipient}:${canonicalGroup}`] = row;
      });
    });
    return index;
  }, [costSettlements]);

  const getSettlementInfo = (kind, date, recipient, total, group = '') => {
    const canonicalGroup = kind === 'loading'
      ? normalizeLoadingGroup(group)
      : normalizeUnloadingGroup(group);
    const row = settlementIndex[kind]?.[`${date}:${recipient}:${canonicalGroup}`] || null;
    const paid = Math.min(Number(row?.amount || 0), Number(total || 0));
    const outstanding = Math.max(Number(total || 0) - paid, 0);
    return { row, paid, outstanding, settled: Number(total || 0) > 0 && outstanding <= 1e-9 };
  };

  const accumulatedUnpaid = (kind, days, recipient, key) => days.reduce(
    (sum, day) => sum + Object.entries(day.groups || {}).reduce(
      (groupSum, [group, values]) => groupSum + getSettlementInfo(kind, day.date, recipient, values[key], group).outstanding,
      0,
    ),
    0,
  );

  const loadingLaborUnpaid = accumulatedUnpaid('loading', loadingDays, 'BURUH', 'labor');
  const loadingDailyUnpaid = accumulatedUnpaid('loading', loadingDays, 'HARIAN', 'daily');
  const unloadingLaborUnpaid = accumulatedUnpaid('unloading', unloadingDays, 'BURUH', 'labor');
  const unloadingDailyUnpaid = accumulatedUnpaid('unloading', unloadingDays, 'HARIAN', 'daily');

  const renderSettlementCard = (kind, day, recipient, amount, group) => {
    const label = recipient === 'BURUH' ? 'Buruh' : 'Harian / UH';
    const info = getSettlementInfo(kind, day.date, recipient, amount, group);
    if (Number(amount || 0) <= 0) return null;
    return (
      <div className={`rounded-lg border px-3 py-2 text-xs ${info.settled ? 'border-[#166534] bg-[#14532d]/10' : 'border-[#7f1d1d] bg-[#7f1d1d]/10'}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="font-semibold flex items-center gap-1.5">{info.settled ? <CheckCircle2 size={13} className="text-[#4ade80]" /> : <AlertTriangle size={13} className="text-[#f87171]" />} {label}</div>
            <div className={info.settled ? 'text-[#4ade80] mt-1' : 'text-[#f87171] mt-1'}>{info.settled ? 'Sudah dibayar' : `Belum dibayar ${formatRp(info.outstanding)}`}</div>
            {info.row && <div className="text-[10px] text-[#8b93a1] mt-1">{formatDate(info.row.settledAt)} · {info.row.settledBy || '—'}{info.row.note ? ` · ${info.row.note}` : ''}</div>}
          </div>
          {canWrite && info.outstanding > 0 && (
            <button
              type="button"
              onClick={() => setSettlementModal({ kind, date: day.date, recipient, label, group, total: Number(amount || 0), outstanding: info.outstanding, note: '' })}
              className="px-2.5 py-1.5 rounded-lg border border-[#2563eb] text-[#93c5fd] hover:bg-[#2563eb]/10"
            >
              Tandai dibayar
            </button>
          )}
        </div>
      </div>
    );
  };

  const saveFeePayment = async () => {
    if (!feePayment || savingPayment) return;
    const amount = Number(feePayment.amount || 0);
    if (!(amount > 0) || amount > Number(feePayment.max || 0) + 1e-9) {
      toast.error('Nominal pembayaran harus lebih dari 0 dan tidak boleh melebihi sisa tagihan.');
      return;
    }
    setSavingPayment(true);
    try {
      const savedLoad = await recordLoadingFeePayment(feePayment.loadId, {
        amount,
        method: feePayment.method,
        payer: feePayment.payer,
        note: feePayment.note,
      });
      setOutboundLoads(previous => previous.map(row => row.id === feePayment.loadId ? { ...row, ...savedLoad } : row));
      toast.success('Pembayaran biaya muat berhasil dicatat');
      setFeePayment(null);
    } catch (error) {
      toast.error(apiError(error));
    } finally {
      setSavingPayment(false);
    }
  };

  const saveSettlement = async () => {
    if (!settlementModal || savingPayment) return;
    setSavingPayment(true);
    try {
      const prefix = settlementModal.kind === 'loading' ? 'loading-costs' : 'unloading-costs';
      const { data: savedSettlement } = await api.post(`/${prefix}/${settlementModal.date}/settle`, {
        recipient: settlementModal.recipient,
        group: settlementModal.group || '',
        note: settlementModal.note || '',
      });
      // Perbarui UI langsung dari respons POST yang authoritative. Ini mencegah
      // status tetap merah bila nama grup dari backend memakai format/alias berbeda.
      if (savedSettlement) {
        setCostSettlements((prev) => {
          const rows = [...(prev[settlementModal.kind] || [])];
          const canonicalSavedGroup = settlementModal.kind === 'loading'
            ? normalizeLoadingGroup(savedSettlement.group)
            : normalizeUnloadingGroup(savedSettlement.group);
          const existingIndex = rows.findIndex((row) => {
            const canonicalRowGroup = settlementModal.kind === 'loading'
              ? normalizeLoadingGroup(row.group)
              : normalizeUnloadingGroup(row.group);
            return row.date === savedSettlement.date
              && row.recipient === savedSettlement.recipient
              && canonicalRowGroup === canonicalSavedGroup;
          });
          if (existingIndex >= 0) rows[existingIndex] = savedSettlement;
          else rows.push(savedSettlement);
          return { ...prev, [settlementModal.kind]: rows };
        });
      }
      try { await loadCostSettlements(); } catch (error) { toast.warning('Pembayaran tersimpan. Sinkronisasi ulang rekap belum berhasil.'); }
      toast.success(`Pembayaran ${settlementModal.label} · ${settlementModal.group || 'semua grup'} tanggal ${settlementModal.date} ditandai sudah dibayar`);
      setSettlementModal(null);
    } catch (error) {
      toast.error(apiError(error));
    } finally {
      setSavingPayment(false);
    }
  };

  const printLoadingDay = (day, group, recipient, displayGroup = group) => {
    const key = recipient === 'BURUH' ? 'labor' : 'daily';
    const title = recipient === 'BURUH' ? 'REKAP UPAH BURUH PEMUATAN' : 'REKAP UH GUDANG PEMUATAN';
    const items = (day.items || []).filter((item) => item.crewGroup === group && Number(item.fee?.[key] || 0) > 0);

    const commodityRows = Object.values(items.reduce((result, item) => {
      const product = item.product || 'Komoditi';
      const unit = item.unit || '';
      const rowKey = `${product}|${unit}`;
      const fee = item.fee || {};
      if (!result[rowKey]) {
        result[rowKey] = {
          product,
          unit,
          qty: 0,
          regularQty: 0,
          overtimeQty: 0,
          amount: 0,
          holiday: false,
        };
      }
      result[rowKey].qty += Number(item.qty || 0);
      result[rowKey].regularQty += Number(fee.regularQty ?? item.work?.regularQty ?? item.qty ?? 0);
      result[rowKey].overtimeQty += Number(fee.overtimeQty ?? item.work?.overtimeQty ?? 0);
      result[rowKey].amount += Number(fee[key] || 0);
      result[rowKey].holiday = result[rowKey].holiday || Boolean(fee.holiday);
      return result;
    }, {})).sort((a, b) => String(a.product).localeCompare(String(b.product), 'id'));

    const rows = commodityRows.map((item, index) => {
      const split = `Total ${formatNum(item.qty)} ${item.unit} · Normal ${formatNum(item.regularQty)} ${item.unit} · Lembur ${formatNum(item.overtimeQty)} ${item.unit}`;
      return `<tr><td>${index + 1}</td><td><b>${escapeHtml(item.product)}</b><br/><small>${escapeHtml(split)}${item.holiday ? ' · Hari Libur' : ''}</small></td><td class="r">Rp ${escapeHtml(formatNum(item.amount))}</td></tr>`;
    }).join('');
    const totalAmount = commodityRows.reduce((sum, item) => sum + Number(item.amount || 0), 0);
    const w = window.open('', '_blank', 'width=460,height=720');
    if (!w) return toast.error('Izinkan popup untuk mencetak rekap thermal.');
    w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${title}</title><style>@page{size:80mm auto;margin:3mm}*{box-sizing:border-box}body{width:74mm;margin:0 auto;color:#000;font:12px/1.35 Arial,sans-serif}.center{text-align:center}.title{font-size:15px;font-weight:900;margin:6px 0}.sub{font-size:10px;margin-bottom:8px}table{width:100%;border-collapse:collapse;font-size:11px}th,td{border-bottom:1px dashed #000;padding:6px 2px;text-align:left;vertical-align:top}.r{text-align:right;font-weight:700}.total{font-size:17px;font-weight:900;margin:12px 0}.line{border-top:1px solid #000;margin-top:38px;padding-top:5px;text-align:center;font-size:11px;font-weight:700}small{font-size:9px}</style></head><body><div class="center"><b>PERUM BULOG</b><div>Gudang Sunter Timur I & II</div><div class="title">${title}</div><div class="sub">${escapeHtml(displayGroup)}<br/>Tanggal: ${escapeHtml(day.date)}</div></div><table><thead><tr><th>No</th><th>Komoditi</th><th class="r">Biaya</th></tr></thead><tbody>${rows || '<tr><td colspan="3">Tidak ada biaya</td></tr>'}</tbody></table><div class="total">TOTAL: Rp ${escapeHtml(formatNum(totalAmount))}</div><div class="line">Petugas Gudang</div><div class="line">Penerima ${recipient === 'BURUH' ? 'Buruh' : 'UH Gudang'}</div><script>window.onload=()=>window.print()</script></body></html>`);
    w.document.close();
  };

  const printUnloadingDay = (day, group, recipient, displayGroup = group) => {
    const key = recipient === 'BURUH' ? 'labor' : 'daily';
    const title = recipient === 'BURUH' ? 'REKAP UPAH BURUH BONGKAR' : 'REKAP UH GUDANG BONGKAR';
    const items = (day.items || []).filter((item) => item.unloading_group === group && Number(item.unloading_cost?.[key] || 0) > 0);

    const commodityRows = Object.values(items.reduce((result, item) => {
      const product = item.product || 'Komoditi';
      const fee = item.unloading_cost || {};
      const unit = item.unloading_cost_basis_unit || item.unit || '';
      const basisQty = Number(item.unloading_cost_basis_qty || 0)
        || Number(fee.regularQty || 0) + Number(fee.overtimeQty || 0)
        || Math.abs(Number(item.change || 0));
      const rowKey = `${product}|${unit}`;
      if (!result[rowKey]) {
        result[rowKey] = {
          product,
          unit,
          qty: 0,
          regularQty: 0,
          overtimeQty: 0,
          amount: 0,
          holiday: false,
        };
      }
      result[rowKey].qty += basisQty;
      result[rowKey].regularQty += Number(fee.regularQty ?? item.unloading_work?.regularQty ?? basisQty);
      result[rowKey].overtimeQty += Number(fee.overtimeQty ?? item.unloading_work?.overtimeQty ?? 0);
      result[rowKey].amount += Number(fee[key] || 0);
      result[rowKey].holiday = result[rowKey].holiday || Boolean(fee.holiday);
      return result;
    }, {})).sort((a, b) => String(a.product).localeCompare(String(b.product), 'id'));

    const rows = commodityRows.map((item, index) => {
      const split = `Total ${formatNum(item.qty)} ${item.unit} · Normal ${formatNum(item.regularQty)} ${item.unit} · Lembur ${formatNum(item.overtimeQty)} ${item.unit}`;
      return `<tr><td>${index + 1}</td><td><b>${escapeHtml(item.product)}</b><br/><small>${escapeHtml(split)}${item.holiday ? ' · Hari Libur' : ''}</small></td><td class="r">Rp ${escapeHtml(formatNum(item.amount))}</td></tr>`;
    }).join('');
    const totalAmount = commodityRows.reduce((sum, item) => sum + Number(item.amount || 0), 0);
    const w = window.open('', '_blank', 'width=460,height=720');
    if (!w) return toast.error('Izinkan popup untuk mencetak rekap thermal.');
    w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${title}</title><style>@page{size:80mm auto;margin:3mm}*{box-sizing:border-box}body{width:74mm;margin:0 auto;color:#000;font:12px/1.35 Arial,sans-serif}.center{text-align:center}.title{font-size:15px;font-weight:900;margin:6px 0}.sub{font-size:10px;margin-bottom:8px}table{width:100%;border-collapse:collapse;font-size:11px}th,td{border-bottom:1px dashed #000;padding:6px 2px;text-align:left;vertical-align:top}.r{text-align:right;font-weight:700}.total{font-size:17px;font-weight:900;margin:12px 0}.line{border-top:1px solid #000;margin-top:38px;padding-top:5px;text-align:center;font-size:11px;font-weight:700}small{font-size:9px}</style></head><body><div class="center"><b>PERUM BULOG</b><div>Gudang Sunter Timur I & II</div><div class="title">${title}</div><div class="sub">${escapeHtml(displayGroup)}<br/>Tanggal: ${escapeHtml(day.date)}</div></div><table><thead><tr><th>No</th><th>Komoditi</th><th class="r">Biaya</th></tr></thead><tbody>${rows || '<tr><td colspan="3">Tidak ada biaya</td></tr>'}</tbody></table><div class="total">TOTAL: Rp ${escapeHtml(formatNum(totalAmount))}</div><div class="line">Petugas Gudang</div><div class="line">Penerima ${recipient === 'BURUH' ? 'Buruh' : 'UH Gudang'}</div><script>window.onload=()=>window.print()</script></body></html>`);
    w.document.close();
  };

  const exportDateRange = async () => {
    if (exporting) return;
    if (!exportStartDate || !exportEndDate) return toast.error('Pilih tanggal awal dan tanggal akhir');
    if (exportEndDate < exportStartDate) return toast.error('Tanggal akhir tidak boleh lebih kecil dari tanggal awal');
    setExporting(true);
    try {
      const params = new URLSearchParams({ startDate: exportStartDate, endDate: exportEndDate });
      await downloadApiFile(`/export/transactions-v2.xlsx?${params.toString()}`, 'riwayat_transaksi.xlsx');
      toast.success(`File Excel riwayat ${exportStartDate} s.d. ${exportEndDate} berhasil diunduh`);
    } catch (e) {
      toast.error(apiError(e));
    } finally {
      setExporting(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="label-mono mb-2">Audit Trail</div>
          <h1 className="font-display text-4xl font-bold">Riwayat Transaksi Stok</h1>
        </div>
        <div className="flex flex-wrap gap-3">
          <div className="card-surface px-5 py-3"><div className="label-mono text-[9px] mb-1">Masuk Aktif</div><div className="font-mono text-2xl font-bold text-[#22c55e]">{summary ? '+' + formatNum(summary.totalIn) : '—'}</div></div>
          <div className="card-surface px-5 py-3"><div className="label-mono text-[9px] mb-1">Total Keluar</div><div className="font-mono text-2xl font-bold text-[#ef4444]">{summary ? formatNum(summary.totalOut) : '—'}</div></div>
          <div className="card-surface px-5 py-3"><div className="label-mono text-[9px] mb-1">Koreksi Audit</div><div className="font-mono text-2xl font-bold text-[#f59e0b]">{summary ? formatNum(summary.totalCorrections) : '—'}</div></div>
        </div>
      </div>

      <div className="card-surface p-6">
        <div className="flex flex-wrap gap-3 mb-4">
          <div className="relative flex-1 min-w-[240px]"><Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-[#6b7688]" /><input data-testid="riwayat-search-input" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Cari No. Ref/PO, produk, SKU, pihak terkait, alasan koreksi..." className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg pl-9 pr-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" /></div>
          <select data-testid="riwayat-type-filter" value={type} onChange={(e) => setType(e.target.value)} className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none"><option value="SEMUA">SEMUA TIPE</option><option value="MASUK">PENERIMAAN (MASUK)</option><option value="KELUAR">PENGELUARAN (KELUAR)</option><option value="PENYESUAIAN">PENYESUAIAN</option><option value="KOREKSI">KOREKSI</option></select>
          <select value={channel} onChange={(e) => setChannel(e.target.value)} className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none"><option value="SEMUA">Semua Saluran</option><option value="PSO">PSO</option><option value="KOM">KOM</option></select>
          <select data-testid="riwayat-kondisi-filter" value={kondisi} onChange={(e) => setKondisi(e.target.value)} className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none"><option value="SEMUA">SEMUA KONDISI</option><option value="BAIK">BAIK</option><option value="RUSAK">RUSAK</option><option value="DOKUMEN">DOKUMEN</option></select>
          {canViewCosts && <button disabled={Boolean(reportBusy)} onClick={() => { setType('MASUK'); openCostReport('unloading'); }} className="inline-flex items-center gap-2 text-sm font-medium px-4 py-2.5 rounded-lg border border-[#8a5a16] text-[#fbbf24] hover:bg-[#f59e0b]/10"><DollarSign size={15} /> {reportBusy === 'unloading' ? 'Memuat rekap…' : 'Rekap Biaya Bongkar'}</button>}
          {canViewCosts && <button disabled={Boolean(reportBusy)} onClick={() => { setType('KELUAR'); openCostReport('loading'); }} className="inline-flex items-center gap-2 text-sm font-medium px-4 py-2.5 rounded-lg border border-[#2563eb] text-[#93c5fd] hover:bg-[#2563eb]/10"><DollarSign size={15} /> {reportBusy === 'loading' ? 'Memuat rekap…' : 'Rekap Biaya Muat'}</button>}
          <div className="flex flex-wrap items-end gap-2 rounded-lg border border-[#242f3d] bg-[#0b0f17] p-2">
            <div>
              <label className="text-[9px] text-[#8b93a1] block mb-1">Dari Tanggal</label>
              <input type="date" value={exportStartDate} onChange={(e) => setExportStartDate(e.target.value)} className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-2.5 py-2 text-xs outline-none focus:border-[#2563eb]" />
            </div>
            <div>
              <label className="text-[9px] text-[#8b93a1] block mb-1">Sampai Tanggal</label>
              <input type="date" value={exportEndDate} min={exportStartDate || undefined} onChange={(e) => setExportEndDate(e.target.value)} className="bg-[#0b0f17] border border-[#242f3d] rounded-lg px-2.5 py-2 text-xs outline-none focus:border-[#2563eb]" />
            </div>
            <button onClick={exportDateRange} disabled={exporting || !exportStartDate || !exportEndDate} className="inline-flex items-center gap-2 text-sm font-medium px-4 py-2.5 rounded-lg border border-[#242f3d] hover:bg-[#141a24] disabled:opacity-60 disabled:cursor-wait"><Download size={15} /> {exporting ? 'Menyiapkan…' : 'Unduh Excel'}</button>
          </div>
        </div>
        

        <div className="overflow-x-auto">
          <table className="w-full text-sm tbl">
            <thead><tr className="text-left border-b border-[#1a222e]">{['Waktu', 'No. Referensi', 'Saluran', 'Rangkaian Dokumen', 'No. PO', 'Antrian', 'Tipe', 'Kondisi', 'Produk', 'Perubahan', 'Kadaluarsa', 'Pihak Terkait', 'Dicatat Oleh', 'Bukti Timbang'].map((h) => <th key={h} className="py-2.5 pr-4 font-semibold whitespace-nowrap">{h}</th>)}</tr></thead>
            <tbody>
              {pageData.status !== 'ready' ? <tr><td colSpan={14} className="py-8 text-center">{pageData.status === 'error' ? <button className="underline" onClick={pageData.reload}>Gagal memuat riwayat. Coba lagi.</button> : 'Memuat riwayat…'}</td></tr> : paginatedTransactions.length === 0 ? <tr><td colSpan={14} className="py-8 text-center text-[#6b7688]">Belum ada transaksi yang sesuai filter.</td></tr> : paginatedTransactions.map((t, rowIndex) => {
                const auditChannel = transactionChannel(t);
                const badge = typeBadge(t.type);
                return (
                  <tr key={t.id} className={`tbl-row border-b border-[#131a24] ${t.voided ? 'opacity-55' : ''}`}>
                    <td className="py-3 pr-4 whitespace-nowrap text-[#8b93a1]">{formatDate(t.time)}</td>
                    <td className="py-3 pr-4 font-mono text-xs"><div>{t.ref || '—'}</div>{t.voided && <span className="inline-block mt-1 text-[9px] px-1.5 py-0.5 rounded bg-[#7f1d1d]/30 text-[#fca5a5]">DIBATALKAN</span>}</td>
                    <td className="py-3 pr-4">{auditChannel ? <span className={`text-[10px] font-mono px-2 py-0.5 rounded ${auditChannel === 'PSO' ? 'bg-[#2563eb]/15 text-[#60a5fa]' : 'bg-[#a855f7]/15 text-[#c084fc]'}`}>{auditChannel}</span> : <span className="text-[#6b7688]">—</span>}</td>
                    <td className="py-3 pr-4 font-mono text-xs whitespace-nowrap"><span className="text-[#93c5fd]">{t.document_type || '—'}</span>{t.parent_document && <span className="text-[#6b7688]"> ← {t.parent_document}</span>}</td>
                    <td className="py-3 pr-4 font-mono text-xs text-[#60a5fa]">{t.po_no || '—'}</td>
                    <td className="py-3 pr-4 font-mono text-xs">{t.antrian || '—'}</td>
                    <td className="py-3 pr-4"><span className="text-[10px] font-mono px-2 py-0.5 rounded" style={badge}>{t.type}</span></td>
                    <td className="py-3 pr-4"><span className="text-[10px] font-mono px-2 py-0.5 rounded bg-[#1a222e] text-[#8b93a1]">{t.kondisi || '—'}</span></td>
                    <td className="py-3 pr-4"><div className="font-medium">{t.product}</div><div className="label-mono text-[10px]">{t.sku}</div>{t.correction_reason && <div className="mt-1 text-[10px] text-[#f59e0b] max-w-[240px]">Alasan: {t.correction_reason}</div>}</td>
                    <td className={`py-3 pr-4 font-mono font-semibold ${Number(t.change || 0) > 0 ? 'text-[#22c55e]' : Number(t.change || 0) < 0 ? 'text-[#ef4444]' : 'text-[#8b93a1]'}`}><div>{Number(t.change || 0) > 0 ? '+' : ''}{formatNum(Number(t.change || 0))} {t.unit || ''}</div>{(packagingText(Math.abs(Number(t.change || 0)), t, formatNum) || Number(t.weight || 0) > 0) && <div className="mt-1 text-[10px] font-sans font-normal text-[#8b93a1]">{packagingText(Math.abs(Number(t.change || 0)), t, formatNum)}{packagingText(Math.abs(Number(t.change || 0)), t, formatNum) && Number(t.weight || 0) > 0 ? ' · ' : ''}{Number(t.weight || 0) > 0 ? `${formatNum(Math.abs(Number(t.total_weight || totalWeight(Math.abs(Number(t.change || 0)), t))))} kg` : ''}</div>}</td>
                    <td className="py-3 pr-4 font-mono text-xs whitespace-nowrap">{t.exp || '—'}</td>
                    <td className="py-3 pr-4 text-[#c7d0dc]">{t.penerima || '—'}</td>
                    <td className="py-3 pr-4 text-[#8b93a1] text-xs">{t.operator || '—'}</td>
                    <td className="py-3 pr-4 whitespace-nowrap">
                      {t.type === 'MASUK' && t.weighing_form && t.operation_id && paginatedTransactions.findIndex((row) => row.operation_id === t.operation_id) === rowIndex
                        ? <button type="button" onClick={() => printInboundWeighing(t)} className="inline-flex items-center gap-1.5 text-[11px] font-semibold px-2.5 py-1.5 rounded-lg border border-[#294263] text-[#93c5fd] hover:bg-[#2563eb]/10"><Printer size={12} /> Cetak Ulang</button>
                        : <span className="text-[#4b5563]">—</span>}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <PaginationControls page={page} totalItems={pageData.total} pageSize={pageSize} onChange={setPage} label="transaksi" />
      </div>

      {loadingOpen && createPortal(
        <div className="fixed inset-0 z-[120] flex items-center justify-center bg-black/75 p-4 sm:p-6 overflow-y-auto">
          <div className="card-surface w-full max-w-6xl p-6 fade-up max-h-[calc(100dvh-3rem)] overflow-y-auto">
            <div className="flex flex-wrap items-start justify-between gap-3 mb-5">
              <div>
                <div className="label-mono text-[10px] text-[#93c5fd]">History Pengeluaran</div>
                <h2 className="font-display text-xl font-bold mt-1">Rekap Biaya Muat</h2>
              </div>
              <div className="flex items-start gap-3">
                <div className="text-right"><div className="text-[10px] text-[#8b93a1]">Total tercatat</div><div className="font-mono font-bold text-[#93c5fd]">{formatRp(loadingGrandTotal)}</div></div>
                <button onClick={() => setLoadingOpen(false)} className="text-[#8b93a1] hover:text-white"><X size={20} /></button>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-4">
              <div className={`rounded-lg border p-3 ${loadingLaborUnpaid > 0 ? 'border-[#7f1d1d] bg-[#7f1d1d]/10' : 'border-[#166534] bg-[#14532d]/10'}`}>
                <div className="text-[10px] text-[#8b93a1]">Akumulasi Buruh belum dibayar</div>
                <div className={`font-mono font-bold mt-1 ${loadingLaborUnpaid > 0 ? 'text-[#f87171]' : 'text-[#4ade80]'}`}>{formatRp(loadingLaborUnpaid)}</div>
              </div>
              <div className={`rounded-lg border p-3 ${loadingDailyUnpaid > 0 ? 'border-[#7f1d1d] bg-[#7f1d1d]/10' : 'border-[#166534] bg-[#14532d]/10'}`}>
                <div className="text-[10px] text-[#8b93a1]">Akumulasi Harian / UH belum dibayar</div>
                <div className={`font-mono font-bold mt-1 ${loadingDailyUnpaid > 0 ? 'text-[#f87171]' : 'text-[#4ade80]'}`}>{formatRp(loadingDailyUnpaid)}</div>
              </div>
            </div>

            <div className="space-y-4">
              {loadingDays.length === 0 ? <div className="rounded-lg border border-[#242f3d] p-6 text-center text-sm text-[#6b7688]">Belum ada pemuatan selesai dengan biaya muat.</div> : loadingDays.map((day) => (
                <div key={day.date} className="rounded-xl border border-[#2b3545] bg-[#0b0f17] p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3 mb-3">
                    <div>
                      <div className="font-semibold">{day.date}</div>
                      <div className="text-xs text-[#8b93a1] mt-1">Buruh {formatRp(day.totals.labor)} · UH {formatRp(day.totals.daily)} · Gudang {formatRp(day.totals.warehouse)} · Total <b className="text-[#93c5fd]">{formatRp(day.totals.total)}</b></div>
                    </div>
                    <div className="text-xs text-right">
                      <div>Tagihan pengambil <b className="text-[#fbbf24]">{formatRp(day.totals.chargeable)}</b></div>
                      <div className="mt-1">Diterima <b className="text-[#4ade80]">{formatRp(day.totals.collected)}</b> · Belum dibayar <b className="text-[#f87171]">{formatRp(day.totals.outstanding)}</b></div>
                    </div>
                  </div>

                  <div className="space-y-3">
                    <div>
                      <div className="text-xs font-semibold text-[#93c5fd] mb-2">Grup Buruh / Mandor Pemuatan</div>
                      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
                        {['GRUP 1 - GBB 17-20', 'GRUP 2 - MP1/21-24', 'GRUP 3 - RTR'].map((group) => {
                          const values = day.groups[group];
                          if (!values || Number(values.labor || 0) <= 0) return null;
                          return (
                            <div key={`buruh-${group}`} className="rounded-lg border border-[#202a38] p-3">
                              <div className="font-semibold text-sm">{group}</div>
                              <div className="mt-2 text-xs"><span className="text-[#8b93a1]">Upah Buruh</span><div className="font-mono font-bold mt-1">{formatRp(values.labor)}</div></div>
                              <div className="grid grid-cols-1 gap-2 mt-3">{renderSettlementCard('loading', day, 'BURUH', values.labor, group)}</div>
                              <button onClick={() => printLoadingDay(day, group, 'BURUH', group)} className="mt-3 inline-flex items-center gap-1 text-xs px-2.5 py-1.5 rounded-lg border border-[#294263] text-[#93c5fd]"><Printer size={12} /> Buruh 80mm</button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                    <div>
                      <div className="text-xs font-semibold text-[#c4b5fd] mb-2">Grup Uang Harian Pemuatan</div>
                      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
                        {['GRUP 1 - GBB 17-20', 'GRUP 2 - MP1/21-24', 'GRUP 3 - RTR'].map((group) => {
                          const values = day.groups[group];
                          if (!values || Number(values.daily || 0) <= 0) return null;
                          const uhGroup = loadingUhLabel(group);
                          return (
                            <div key={`uh-${group}`} className="rounded-lg border border-[#3b2f5f] p-3">
                              <div className="font-semibold text-sm">{uhGroup}</div>
                              <div className="mt-2 text-xs"><span className="text-[#8b93a1]">Uang Harian</span><div className="font-mono font-bold mt-1">{formatRp(values.daily)}</div></div>
                              <div className="grid grid-cols-1 gap-2 mt-3">{renderSettlementCard('loading', day, 'HARIAN', values.daily, group)}</div>
                              <button onClick={() => printLoadingDay(day, group, 'HARIAN', uhGroup)} className="mt-3 inline-flex items-center gap-1 text-xs px-2.5 py-1.5 rounded-lg border border-[#5b4a82] text-[#c4b5fd]"><Printer size={12} /> UH 80mm</button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  </div>

                  <div className="overflow-x-auto mt-4">
                    <table className="w-full text-xs">
                      <thead><tr className="text-left border-b border-[#242f3d]"><th className="py-2 pr-3">Dokumen / Bon</th><th className="py-2 pr-3">Produk</th><th className="py-2 pr-3">Tumpukan</th><th className="py-2 pr-3">Mandor/Buruh</th><th className="py-2 pr-3">Grup UH</th><th className="py-2 pr-3">Pengambil</th><th className="py-2 pr-3">Status Tagihan</th><th className="py-2 text-right">Biaya</th></tr></thead>
                      <tbody>{day.items.map((item) => {
                        const latestPayment = item.payments?.length ? item.payments[item.payments.length - 1] : null;
                        return <tr key={item.id} className="border-b border-[#171e29]"><td className="py-2 pr-3 font-mono"><div>{item.documentNo || '—'}</div><div className="text-[10px] text-[#6b7688]">{item.bonNo || item.antrian || '—'}{item.suratJalanNo ? ` · ${item.suratJalanNo}` : ''}</div></td><td className="py-2 pr-3"><div className="font-medium">{item.product}</div><div className="text-[10px] text-[#6b7688]">{formatNum(item.qty)} {item.unit}{item.fee?.holiday ? ' · Hari Libur' : ''}</div><div className={`text-[10px] mt-1 ${item.fee?.workStatus === 'LEMBUR_PENUH' ? 'text-[#f87171]' : item.fee?.workStatus === 'LEMBUR_PARSIAL' ? 'text-[#fbbf24]' : 'text-[#4ade80]'}`}>{(item.fee?.workStatus || 'NORMAL').replaceAll('_', ' ')} · Normal {formatNum(item.fee?.regularQty ?? item.qty)} {item.unit} · Lembur {formatNum(item.fee?.overtimeQty ?? 0)} {item.unit}</div>{(item.work?.startedAt || item.work?.completedAt) && <div className="text-[10px] text-[#8b93a1] mt-1">Mulai {formatDate(item.work?.startedAt)} · Selesai {formatDate(item.work?.completedAt)}</div>}{item.fee?.breakdown && <div className="text-[10px] text-[#8b93a1] mt-1">Dasar {formatRp(item.fee.baseTotal || 0)} · Lembur {formatRp(item.fee.overtimeTotal || 0)} · Libur {formatRp(item.fee.holidayTotal || 0)} · Libur+Lembur {formatRp(item.fee.holidayOvertimeTotal || 0)}</div>}</td><td className="py-2 pr-3 font-mono">{item.stackCode || '—'}</td><td className="py-2 pr-3">{item.crewGroup}</td><td className="py-2 pr-3">{loadingUhLabel(item.crewGroup)}</td><td className="py-2 pr-3">{item.pengambil || '—'}</td><td className="py-2 pr-3"><span className={item.paymentStatus === 'LUNAS' ? 'text-[#4ade80]' : item.paymentStatus === 'SEBAGIAN' ? 'text-[#fbbf24]' : item.paymentStatus === 'TIDAK_DITAGIH' ? 'text-[#8b93a1]' : 'text-[#f87171]'}>{item.paymentStatus === 'LUNAS' ? 'Sudah dibayar' : item.paymentStatus === 'SEBAGIAN' ? 'Dibayar sebagian' : item.paymentStatus === 'TIDAK_DITAGIH' ? 'Tidak ditagihkan' : 'Belum dibayar'}</span>{item.outstanding > 0 && <div className="font-mono text-[10px] mt-1">{formatRp(item.outstanding)}</div>}{item.isFirstLoadItem && latestPayment && <div className="text-[10px] text-[#8b93a1] mt-1">Terakhir {formatDate(latestPayment.time)} · {latestPayment.method}{latestPayment.payer ? ` · ${latestPayment.payer}` : ''}</div>}{canWrite && item.isFirstLoadItem && item.outstanding > 0 && item.paymentStatus !== 'TIDAK_DITAGIH' && <button type="button" onClick={() => setFeePayment({ loadId: item.loadId, max: item.outstanding, amount: String(item.outstanding), method: 'TUNAI', payer: item.pengambil || '', note: '' })} className="mt-2 inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-[#2563eb] text-[#93c5fd] hover:bg-[#2563eb]/10"><CreditCard size={12} /> Catat pembayaran</button>}</td><td className="py-2 text-right font-mono"><div>{formatRp(item.fee?.total || 0)}</div>{item.fee?.breakdown && <div className="mt-1 text-[10px] text-[#8b93a1] font-sans">Buruh {formatRp(item.fee?.labor || 0)} · UH {formatRp(item.fee?.daily || 0)} · Gudang {formatRp(item.fee?.warehouse || 0)}</div>}</td></tr>;
                      })}</tbody>
                    </table>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>,
        document.body
      )}

      {unloadingOpen && createPortal(
        <div className="fixed inset-0 z-[120] flex items-center justify-center bg-black/75 p-4 sm:p-6 overflow-y-auto">
          <div className="card-surface w-full max-w-5xl p-6 fade-up max-h-[calc(100dvh-3rem)] overflow-y-auto">
            <div className="flex flex-wrap items-start justify-between gap-3 mb-5">
              <div>
                <div className="label-mono text-[10px] text-[#fbbf24]">History Penerimaan</div>
                <h2 className="font-display text-xl font-bold mt-1">Rekap Biaya Bongkar</h2>
              </div>
              <div className="flex items-start gap-3">
                <div className="text-right"><div className="text-[10px] text-[#8b93a1]">Total tercatat</div><div className="font-mono font-bold text-[#fbbf24]">{formatRp(unloadingGrandTotal)}</div></div>
                <button onClick={() => setUnloadingOpen(false)} className="text-[#8b93a1] hover:text-white"><X size={20} /></button>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-4">
              <div className={`rounded-lg border p-3 ${unloadingLaborUnpaid > 0 ? 'border-[#7f1d1d] bg-[#7f1d1d]/10' : 'border-[#166534] bg-[#14532d]/10'}`}>
                <div className="text-[10px] text-[#8b93a1]">Akumulasi Buruh belum dibayar</div>
                <div className={`font-mono font-bold mt-1 ${unloadingLaborUnpaid > 0 ? 'text-[#f87171]' : 'text-[#4ade80]'}`}>{formatRp(unloadingLaborUnpaid)}</div>
              </div>
              <div className={`rounded-lg border p-3 ${unloadingDailyUnpaid > 0 ? 'border-[#7f1d1d] bg-[#7f1d1d]/10' : 'border-[#166534] bg-[#14532d]/10'}`}>
                <div className="text-[10px] text-[#8b93a1]">Akumulasi Harian / UH belum dibayar</div>
                <div className={`font-mono font-bold mt-1 ${unloadingDailyUnpaid > 0 ? 'text-[#f87171]' : 'text-[#4ade80]'}`}>{formatRp(unloadingDailyUnpaid)}</div>
              </div>
            </div>

            <div className="space-y-4">
              {unloadingDays.length === 0 ? <div className="rounded-lg border border-[#242f3d] p-6 text-center text-sm text-[#6b7688]">Belum ada penerimaan dengan biaya bongkar.</div> : unloadingDays.map((day) => (
                <div key={day.date} className="rounded-xl border border-[#2b3545] bg-[#0b0f17] p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3 mb-3">
                    <div>
                      <div className="font-semibold">{day.date}</div>
                      <div className="text-xs text-[#8b93a1] mt-1">Buruh {formatRp(day.totals.labor)} · UH {formatRp(day.totals.daily)} · Gudang {formatRp(day.totals.warehouse)} · Total <b className="text-[#fbbf24]">{formatRp(day.totals.total)}</b></div>
                    </div>
                    {Number(day.totals.chargeable || 0) > 0 && <div className="text-xs rounded-lg border border-[#8a5a16] px-3 py-2 text-[#fbbf24]">Tagihan Pengirim {formatRp(day.totals.chargeable)}</div>}
                  </div>

                  <div className="space-y-3">
                    <div>
                      <div className="text-xs font-semibold text-[#fbbf24] mb-2">Grup Buruh / Mandor Bongkar</div>
                      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                        {['MANDOR 1 - GBB 17-20', 'MANDOR 2 - MP1/GBB 21-24'].map((group) => {
                          const values = day.groups[group];
                          if (!values || Number(values.labor || 0) <= 0) return null;
                          return (
                            <div key={`buruh-${group}`} className="rounded-lg border border-[#202a38] p-3">
                              <div className="font-semibold text-sm">{group}</div>
                              <div className="mt-2 text-xs"><span className="text-[#8b93a1]">Upah Buruh Bongkar</span><div className="font-mono font-bold mt-1">{formatRp(values.labor)}</div></div>
                              <div className="grid grid-cols-1 gap-2 mt-3">{renderSettlementCard('unloading', day, 'BURUH', values.labor, group)}</div>
                              <button onClick={() => printUnloadingDay(day, group, 'BURUH', group)} className="mt-3 inline-flex items-center gap-1 text-xs px-2.5 py-1.5 rounded-lg border border-[#294263] text-[#93c5fd]"><Printer size={12} /> Buruh 80mm</button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                    <div>
                      <div className="text-xs font-semibold text-[#c4b5fd] mb-2">Grup Uang Harian Bongkar</div>
                      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                        {['MANDOR 1 - GBB 17-20', 'MANDOR 2 - MP1/GBB 21-24'].map((group) => {
                          const values = day.groups[group];
                          if (!values || Number(values.daily || 0) <= 0) return null;
                          const uhGroup = unloadingUhLabel(group);
                          return (
                            <div key={`uh-${group}`} className="rounded-lg border border-[#3b2f5f] p-3">
                              <div className="font-semibold text-sm">{uhGroup}</div>
                              <div className="mt-2 text-xs"><span className="text-[#8b93a1]">Uang Harian Bongkar</span><div className="font-mono font-bold mt-1">{formatRp(values.daily)}</div></div>
                              <div className="grid grid-cols-1 gap-2 mt-3">{renderSettlementCard('unloading', day, 'HARIAN', values.daily, group)}</div>
                              <button onClick={() => printUnloadingDay(day, group, 'HARIAN', uhGroup)} className="mt-3 inline-flex items-center gap-1 text-xs px-2.5 py-1.5 rounded-lg border border-[#5b4a82] text-[#c4b5fd]"><Printer size={12} /> UH 80mm</button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  </div>

                  <div className="overflow-x-auto mt-4">
                    <table className="w-full text-xs">
                      <thead><tr className="text-left border-b border-[#242f3d]"><th className="py-2 pr-3">No. Ref / PO</th><th className="py-2 pr-3">Produk</th><th className="py-2 pr-3">Mandor/Buruh</th><th className="py-2 pr-3">Grup UH</th><th className="py-2 pr-3">Kuantitas</th><th className="py-2 pr-3">Bukti Timbang</th><th className="py-2 text-right">Biaya</th></tr></thead>
                      <tbody>{day.items.map((item, itemIndex) => { const basisQty = Number(item.unloading_cost_basis_qty || 0) || Number(item.unloading_cost?.regularQty || 0) + Number(item.unloading_cost?.overtimeQty || 0) || Math.abs(Number(item.change || 0)); const firstForOperation = item.operation_id && day.items.findIndex((row) => row.operation_id === item.operation_id) === itemIndex; return <tr key={item.id} className="border-b border-[#171e29]"><td className="py-2 pr-3 font-mono">{item.po_no || item.ref || '—'}</td><td className="py-2 pr-3"><div className="font-medium">{item.product}</div><div className={`text-[10px] ${item.unloading_cost?.workStatus === 'LEMBUR_PENUH' ? 'text-[#f87171]' : item.unloading_cost?.workStatus === 'LEMBUR_PARSIAL' ? 'text-[#fbbf24]' : 'text-[#4ade80]'}`}>{(item.unloading_cost?.workStatus || 'NORMAL').replaceAll('_', ' ')}{item.unloading_cost?.holiday ? ' · Hari Libur' : ''}</div><div className="text-[10px] text-[#6b7688] mt-1">Normal {formatNum(item.unloading_cost?.regularQty ?? basisQty)} {item.unit || ''} · Lembur {formatNum(item.unloading_cost?.overtimeQty ?? 0)} {item.unit || ''}</div>{(item.unloading_cost?.startedAt || item.unloading_work?.startedAt) && <div className="text-[10px] text-[#8b93a1] mt-1">Mulai {formatDate(item.unloading_cost?.startedAt || item.unloading_work?.startedAt)} · Selesai {formatDate(item.unloading_cost?.completedAt || item.unloading_work?.completedAt)}</div>}{item.unloading_cost?.breakdown && <div className="text-[10px] text-[#8b93a1] mt-1">Dasar {formatRp(item.unloading_cost?.baseTotal || 0)} · Lembur {formatRp(item.unloading_cost?.overtimeTotal || 0)} · Libur {formatRp(item.unloading_cost?.holidayTotal || 0)} · Libur+Lembur {formatRp(item.unloading_cost?.holidayOvertimeTotal || 0)}</div>}</td><td className="py-2 pr-3">{item.unloading_group}</td><td className="py-2 pr-3">{unloadingUhLabel(item.unloading_group)}</td><td className="py-2 pr-3 font-mono"><div>{formatNum(basisQty)} {item.unloading_cost_basis_unit || item.unit || ''}</div>{basisQty !== Math.abs(Number(item.change || 0)) && <div className="text-[10px] text-[#8b93a1]">Baris stok: {formatNum(Math.abs(Number(item.change || 0)))} {item.unit || ''}</div>}</td><td className="py-2 pr-3">{firstForOperation && item.weighing_form ? <button type="button" onClick={() => printInboundWeighing(item)} className="inline-flex items-center gap-1 text-[10px] px-2.5 py-1.5 rounded-lg border border-[#294263] text-[#93c5fd]"><Printer size={12} /> Cetak Ulang</button> : <span className="text-[#4b5563]">—</span>}</td><td className="py-2 text-right font-mono"><div>{formatRp(item.unloading_cost?.total || 0)}</div>{item.unloading_cost?.breakdown && <div className="mt-1 text-[10px] text-[#8b93a1] font-sans">Buruh {formatRp(item.unloading_cost?.labor || 0)} · UH {formatRp(item.unloading_cost?.daily || 0)} · Gudang {formatRp(item.unloading_cost?.warehouse || 0)}</div>}</td></tr>; })}</tbody>
                    </table>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>,
        document.body
      )}

      {feePayment && createPortal(
        <div className="fixed inset-0 z-[150] flex items-center justify-center bg-black/80 p-4">
          <div className="card-surface w-full max-w-md p-5">
            <div className="flex items-center justify-between mb-4"><h3 className="font-display text-lg font-bold">Catat Pembayaran Biaya Muat</h3><button onClick={() => setFeePayment(null)} disabled={savingPayment} className="text-[#8b93a1] hover:text-white"><X size={18} /></button></div>
            <div className="rounded-lg border border-[#242f3d] p-3 mb-4 text-xs"><span className="text-[#8b93a1]">Sisa tagihan:</span> <b className="font-mono text-[#fbbf24]">{formatRp(feePayment.max)}</b></div>
            <div className="space-y-3">
              <div><label className="text-xs text-[#8b93a1] block mb-1">Nominal pembayaran</label><input type="number" min="0" max={feePayment.max} value={feePayment.amount} onChange={(e) => setFeePayment((prev) => ({ ...prev, amount: e.target.value }))} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" /></div>
              <div><label className="text-xs text-[#8b93a1] block mb-1">Metode</label><select value={feePayment.method} onChange={(e) => setFeePayment((prev) => ({ ...prev, method: e.target.value }))} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none"><option value="TUNAI">Tunai</option><option value="TRANSFER">Transfer</option><option value="PIUTANG">Piutang</option></select></div>
              <div><label className="text-xs text-[#8b93a1] block mb-1">Pembayar</label><input value={feePayment.payer} onChange={(e) => setFeePayment((prev) => ({ ...prev, payer: e.target.value }))} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" /></div>
              <div><label className="text-xs text-[#8b93a1] block mb-1">Catatan</label><textarea rows={2} value={feePayment.note} onChange={(e) => setFeePayment((prev) => ({ ...prev, note: e.target.value }))} className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" /></div>
            </div>
            <div className="flex justify-end gap-2 mt-5"><button onClick={() => setFeePayment(null)} disabled={savingPayment} className="px-4 py-2 rounded-lg border border-[#242f3d] text-sm">Batal</button><button onClick={saveFeePayment} disabled={savingPayment} className="btn-primary px-4 py-2 rounded-lg text-sm font-semibold">{savingPayment ? 'Menyimpan…' : 'Simpan pembayaran'}</button></div>
          </div>
        </div>,
        document.body
      )}

      {settlementModal && createPortal(
        <div className="fixed inset-0 z-[150] flex items-center justify-center bg-black/80 p-4">
          <div className="card-surface w-full max-w-md p-5">
            <div className="flex items-center justify-between mb-4"><h3 className="font-display text-lg font-bold">Tandai Pembayaran {settlementModal.label}</h3><button onClick={() => setSettlementModal(null)} disabled={savingPayment} className="text-[#8b93a1] hover:text-white"><X size={18} /></button></div>
            <div className="rounded-lg border border-[#242f3d] p-3 mb-4 text-xs"><div>Tanggal <b>{settlementModal.date}</b></div><div className="mt-1">Grup <b>{settlementModal.group || 'Semua Grup'}</b></div><div className="mt-1">Sisa belum dibayar <b className="font-mono text-[#f87171]">{formatRp(settlementModal.outstanding)}</b></div><div className="mt-1 text-[#8b93a1]">Setelah disimpan, status tanggal ini tercatat sebagai sudah dibayar. Jika kemudian ada biaya tambahan pada tanggal yang sama, sisa tambahan akan muncul lagi sebagai tunggakan.</div></div>
            <div><label className="text-xs text-[#8b93a1] block mb-1">Catatan pembayaran (opsional)</label><textarea rows={3} value={settlementModal.note} onChange={(e) => setSettlementModal((prev) => ({ ...prev, note: e.target.value }))} placeholder="Contoh: Dibayar transfer / diterima koordinator buruh" className="w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]" /></div>
            <div className="flex justify-end gap-2 mt-5"><button onClick={() => setSettlementModal(null)} disabled={savingPayment} className="px-4 py-2 rounded-lg border border-[#242f3d] text-sm">Batal</button><button onClick={saveSettlement} disabled={savingPayment} className="btn-primary px-4 py-2 rounded-lg text-sm font-semibold">{savingPayment ? 'Menyimpan…' : 'Tandai sudah dibayar'}</button></div>
          </div>
        </div>,
        document.body
      )}
    </div>
  );
};

export default Riwayat;
