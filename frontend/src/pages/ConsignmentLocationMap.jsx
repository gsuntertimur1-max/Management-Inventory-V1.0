import React, { useEffect, useMemo, useState } from 'react';
import { Boxes, Download, FileText, MapPin, PackageSearch, Pencil, Plus, Save, Trash2, Warehouse, X } from 'lucide-react';
import { toast } from 'sonner';
import { useData } from '../context/DataContext';
import { formatNum } from '../mock';
import api, { apiError, downloadApiFile } from '../lib/api';
import { hasPermission } from '../lib/permissions';
import StackViewLinkButton from '../components/StackViewLinkButton';
import StackQrDownload from '../components/StackQrDownload';
import { consignmentStackCodes, defaultConsignmentStack } from '../lib/consignmentLocations';

const inputCls = 'w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm outline-none focus:border-[#2563eb]';

const primaryFromLayout = (layout) => {
  if (!layout) return 0;
  if (layout.primaryQty !== undefined && layout.primaryQty !== null) return Number(layout.primaryQty || 0);
  const secondaryCount = (layout.arrangements || []).reduce(
    (sum, row) => sum + Number(row.hamparan || 0) * Number(row.kaki || 0) * Number(row.height || 0),
    0,
  ) + Number(layout.extraSecondary || 0);
  return secondaryCount * Number(layout.secondaryQty || 0) + Number(layout.extraPrimary || 0);
};

const arrangementText = (layout, secondary, secondaryQty) => {
  if (!layout) return 'Perkalian belum dicatat';
  if (layout.arrangementAdjusted) return `Perlu dihitung ulang · saldo tumpukan ${formatNum(primaryFromLayout(layout))} primer`;
  const rows = layout.arrangements || [];
  const secondaryCount = rows.reduce((sum, row) => sum + Number(row.hamparan || 0) * Number(row.kaki || 0) * Number(row.height || 0), 0) + Number(layout.extraSecondary || 0);
  const primary = secondaryCount * Number(layout.secondaryQty ?? secondaryQty ?? 0) + Number(layout.extraPrimary || 0);
  const detail = rows.map((row) => `${row.hamparan}×${row.kaki}×${row.height}`).join(' + ');
  return `${detail || '0'}${Number(layout.extraSecondary || 0) ? ` + ${formatNum(layout.extraSecondary)} ${layout.secondary || secondary || 'sekunder'}` : ''}${Number(layout.extraPrimary || 0) ? ` + ${formatNum(layout.extraPrimary)} primer` : ''} = ${formatNum(primary)} primer`;
};

const emptyForm = (destination) => ({
  productId: '',
  stackCode: defaultConsignmentStack(destination),
  arrangements: [{ hamparan: '', kaki: '', height: '' }],
  extraSecondary: '',
  extraPrimary: '',
  note: '',
  editingId: '',
});

