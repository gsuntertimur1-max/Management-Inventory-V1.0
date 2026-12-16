import React, { useState } from 'react';
import { toast } from 'sonner';
import api, { apiError } from '../lib/api';
import { formatNum } from '../mock';

export default function TMCorrectionIn({ stacks, onSaved }) {
  const [open,setOpen]=useState(false), [query,setQuery]=useState(''), [rows,setRows]=useState([]);
  const [load,setLoad]=useState(null), [qty,setQty]=useState(''), [stack,setStack]=useState(''), [reason,setReason]=useState('');
  const [preview,setPreview]=useState(null), [ack,setAck]=useState(false), [busy,setBusy]=useState(false);
  const clear=()=>{setPreview(null);setAck(false);};
  const find=async()=>{setBusy(true);setLoad(null);clear();try{const {data}=await api.get('/tm-correction-in/vehicles',{params:{q:query}});setRows(data||[]);if(!data?.length)toast.info('Tidak ada kendaraan yang dapat dikoreksi.');}catch(e){toast.error(apiError(e));}finally{setBusy(false);}};
  const pick=(r)=>{setLoad(r);setQty(String(r.actualItems?.[0]?.goodQty||''));setStack('');setReason('');clear();};
  const payload=()=>({expectedQty:Number(load?.actualItems?.[0]?.goodQty),newQty:Number(qty),stackCode:stack,reason});
  const simulate=async()=>{setBusy(true);clear();try{const {data}=await api.post('/tm-correction-in/'+load.id+'/preview',payload());setPreview(data);}catch(e){toast.error(apiError(e));}finally{setBusy(false);}};
  const save=async()=>{setBusy(true);try{await api.post('/tm-correction-in/'+load.id,{...payload(),expectedStock:preview.stockBefore,expectedReceived:preview.receivedBefore,expectedStackQty:preview.stackBefore,acknowledge:ack});toast.success('TM Koreksi Masuk tersimpan. Tidak ada kendaraan atau biaya bongkar baru.');setLoad(null);setRows([]);clear();try{await onSaved?.();}catch(e){toast.warning('Koreksi tersimpan; muat ulang halaman untuk sinkronisasi.');}}catch(e){toast.error(apiError(e));}finally{setBusy(false);}};
  const field='w-full rounded-lg border border-[#334155] bg-transparent p-2 text-sm';
  const button='rounded-lg border border-[#294263] px-3 py-2 text-xs font-semibold text-[#93c5fd] disabled:opacity-40';
  return <section className="card-surface p-4 space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2"><div><h2 className="font-display text-xl font-bold">TM Koreksi Masuk</h2><p className="text-xs text-[#8b93a1]">Koreksi penambahan kuantitas kendaraan reproses yang sudah selesai. Khusus Superadmin.</p></div><button className={button} onClick={()=>setOpen(!open)}>{open?'Tutup':'Buat TM Koreksi Masuk'}</button></div>
    {open && <><div className="flex gap-2"><input className={field} value={query} onChange={e=>setQuery(e.target.value)} onKeyDown={e=>{if(e.key==='Enter'&&!busy&&query.trim().length>=3)find();}} placeholder="Cari nopol / TM / plotting / nomor bongkar"/><button className={button} disabled={busy||query.trim().length<3} onClick={find}>Cari</button></div>
    <div className="max-h-56 overflow-auto space-y-1">{rows.map(r=><button type="button" key={r.id} className={'block w-full text-left rounded-lg border p-2 text-xs '+(load?.id===r.id?'border-[#60a5fa]':'border-[#334155]')} disabled={busy} onClick={()=>pick(r)}>{r.polisi} · {r.driver} · {r.loadNo} · {r.poNo}<br/>{r.party} · {formatNum(r.actualItems?.[0]?.goodQty||0)} {r.actualItems?.[0]?.unit}</button>)}</div>
    {load && <div className="space-y-3 border-t border-[#334155] pt-3"><div className="text-sm font-semibold">{load.polisi} · {load.loadNo} · {load.actualItems?.[0]?.name}</div>
      <div className="grid sm:grid-cols-2 gap-3"><label className="text-xs">Aktual baru (total, bukan selisih)<input className={field} type="number" min="0" step="any" value={qty} disabled={busy} onChange={e=>{setQty(e.target.value);clear();}}/></label><label className="text-xs">Lokasi penempatan tambahan<select className={field} value={stack} disabled={busy} onChange={e=>{setStack(e.target.value);clear();}}><option value="">Pilih tumpukan fisik</option>{stacks.map(s=><option key={s} value={s}>{s}</option>)}</select></label></div>
      <label className="block text-xs">Alasan dan referensi surat jalan<input className={field} value={reason} disabled={busy} onChange={e=>{setReason(e.target.value);clear();}} placeholder="Salah input kuantitas sesuai surat jalan aktual"/></label>
      <button className={button} disabled={busy||!stack||Number(qty)<=Number(load.actualItems?.[0]?.goodQty)||reason.trim().length<3} onClick={simulate}>Simulasi</button>
      {preview && <div className="rounded-lg border border-[#334155] p-3 space-y-2 text-sm"><div className="font-semibold">{preview.sourceRef} · {preview.plate}</div>
      <div>Aktual kendaraan: {formatNum(preview.oldQty)} → {formatNum(preview.newQty)} · Tambahan {formatNum(preview.delta)} {preview.unit}</div>
      <div>Realisasi TM: {formatNum(preview.receivedBefore)} → {formatNum(preview.receivedAfter)} / {formatNum(preview.orderedQty)} · Lebih kirim {formatNum(preview.excessAfter)}</div>
      <div>Stok baik: {formatNum(preview.stockBefore)} → {formatNum(preview.stockAfter)} · {preview.stackCode}: {formatNum(preview.stackBefore)} → {formatNum(preview.stackAfter)}</div>
      <div className="text-xs text-[#fbbf24]">Tanggal asli dipertahankan. Tidak ada kendaraan/biaya baru. Kuantitas TM asli tetap. Tambahan belum diatribusikan ke lot/batch; lot perlu rekonsiliasi.</div>
      <label className="flex gap-2 text-xs"><input type="checkbox" checked={ack} disabled={busy} onChange={e=>setAck(e.target.checked)}/> Saya verifikasi surat jalan, lokasi fisik dan selisih kirim. Setuju lot belum dipetakan.</label>
      <button className="btn-primary rounded-lg px-4 py-2 text-xs disabled:opacity-40" disabled={busy||!ack} onClick={save}>Simpan TM Koreksi Masuk</button></div>}
    </div>}</>}
  </section>;
}
