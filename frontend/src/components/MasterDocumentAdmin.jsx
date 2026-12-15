import React, { useState } from 'react';
import { Pencil, FilePenLine, Ban, History } from 'lucide-react';
import { toast } from 'sonner';
import api, { apiError } from '../lib/api';
import { quantityFromInput, quantityIsValid, totalWeight } from '../lib/packaging';
import { formatNum } from '../mock';

const btn = 'inline-flex items-center gap-1.5 rounded-lg border border-[#334155] px-3 py-2 text-xs font-semibold text-[#93c5fd] disabled:opacity-40';
const input = 'w-full bg-[#0b0f17] border border-[#334155] rounded-lg px-3 py-2 text-sm';

export default function MasterDocumentAdmin({doc,products,onSaved}) {
  const [action,setAction]=useState('');
  const [value,setValue]=useState('');
  const [reason,setReason]=useState('');
  const [productId,setProductId]=useState('');
  const [mode,setMode]=useState('QTY');
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const closed=['DIBATALKAN','DITUTUP'].includes(doc.status);
  const active=(doc.items||[]).some(row=>Number(row.reservedQty||0)>1e-9);
  const completed=(doc.items||[]).some(row=>Number(row.completedQty||0)>1e-9);
  const item=(doc.items||[]).find(row=>row.productId===productId);
  const product=products.find(row=>row.id===productId);
  const min=Number(item?.completedQty||0)+Number(item?.reservedQty||0);
  const qty=quantityFromInput(value,mode,product);
  const history=[...new Map([...(doc.numberCorrectionHistory||[]).map(row=>({...row,action:'NUMBER'})),...(doc.quantityCorrectionHistory||[]).map(row=>({...row,action:'QTY'})),...(doc.masterCorrectionHistory||[])].map((row,i)=>[row.id||'legacy-'+i,row])).values()].sort((a,b)=>String(b.time||'').localeCompare(String(a.time||'')));
  const pickItem=id=>{
    const row=(doc.items||[]).find(i=>i.productId===id);
    const p=products.find(i=>i.id===id);
    const m=Number(p?.weight||0)>0?'WEIGHT':'QTY';
    setProductId(id);setMode(m);setValue(String(m==='WEIGHT'?totalWeight(row?.orderedQty,p):row?.orderedQty||0));
  };
  const open=kind=>{
    setAction(kind);setReason('');setError('');
    if(kind==='NUMBER')setValue(doc.documentNo);
    else if(kind==='PARTY')setValue(doc.party||'');
    else if(kind==='QTY')pickItem(doc.items?.[0]?.productId||'');
    else setValue('');
  };
  const submit=async()=>{
    if(busy||reason.trim().length<3||closed)return;
    setError('');
    if(action==='QTY'&&(!product||!quantityIsValid(qty,product)||!Number.isFinite(qty)||qty+1e-9<min)){setError('Kuantitas tidak valid atau di bawah jumlah selesai + reservasi.');return;}
    setBusy(true);
    try{
      if(action==='QTY')await api.post('/outbound-document-quantity-correction',{documentNo:doc.documentNo,productId,orderedQty:qty,expectedUpdatedAt:doc.updatedAt||'',reason:reason.trim()});
      else await api.post('/outbound-document-masters/admin-correction',{documentNo:doc.documentNo,action,expectedUpdatedAt:doc.updatedAt||'',newDocumentNo:action==='NUMBER'?value.trim().toUpperCase():'',newParty:action==='PARTY'?value.trim():'',reason:reason.trim()});
      toast.success('Koreksi dokumen berhasil disimpan');setAction('');onSaved();
    }catch(e){setError(apiError(e));}
    finally{setBusy(false);}
  };
  return <div className="mt-4 border-t border-[#243044] pt-3 space-y-3">
    <div className="text-[10px] font-semibold text-[#8b93a1]">PENGELOLAAN DOKUMEN · SUPERADMIN</div>
    <div className="flex flex-wrap gap-2">
      <button type="button" className={btn} disabled={closed||busy} onClick={()=>open('NUMBER')}><Pencil size={13}/> Edit nomor</button>
      <button type="button" className={btn} disabled={closed||busy||active||completed} onClick={()=>open('PARTY')}><Pencil size={13}/> Edit penerima</button>
      <button type="button" className={btn} disabled={closed||busy} onClick={()=>open('QTY')}><FilePenLine size={13}/> Edit kuantum</button>
      <button type="button" className={btn+' text-[#fca5a5]'} disabled={closed||busy||active||doc.status==='SELESAI'} onClick={()=>open('CANCEL')}><Ban size={13}/> {completed?'Tutup sisa':'Batalkan dokumen'}</button>
      <button type="button" className={btn} disabled={busy} onClick={()=>open('HISTORY')}><History size={13}/> Riwayat koreksi ({history.length})</button>
    </div>
    {(active||completed)&&!closed&&<p className="text-xs text-[#8b93a1]">Koreksi nomor terkait pemuatan akan menyelaraskan referensi historis. Edit penerima dibatasi jika ada riwayat. Selesaikan/batalkan antrean sebelum menutup dokumen.</p>}
    {action&&<div className="rounded-lg border border-[#334155] p-3 space-y-3">
      <div className="flex justify-between gap-2"><strong className="text-sm">{{NUMBER:'Koreksi nomor dokumen',PARTY:'Koreksi penerima',QTY:'Koreksi kuantum induk',CANCEL:completed?'Tutup sisa outstanding':'Batalkan dokumen',HISTORY:'Riwayat koreksi'}[action]}</strong><button type="button" disabled={busy} className="text-xs underline" onClick={()=>setAction('')}>Tutup</button></div>
      {action==='HISTORY'?<div className="space-y-2">{!history.length?<p className="text-sm text-[#8b93a1]">Belum ada koreksi.</p>:history.map((row,i)=><div key={row.id||i} className="border-b border-[#243044] pb-2 text-xs space-y-1">
        <div className="font-semibold">{row.action==='NUMBER'?'Nomor: '+row.oldDocumentNo+' → '+row.newDocumentNo:row.action==='PARTY'?'Penerima: '+row.oldParty+' → '+row.newParty:row.action==='QTY'?'Kuantitas '+(row.sku||row.name||'')+': '+formatNum(row.oldOrderedQty)+' → '+formatNum(row.newOrderedQty)+' '+(row.unit||''):'Status: '+(row.newStatus||'Ditutup')}</div>
        <div>{row.time?new Date(row.time).toLocaleString('id-ID',{timeZone:'Asia/Jakarta'}):'—'} · {row.by||'—'}</div><p>{row.reason||'—'}</p>
        {row.items?.map((item,j)=><p key={j}>{item.sku||item.name}: sisa ditutup {formatNum(item.closedRemainderQty)} {item.unit}</p>)}
      </div>)}</div>:<>
        {['NUMBER','PARTY'].includes(action)&&<label className="text-xs block">{action==='NUMBER'?'Nomor baru':'Penerima baru'}<input className={input} maxLength={action==='NUMBER'?150:200} value={value} disabled={busy} onChange={e=>setValue(e.target.value)}/></label>}
        {action==='QTY'&&<div className="space-y-2">
          <label className="text-xs block">Komoditi<select className={input} value={productId} disabled={busy} onChange={e=>pickItem(e.target.value)}>{(doc.items||[]).map(i=><option key={i.productId} value={i.productId}>{i.sku} · {i.name}</option>)}</select></label>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2"><label className="text-xs">Satuan input<select className={input} value={mode} disabled={busy} onChange={e=>{const m=e.target.value;setMode(m);setValue(String(m==='WEIGHT'?totalWeight(qty,product):qty));}}><option value="QTY">{item?.unit||'Pack/Pcs'}</option>{Number(product?.weight||0)>0&&<option value="WEIGHT">{product.measureUnit==='liter'?'Liter':'Kg'}</option>}</select></label>
          <label className="text-xs">Kuantum baru<input className={input} type="number" min="0" step="any" value={value} disabled={busy} onChange={e=>setValue(e.target.value)}/></label></div>
          <p className="text-xs">Awal: {formatNum(item?.orderedQty||0)} {item?.unit} · Minimum selesai + reservasi: {formatNum(min)} {item?.unit} · Baru: {formatNum(qty)} {item?.unit} ({formatNum(totalWeight(qty,product))} {product?.measureUnit||'kg'})</p>
        </div>}
        {action==='NUMBER'&&(active||completed)&&<p className="text-xs text-[#fbbf24]">Referensi pemuatan dan Surat Jalan akan dikoreksi. Cetak ulang dokumen yang diperlukan.</p>}
        {action==='CANCEL'&&<p className="text-sm text-[#fbbf24]">{completed?'Hanya sisa outstanding yang ditutup. Barang yang sudah dimuat dan Surat Jalan tidak berubah.':'Dokumen tidak dapat dipakai untuk pemuatan baru. Riwayat tetap tersimpan.'}</p>}
        <label className="text-xs block">Alasan wajib<textarea rows={2} maxLength={500} className={input} value={reason} disabled={busy} onChange={e=>setReason(e.target.value)} placeholder="Alasan koreksi dari ERP"/></label>
        {error&&<p role="alert" className="text-xs text-[#fca5a5]">{error}</p>}
        <button type="button" className={action==='CANCEL'?'bg-[#991b1b] text-white px-4 py-2 rounded-lg text-sm disabled:opacity-40':'btn-primary px-4 py-2 rounded-lg text-sm disabled:opacity-40'} disabled={busy||reason.trim().length<3} onClick={submit}>{busy?'Menyimpan…':action==='CANCEL'?'Konfirmasi pembatalan/penutupan':'Simpan koreksi'}</button>
      </>}
    </div>}
  </div>;
}