const ConsignmentLocationMap = ({ destination }) => {
  const {
    user,
    consignmentStock,
    consignmentLayouts,
    saveConsignmentLayout,
    deleteConsignmentLayout,
  } = useData();
  const prefix = destination === 'Gudang Bazar' ? 'BAZAR' : 'ECOM';
  const stackCodeOptions = consignmentStackCodes(destination);
  const permission = destination === 'Gudang Bazar' ? 'bazarOps' : 'ecomOps';
  const canEdit = hasPermission(user?.role, permission);
  const [form, setForm] = useState(() => emptyForm(destination));
  const [saving, setSaving] = useState(false);
  const [printing, setPrinting] = useState('');

  const rows = useMemo(
    () => (consignmentStock || []).filter((item) => item.destination === destination).sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'id')),
    [consignmentStock, destination],
  );
  const layouts = useMemo(
    () => (consignmentLayouts || [])
      .filter((item) => item.destination === destination)
      .map((item) => ({ ...item, stackCode: item.stackCode || defaultConsignmentStack(destination) }))
      .sort((a, b) => String(a.stackCode).localeCompare(String(b.stackCode)) || String(a.productName || '').localeCompare(String(b.productName || ''), 'id')),
    [consignmentLayouts, destination],
  );

  const [sourceStacks, setSourceStacks] = useState({});
  useEffect(() => {
    setSourceStacks({});
    if (!hasPermission(user?.role, 'mainInventory')) return undefined;
    const controller = new AbortController();
    api.get('/outbound-loads/consignment-origins', { params: { destination }, signal: controller.signal })
      .then(({ data }) => { if (!controller.signal.aborted) setSourceStacks(data || {}); })
      .catch(() => {});
    return () => controller.abort();
  }, [destination, user?.role, consignmentStock]);

  const stockByProduct = useMemo(() => Object.fromEntries(rows.map((row) => [row.productId, row])), [rows]);
  const allocatedByProduct = useMemo(() => {
    const result = {};
    layouts.forEach((layout) => {
      result[layout.productId] = Number(result[layout.productId] || 0) + primaryFromLayout(layout);
    });
    return result;
  }, [layouts]);

  const stacks = useMemo(() => {
    const grouped = {};
    layouts.forEach((layout) => {
      grouped[layout.stackCode] = grouped[layout.stackCode] || [];
      grouped[layout.stackCode].push(layout);
    });
    return Object.entries(grouped).sort(([a], [b]) => a.localeCompare(b));
  }, [layouts]);

  const totalPrimary = rows.reduce((sum, row) => sum + Number(row.qty || 0), 0);
  const totalWeight = rows.reduce((sum, row) => sum + Number(row.totalWeight || 0), 0);
  const totalAllocated = layouts.reduce((sum, row) => sum + primaryFromLayout(row), 0);
  const label = destination === 'Gudang Bazar' ? 'BAZAR' : 'E-COMMERCE';

  const resetForm = () => setForm(emptyForm(destination));

  const editLayout = (layout) => {
    setForm({
      productId: layout.productId || '',
      stackCode: layout.stackCode || defaultConsignmentStack(destination),
      arrangements: (layout.arrangements || []).length
        ? layout.arrangements.map((row) => ({ hamparan: row.hamparan, kaki: row.kaki, height: row.height }))
        : [{ hamparan: '', kaki: '', height: '' }],
      extraSecondary: layout.extraSecondary || '',
      extraPrimary: layout.extraPrimary || '',
      note: layout.note || '',
      editingId: layout.id || '',
    });
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  const updateArrangement = (index, key, value) => {
    setForm((prev) => ({
      ...prev,
      arrangements: prev.arrangements.map((row, rowIndex) => rowIndex === index ? { ...row, [key]: value } : row),
    }));
  };

  const save = async () => {
    if (!form.productId) return toast.error('Pilih komoditi yang akan dihitung');
    const stackCode = String(form.stackCode || '').trim().toUpperCase();
    if (!stackCodeOptions.includes(stackCode)) return toast.error('Pilih kode tumpukan fisik yang tersedia');
    const arrangements = form.arrangements
      .map((row) => ({ hamparan: Number(row.hamparan || 0), kaki: Number(row.kaki || 0), height: Number(row.height || 0) }))
      .filter((row) => row.hamparan > 0 && row.kaki > 0 && row.height > 0);
    if (!arrangements.length && Number(form.extraSecondary || 0) <= 0 && Number(form.extraPrimary || 0) <= 0) {
      return toast.error('Isi perkalian Hamparan × Kaki × Tinggi atau jumlah tambahan');
    }
    setSaving(true);
    try {
      await saveConsignmentLayout({
        destination,
        productId: form.productId,
        stackCode,
        arrangements,
        extraSecondary: Number(form.extraSecondary || 0),
        extraPrimary: Number(form.extraPrimary || 0),
        note: form.note || '',
      });
      toast.success(`Perkalian tumpukan ${stackCode} tersimpan`);
      resetForm();
    } catch (error) {
      toast.error(apiError(error));
    } finally {
      setSaving(false);
    }
  };

  const removeLayout = async (layout) => {
    if (!window.confirm(`Hapus perkalian ${layout.stackCode} untuk ${layout.productName || 'komoditi ini'}?`)) return;
    try {
      await deleteConsignmentLayout(layout.id);
      toast.success('Perkalian tumpukan dihapus');
      if (form.editingId === layout.id) resetForm();
    } catch (error) {
      toast.error(apiError(error));
    }
  };

  const printStack = async (stackCode) => {
    setPrinting(stackCode);
    try {
      await downloadApiFile(
        `/export/consignment-stack-card.pdf?stackCode=${encodeURIComponent(stackCode)}`,
        `kartu_tumpukan_${stackCode.replace(/[^A-Za-z0-9]+/g, '-')}.pdf`,
      );
      toast.success(`Kartu tumpukan ${stackCode} berhasil dibuat`);
    } catch (error) {
      toast.error(apiError(error));
    } finally {
      setPrinting('');
    }
  };

  return <div className="space-y-5" data-testid={`consignment-map-${label.toLowerCase()}`}>
    <div className="flex flex-wrap items-center gap-2"><StackQrDownload group={prefix} label={label} /></div>
    <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
      <div className="card-surface p-4"><div className="label-mono">Lokasi</div><div className="font-display text-xl font-bold mt-2 flex items-center gap-2"><MapPin size={18} className="text-[#60a5fa]" />{destination}</div></div>
      <div className="card-surface p-4"><div className="label-mono">Produk Aktif</div><div className="font-display text-2xl font-bold mt-2">{rows.length}</div></div>
      <div className="card-surface p-4"><div className="label-mono">Saldo Primer</div><div className="font-display text-2xl font-bold mt-2">{formatNum(totalPrimary)}</div></div>
      <div className="card-surface p-4"><div className="label-mono">Terpetakan di Tumpukan</div><div className="font-display text-2xl font-bold mt-2">{formatNum(totalAllocated)}</div></div>
    </div>

    {canEdit && <details className="card-surface group">
      <summary className="cursor-pointer list-none p-4 md:p-5 flex flex-wrap items-center justify-between gap-3 select-none">
        <div><div className="label-mono text-[10px] text-[#93c5fd]">{label}</div><h2 className="font-display text-xl font-bold mt-1">{form.editingId ? 'Ubah Perkalian Tumpukan' : 'Input Perkalian Tumpukan'}</h2></div>
        <div className="flex items-center gap-2 text-xs text-[#93c5fd]"><span>{layouts.length} perkalian tersimpan</span><span className="text-lg transition-transform group-open:rotate-180">⌄</span></div>
      </summary>
      <div className="border-t border-[#26364c] p-4 md:p-5">
        {form.editingId && <div className="flex justify-end mb-4"><button onClick={resetForm} className="inline-flex items-center gap-1 text-xs px-3 py-2 rounded-lg border border-[#334155] text-[#cbd5e1]"><X size={13}/> Batal Edit</button></div>}
      <div className="grid grid-cols-1 md:grid-cols-[180px_1fr] gap-3">
        <div>
          <label className="text-xs text-[#8b93a1] block mb-1">Kode Tumpukan Fisik</label>
          <select disabled={Boolean(form.editingId)} className={inputCls + ' font-mono disabled:opacity-60'} value={form.stackCode} onChange={(e) => setForm({ ...form, stackCode: e.target.value })}>{stackCodeOptions.map((code) => <option key={code} value={code}>{code}</option>)}</select>
          
        </div>
        <div>
          <label className="text-xs text-[#8b93a1] block mb-1">Komoditi</label>
          <select className={inputCls} value={form.productId} onChange={(e) => setForm({ ...form, productId: e.target.value })}>
            <option value="">Pilih komoditi</option>
            {rows.map((item) => <option key={item.productId} value={item.productId}>{item.name} · saldo {formatNum(item.qty)} {item.unit} · belum terpetakan {formatNum(Math.max(Number(item.qty || 0) - Number(allocatedByProduct[item.productId] || 0), 0))}</option>)}
          </select>
        </div>
      </div>

      <div className="mt-4">
        <div className="flex items-center justify-between gap-3 mb-2"><div className="text-xs font-semibold">Susunan Hamparan × Kaki × Tinggi</div><button type="button" onClick={() => setForm((prev) => ({ ...prev, arrangements: [...prev.arrangements, { hamparan: '', kaki: '', height: '' }] }))} disabled={form.arrangements.length >= 10} className="inline-flex items-center gap-1 text-xs px-2.5 py-1.5 rounded-lg border border-[#2563eb] text-[#93c5fd] disabled:opacity-40"><Plus size={12}/> Tambah Susunan</button></div>
        <div className="space-y-2">{form.arrangements.map((row, index) => <div key={index} className="grid grid-cols-[1fr_1fr_1fr_auto] gap-2">
          <input type="number" min="1" className={inputCls} placeholder="Hamparan" value={row.hamparan} onChange={(e) => updateArrangement(index, 'hamparan', e.target.value)}/>
          <input type="number" min="1" className={inputCls} placeholder="Kaki" value={row.kaki} onChange={(e) => updateArrangement(index, 'kaki', e.target.value)}/>
          <input type="number" min="1" className={inputCls} placeholder="Tinggi" value={row.height} onChange={(e) => updateArrangement(index, 'height', e.target.value)}/>
          <button type="button" onClick={() => setForm((prev) => ({ ...prev, arrangements: prev.arrangements.length === 1 ? [{ hamparan: '', kaki: '', height: '' }] : prev.arrangements.filter((_, i) => i !== index) }))} className="px-3 rounded-lg border border-[#7f1d1d] text-[#fca5a5]"><Trash2 size={15}/></button>
        </div>)}</div>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 mt-3">
        <div><label className="text-xs text-[#8b93a1] block mb-1">Tambahan kemasan sekunder</label><input type="number" min="0" className={inputCls} value={form.extraSecondary} onChange={(e) => setForm({ ...form, extraSecondary: e.target.value })} placeholder="0"/></div>
        <div><label className="text-xs text-[#8b93a1] block mb-1">Primer lepas</label><input type="number" min="0" className={inputCls} value={form.extraPrimary} onChange={(e) => setForm({ ...form, extraPrimary: e.target.value })} placeholder="0"/></div>
        <div><label className="text-xs text-[#8b93a1] block mb-1">Catatan</label><input className={inputCls} value={form.note} onChange={(e) => setForm({ ...form, note: e.target.value })} placeholder="Opsional"/></div>
      </div>
      <button disabled={saving} onClick={save} className="btn-primary mt-4 inline-flex items-center gap-2 px-5 py-2.5 rounded-lg font-semibold disabled:opacity-50"><Save size={16}/>{saving ? 'Menyimpan…' : 'Simpan Perkalian'}</button>
      </div>
    </details>}

    <details className="card-surface group">
      <summary className="cursor-pointer list-none p-4 md:p-5 flex flex-wrap items-center justify-between gap-3 select-none">
        <div><div className="label-mono text-[10px] text-[#93c5fd]">Sub-ledger mandiri {label}</div><h2 className="font-display text-xl font-bold mt-1">Kartu Stok & Perkalian {label}</h2></div>
        <div className="flex items-center gap-2 text-xs text-[#93c5fd]"><Warehouse size={15}/><span>{stacks.length} tumpukan</span><span className="text-lg transition-transform group-open:rotate-180">⌄</span></div>
      </summary>
      <div className="border-t border-[#26364c] p-4 md:p-5">

      {rows.length === 0 ? <div className="rounded-xl border border-dashed border-[#334155] p-10 text-center text-sm text-[#8b93a1]"><PackageSearch size={28} className="mx-auto mb-3 opacity-60" />Belum ada stok aktif di {destination}.</div> : <>
        {stacks.length === 0 && <div className="rounded-xl border border-dashed border-[#334155] p-6 text-center text-sm text-[#8b93a1]">Belum ada perkalian tumpukan. {canEdit ? `Mulai dari ${defaultConsignmentStack(destination)} di formulir di atas.` : 'Petugas operasional belum mencatat perkalian.'}</div>}
        <div className="space-y-4">
          {stacks.map(([stackCode, stackLayouts]) => <div key={stackCode} className="rounded-xl border border-[#334155] bg-[#111827]/40 p-4">
            <div className="flex flex-wrap items-center justify-between gap-3 mb-3">
              <div><div className="font-display font-bold text-lg">{stackCode}</div><div className="text-xs text-[#8b93a1]">{stackLayouts.length} komoditi</div></div>
              <StackViewLinkButton stackCode={stackCode} /><StackQrDownload stackCode={stackCode} /><button disabled={printing === stackCode} onClick={() => printStack(stackCode)} className="inline-flex items-center gap-2 px-3 py-2 rounded-lg border border-[#2563eb] text-[#93c5fd] text-xs font-semibold disabled:opacity-50"><Download size={14}/>{printing === stackCode ? 'Menyiapkan…' : 'Cetak Kartu Tumpukan'}</button>
            </div>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              {stackLayouts.map((layout) => {
                const item = stockByProduct[layout.productId] || {};
                const origins = sourceStacks[layout.productId] || [];
                return <div key={layout.id || `${stackCode}-${layout.productId}`} className="rounded-lg border border-[#243044] p-3">
                  <div className="flex items-start justify-between gap-3">
                    <div><div className="font-semibold">{layout.productName || item.name || 'Komoditi'}</div><div className="font-mono text-[10px] text-[#93c5fd] mt-1">{layout.sku || item.sku || '—'} · {item.channel || 'KOM'}</div></div>
                    <Boxes size={17} className="text-[#60a5fa]"/>
                  </div>
                  <div className="grid grid-cols-2 gap-2 mt-3 text-xs"><div className="rounded-lg bg-[#0f172a] p-2"><span className="text-[#8b93a1]">Dalam tumpukan</span><div className="font-mono font-bold mt-1">{formatNum(primaryFromLayout(layout))} {layout.unit || item.unit || ''}</div></div><div className="rounded-lg bg-[#0f172a] p-2"><span className="text-[#8b93a1]">Saldo area</span><div className="font-mono font-bold mt-1">{formatNum(item.qty || 0)} {item.unit || ''}</div></div></div>
                  <div className="mt-3 text-xs"><div className="text-[#8b93a1]">Perkalian</div><div className={`font-mono text-[11px] mt-1 ${layout.arrangementAdjusted ? 'text-[#fbbf24]' : 'text-[#d9e3ef]'}`}>{arrangementText(layout, item.secondary, item.secondaryQty)}</div></div>
                  <div className="mt-3 pt-3 border-t border-[#243044] text-[11px] text-[#8b93a1]"><div className="flex gap-2"><MapPin size={12} className="mt-0.5 shrink-0"/><span>Asal gudang induk: {origins.length ? origins.join(', ') : 'data lama / tidak tercatat'}</span></div><div className="flex gap-2 mt-1"><FileText size={12} className="mt-0.5 shrink-0"/><span>Dokumen: {(item.documents || []).join(', ') || '—'}</span></div></div>
                  {canEdit && <div className="flex gap-2 mt-3"><button onClick={() => editLayout(layout)} className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-[#334155] text-[#cbd5e1] text-xs"><Pencil size={12}/> Edit</button><button onClick={() => removeLayout(layout)} className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-[#7f1d1d] text-[#fca5a5] text-xs"><Trash2 size={12}/> Hapus</button></div>}
                </div>;
              })}
            </div>
          </div>)}
        </div>

        <div className="mt-4 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          {rows.filter((item) => Math.max(Number(item.qty || 0) - Number(allocatedByProduct[item.productId] || 0), 0) > 1e-9).map((item) => <div key={item.productId} className="rounded-lg border border-[#8a5a16] bg-[#f59e0b]/5 p-3 text-xs"><div className="font-semibold">{item.name}</div><div className="text-[#fbbf24] mt-1">Belum terpetakan: {formatNum(Math.max(Number(item.qty || 0) - Number(allocatedByProduct[item.productId] || 0), 0))} {item.unit}</div></div>)}
        </div>
      </>}
      </div>
    </details>
  </div>;
};

export default ConsignmentLocationMap;
