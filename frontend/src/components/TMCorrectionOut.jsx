import React, {useEffect,useState} from 'react';
import {toast} from 'sonner';
import api,{apiError} from '../lib/api';
import SearchableProductSelect from './SearchableProductSelect';
import {formatNum} from '../mock';
import {useData} from '../context/DataContext';

const input='w-full bg-[#0b0f17] border border-[#242f3d] rounded-lg px-3 py-2.5 text-sm';
const blank=()=>({productId:'',sourceRef:'',qty:'',reason:''});

export default function TMCorrectionOut({products}){
  const {fetchAll}=useData();
  const [open,setOpen]=useState(false),[form,setForm]=useState(blank),[busy,setBusy]=useState(false);
  const [preview,setPreview]=useState(null),[ack,setAck]=useState(false),[rows,setRows]=useState([]);
  const [loadError,setLoadError]=useState('');
  const refresh=async()=>{try{const {data}=await api.get('/tm-correction-out');setRows(data||[]);setLoadError('');}catch(e){setLoadError(apiError(e));}};
  useEffect(()=>{if(open)refresh();},[open]);
  const change=(patch)=>{setForm(f=>({...f,...patch}));setPreview(null);setAck(false);};
  const run=async(apply)=>{
    if(busy)return;
    const qty=Number(form.qty);
    if(!form.productId||!form.sourceRef.trim()||!Number.isFinite(qty)||qty<=0)return toast.error('Lengkapi TM, SKU dan kuantitas');
    if(apply&&(!preview?.allowed||form.reason.trim().length<3||(preview.lotReviewRequired&&!ack)))return toast.error('Lengkapi simulasi, alasan dan konfirmasi');
    setBusy(true);
    try{
      const payload={...form,qty,sourceRef:form.sourceRef.trim().toUpperCase()};
      if(apply){
        const {data}=await api.post('/tm-correction-out',{...payload,expectedStock:preview.stock,expectedMapped:preview.mapped,acknowledgeLot:ack});
        toast.success(data.documentNo+' tersimpan');setForm(blank());setPreview(null);setAck(false);
        await Promise.all([refresh(),fetchAll()]);
      }else{const {data}=await api.post('/tm-correction-out/preview',payload);setPreview(data);setAck(false);}
    }catch(e){setPreview(null);toast.error(apiError(e));}finally{setBusy(false);}
  };
  return <section className="card-surface p-4 border border-[#7c5a1f] space-y-3">
    <div className="flex flex-wrap justify-between items-center gap-2"><div><h2 className="font-semibold">TM Koreksi OUT</h2><p className="text-xs text-[#8b93a1]">Superadmin · koreksi administratif stok belum ditempatkan, tanpa pemuatan fisik.</p></div><button type="button" onClick={()=>setOpen(v=>!v)} className="btn-primary px-4 py-2 rounded-lg text-sm">{open?'Tutup':'Buat TM Koreksi'}</button></div>
    {open&&<>
      <div className="grid md:grid-cols-2 gap-3">
        <label className="text-sm">TM penerimaan asal<input disabled={busy} className={input} value={form.sourceRef} onChange={e=>change({sourceRef:e.target.value})} placeholder="TM/..." /></label>
        <div className="text-sm">Komoditi<SearchableProductSelect products={products} disabled={busy} value={form.productId} onChange={productId=>change({productId})}/></div>
        <label className="text-sm">Kuantitas pengurangan<input disabled={busy} type="number" min="0" step="any" className={input} value={form.qty} onChange={e=>change({qty:e.target.value})}/></label>
        <div className="text-sm">Sumber pengurangan<div className={input}>Belum ditempatkan (tidak mengubah tumpukan)</div></div>
      </div>
      <textarea disabled={busy} className={input} rows={2} value={form.reason} onChange={e=>change({reason:e.target.value})} placeholder="Alasan koreksi dan dasar pemeriksaan fisik"/>
      {preview&&<div className="border border-[#242f3d] rounded-lg p-3 text-sm space-y-1">
        <div className="font-mono">{preview.documentNo}</div>
        <div>Stok baik: {formatNum(preview.stock)} → {formatNum(preview.stockAfter)} {preview.unit}</div>
        <div>Stok terpetakan tetap: {formatNum(preview.mapped)}</div>
        <div>Belum terpetakan: {formatNum(preview.unmapped)} → {formatNum(preview.unmappedAfter)} · tersedia aman {formatNum(preview.available)}</div>
        <div>Kuantum koreksi: {formatNum(preview.qty*preview.weight)}</div>
        <div>Stok rusak tetap: {formatNum(preview.damaged)}</div>
        {(preview.errors||[]).map((e,i)=><p key={i} className="text-[#fca5a5]">{e}</p>)}
        {preview.lotReviewRequired&&<label className="flex items-start gap-2 text-[#fbbf24]"><input type="checkbox" disabled={busy} checked={ack} onChange={e=>setAck(e.target.checked)}/>Saya memahami TM ini hanya menyesuaikan saldo administratif. Penerimaan asal dan lot historis tidak diubah, dan rekonsiliasi lot masih diperlukan.</label>}
      </div>}
      <div className="flex gap-2 justify-end"><button disabled={busy} type="button" className="px-4 py-2 border rounded-lg" onClick={()=>run(false)}>Simulasi</button><button disabled={busy||!preview?.allowed||form.reason.trim().length<3||(preview.lotReviewRequired&&!ack)} type="button" className="btn-primary px-4 py-2 rounded-lg disabled:opacity-40" onClick={()=>run(true)}>Simpan TM Koreksi</button></div>
      <h3 className="text-sm font-semibold">Riwayat TM Koreksi OUT</h3>
      {loadError&&<p className="text-[#fca5a5] text-xs">{loadError}</p>}
      {rows.map(r=><div key={r.id} className="rounded-lg border border-[#242f3d] p-3 text-xs"><div className="font-mono text-[#93c5fd]">{r.documentNo} · {r.status}</div><div>{r.sku} · {formatNum(r.qty)} {r.unit} · {r.sourceRef} · {r.documentDate}</div><div>{r.reason}</div>{r.lotReconciliationPending&&<div className="text-[#fbbf24]">Lot perlu direkonsiliasi</div>}</div>)}
      {!rows.length&&!loadError&&<div className="text-xs text-[#8b93a1]">Belum ada TM Koreksi OUT.</div>}
    </>}
  </section>;
}
