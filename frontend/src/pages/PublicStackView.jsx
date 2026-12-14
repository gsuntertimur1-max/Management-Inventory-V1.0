import React, { useEffect, useState } from 'react';
import { ArrowLeft, Boxes, CalendarDays, History, LockKeyhole, QrCode, RefreshCw, ShieldCheck } from 'lucide-react';

const nf = new Intl.NumberFormat('id-ID', { maximumFractionDigits: 3 });
const num = value => nf.format(Number(value || 0));
const date = (value, time = false) => {
  if (!value) return '—';
  const parsed = new Date(String(value).length === 10 ? value + 'T00:00:00+07:00' : value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString('id-ID', {
    timeZone: 'Asia/Jakarta', day: 'numeric', month: 'short', year: 'numeric',
    ...(time ? { hour: '2-digit', minute: '2-digit' } : {}),
  });
};
const readToken = () => window.location.hash.slice(1);
const sectionList = [
  { id: 'overview', label: 'Isi tumpukan', icon: Boxes },
  { id: 'history', label: 'Riwayat susunan', icon: History },
  { id: 'treatments', label: 'Perawatan', icon: CalendarDays },
];
const titleCase = value => String(value || '').replaceAll('_', ' ');

function Arrangement({ row }) {
  if (!row) return <span className="text-slate-500">Tidak tercatat</span>;
  if (row.arrangementAdjusted) return <div className="rounded-lg border border-amber-300 bg-amber-50 text-amber-900 p-3 text-sm font-semibold">Susunan fisik perlu dihitung ulang. Kuantitas stok tetap mengikuti data tercatat.</div>;
  const blocks = row.arrangements || [];
  if (!blocks.length && !row.extraSecondary && !row.extraPrimary) return <p className="text-slate-500 text-sm">Perkalian belum dicatat.</p>;
  return <div className="space-y-1 font-mono text-sm text-slate-800">
    {blocks.map((block, i) => <div key={i} className="flex flex-wrap justify-between gap-2"><span>{num(block.hamparan)} × {num(block.kaki)} × {num(block.height)}</span><span>= {num(block.hamparan * block.kaki * block.height)}</span></div>)}
    {!!row.extraSecondary && <div>+ {num(row.extraSecondary)} {row.secondary || 'kemasan'} tambahan</div>}
    {!!row.extraPrimary && <div>+ {num(row.extraPrimary)} {row.unit || 'pack'} lepas</div>}
  </div>;
}

function Stock({ row, compact = false }) {
  if (!row) return <div className="text-sm text-slate-500">Tidak tercatat</div>;
  return <div className={compact ? 'rounded-lg bg-slate-50 p-3' : 'rounded-2xl border border-slate-200 bg-white p-4 shadow-sm'}>
    <div className="text-xs font-mono text-slate-500">{row.sku || '—'}</div>
    <h2 className="font-semibold text-slate-900 mt-1">{row.productName || 'Komoditi'}</h2>
    <div className="mt-3 grid grid-cols-2 gap-2">
      <div className="rounded-lg bg-sky-50 p-3"><div className="text-xs text-slate-600">Kuantitas primer</div><div className="font-bold text-lg text-sky-900">{num(row.primaryQty)} <span className="text-xs">{row.unit}</span></div></div>
      <div className="rounded-lg bg-slate-100 p-3"><div className="text-xs text-slate-600">Kuantum</div><div className="font-bold text-lg">{num(row.quantum)} <span className="text-xs">{row.measureUnit}</span></div></div>
    </div>
    <p className="text-xs text-slate-600 mt-3">{num(row.secondaryCount)} {row.secondary || 'kemasan sekunder'}{row.primaryRemainder > 0 ? ' + ' + num(row.primaryRemainder) + ' ' + row.unit + ' lepas' : ''}</p>
    <div className="mt-3 border-t border-slate-200 pt-3">
      <div className="text-xs font-semibold text-slate-500 mb-2">Hamparan × Kaki × Tinggi</div>
      <Arrangement row={row}/>
    </div>
    {!compact && row.updatedAt && <p className="mt-3 text-xs text-slate-500">Diperbarui {date(row.updatedAt, true)} WIB</p>}
  </div>;
}

const PublicStackView = () => {
  const [token, setToken] = useState(readToken);
  const [pasted, setPasted] = useState('');
  const [pasteError, setPasteError] = useState('');
  const [section, setSection] = useState('overview');
  const [page, setPage] = useState(1);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState(null);
  const [identity, setIdentity] = useState(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(Boolean(token));
  useEffect(() => {
    const meta = document.createElement('meta');
    meta.name = 'referrer'; meta.content = 'no-referrer'; document.head.appendChild(meta);
    const robots = document.createElement('meta');
    robots.name = 'robots'; robots.content = 'noindex,nofollow,noarchive'; document.head.appendChild(robots);
    const change = () => { setToken(readToken()); setIdentity(null); setResult(null); setSection('overview'); setPage(1); };
    window.addEventListener('hashchange', change);
    return () => { meta.remove(); robots.remove(); window.removeEventListener('hashchange', change); };
  }, []);
  useEffect(() => {
    if (!token) return undefined;
    const controller = new AbortController();
    setLoading(true); setError(''); setResult(null);
    const backend = (process.env.REACT_APP_BACKEND_URL || '').replace(/\/$/, '');
    fetch(backend + '/api/public/stack-view?' + new URLSearchParams({ section, page: String(page) }), {
      headers: { 'X-Stack-View-Token': token }, credentials: 'omit', cache: 'no-store',
      referrerPolicy: 'no-referrer', signal: controller.signal,
    }).then(async response => {
      if (!response.ok) {
        if (response.status === 403 || response.status === 422) throw new Error('QR tidak valid atau akses dinonaktifkan. Pindai ulang kartu resmi.');
        throw new Error('Data tidak dapat dimuat. Coba lagi.');
      }
      const data = await response.json();
      if (!Array.isArray(data.items)) throw new Error('Data tidak lengkap.');
      if (!controller.signal.aborted) { setResult(data); setIdentity({ stackCode: data.stackCode, location: data.location, warehouse: data.warehouse }); }
    }).catch(err => { if (!controller.signal.aborted) setError(err.message || 'Koneksi gagal. Coba lagi.'); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [token, section, page, attempt]);

  const openLink = event => {
    event.preventDefault(); setPasteError('');
    try {
      const url = new URL(pasted.trim(), window.location.origin);
      if (url.origin !== window.location.origin || url.pathname.replace(/\/$/, '') !== '/lihat-tumpukan' || !/^#v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(url.hash)) throw new Error();
      window.location.hash = url.hash;
      setToken(url.hash.slice(1)); setPage(1); setSection('overview');
      setAttempt(value => value + 1);
    } catch { setPasteError('Tempel tautan QR resmi PEPEG yang lengkap.'); }
  };
  const changeSection = next => { if (next !== section) { setResult(null); setLoading(true); setSection(next); setPage(1); } };
  return <div className="min-h-screen bg-slate-100 text-slate-900" style={{ colorScheme: 'light' }}>
    <header className="bg-white border-b border-slate-200">
      <div className="max-w-2xl mx-auto px-4 py-4 flex items-center gap-3">
        <img src="/bulog-sunter.png" alt="BULOG" className="w-16 h-12 object-contain"/>
        <div className="flex-1 min-w-0"><div className="font-bold tracking-tight text-lg">PEPEG</div><div className="text-xs text-slate-600">Gudang Sunter Timur I &amp; II</div></div>
        <span className="rounded-full bg-slate-100 border border-slate-200 px-2.5 py-1 text-xs font-medium flex items-center gap-1"><LockKeyhole size={12}/> Hanya baca</span>
      </div>
    </header>
    <main className="max-w-2xl mx-auto p-4 sm:p-6 space-y-4">
      {!token ? <section className="rounded-2xl bg-white border border-slate-200 p-6 text-center shadow-sm">
        <QrCode className="mx-auto text-sky-800 mb-4" size={48}/>
        <h1 className="font-bold text-xl">Lihat Tumpukan</h1>
        <p className="text-sm text-slate-600 mt-3">Buka kamera HP dan pindai QR pada kartu tumpukan resmi. Anda dapat melihat isi, perkalian, dan riwayat perawatan tanpa akun atau kata sandi.</p>
        <form className="mt-5 text-left space-y-2" onSubmit={openLink}>
          <label className="text-xs font-semibold" htmlFor="stack-link">Atau tempel tautan QR</label>
          <input id="stack-link" className="w-full rounded-lg border border-slate-300 bg-white p-3 text-sm" value={pasted} onChange={event => setPasted(event.target.value)} placeholder="Tautan dari QR kartu tumpukan" />
          {pasteError && <p role="alert" className="text-sm text-red-700">{pasteError}</p>}
          <button className="w-full rounded-lg bg-sky-800 px-4 py-3 text-white font-semibold text-sm" type="submit">Buka tumpukan</button>
        </form>
      </section> : <>
        <section className="rounded-2xl bg-sky-950 text-white p-5">
          <div className="text-xs uppercase tracking-widest text-sky-200">Kartu tumpukan digital</div>
          <div className="flex justify-between items-center gap-3 mt-2"><h1 className="text-3xl sm:text-4xl font-bold break-all">{identity?.stackCode || 'Tumpukan'}</h1><button onClick={() => setAttempt(value => value + 1)} disabled={loading} className="p-2 border border-sky-500 rounded-lg disabled:opacity-50" aria-label="Perbarui data"><RefreshCw size={18} className={loading ? 'animate-spin' : ''}/></button></div>
          {identity && <p className="text-sm text-sky-100 mt-1">{identity.location} · {identity.warehouse === 'MP1' ? 'MP1' : 'GBB ' + identity.warehouse}</p>}
          {result?.readAt && <p className="text-xs text-sky-200 mt-3">Dibaca {date(result.readAt, true)} WIB</p>}
        </section>
        <nav className="grid grid-cols-3 gap-2" aria-label="Detail tumpukan">
          {sectionList.map(tab => <button key={tab.id} onClick={() => changeSection(tab.id)} aria-pressed={section === tab.id} className={'flex flex-col items-center gap-1 p-3 rounded-xl text-xs font-semibold border ' + (section === tab.id ? 'bg-sky-800 text-white border-sky-800' : 'bg-white text-slate-700 border-slate-200')}><tab.icon size={18}/>{tab.label}</button>)}
        </nav>
        {loading ? <div role="status" className="rounded-xl bg-white p-5 text-sm text-slate-600">Memuat data tumpukan…</div> : error ? <div role="alert" className="rounded-xl bg-white border border-red-200 p-5 text-sm text-red-800">{error}<button className="block mt-3 underline" onClick={() => setAttempt(value => value + 1)}>Coba lagi</button></div> : result && <>
          {result.items.length === 0 && <div className="rounded-xl bg-white border border-slate-200 p-5 text-sm text-slate-600">{section === 'overview' ? 'Tidak ada komoditi aktif yang tercatat pada tumpukan ini.' : 'Belum ada catatan pada bagian ini.'}</div>}
          {section === 'overview' && result.items.map((row, i) => <Stock key={i} row={row}/>)}
          {section === 'history' && result.items.map((row, i) => <article key={i} className="rounded-xl bg-white border border-slate-200 p-4 space-y-3">
            <div className="flex flex-wrap justify-between gap-2"><span className="font-semibold text-sm text-sky-900">{titleCase(row.action)}</span><span className="text-xs text-slate-500">{date(row.time, true)} WIB</span></div>
            {row.snapshot ? <><p className="text-xs text-slate-500">Susunan tercatat saat kejadian (bukan saldo terkini)</p><Stock row={row.snapshot} compact/></> : <>
              {row.before && <><p className="text-xs text-slate-500">Sebelum</p><Stock row={row.before} compact/></>}
              {row.after && <><p className="text-xs text-slate-500">Sesudah</p><Stock row={row.after} compact/></>}
              {!row.before && !row.after && <p className="text-xs text-slate-500">Rincian susunan tidak tersedia.</p>}
            </>}
          </article>)}
          {section === 'treatments' && <>
            <p className="text-xs text-slate-600">Spraying mengikuti catatan seluruh GBB. Fumigasi hanya ditampilkan jika tercatat pada kode tumpukan ini. Tanggal buka sungkup adalah catatan sistem, bukan konfirmasi keamanan lokasi.</p>
            {result.items.map((row, i) => <article key={i} className="rounded-xl bg-white border border-slate-200 p-4">
              <div className="flex items-center justify-between gap-2"><h2 className="text-sm font-bold text-sky-900">{titleCase(row.type)}</h2><span className="text-xs rounded bg-slate-100 px-2 py-1">{row.scope === 'WAREHOUSE' ? 'Seluruh GBB ' + row.warehouse : row.stackCode}</span></div>
              <dl className="mt-3 grid grid-cols-2 gap-3 text-sm"><div><dt className="text-xs text-slate-500">Tanggal mulai</dt><dd>{date(row.startDate)}</dd></div>{row.type !== 'SPRAYING' && <><div><dt className="text-xs text-slate-500">Tanggal buka sungkup</dt><dd>{date(row.endDate)}</dd></div><div><dt className="text-xs text-slate-500">Durasi tercatat</dt><dd>{num(row.durationDays)} hari</dd></div></>}</dl>
            </article>)}
          </>}
          {section !== 'overview' && (page > 1 || result.hasMore) && <div className="flex items-center justify-between gap-2"><button disabled={page === 1} onClick={() => { setLoading(true); setPage(n => n - 1); }} className="border border-slate-300 bg-white rounded-lg px-3 py-2 text-sm disabled:opacity-40">Sebelumnya</button><span className="text-xs text-slate-600">Halaman {page}</span><button disabled={!result.hasMore} onClick={() => { setLoading(true); setPage(n => n + 1); }} className="border border-slate-300 bg-white rounded-lg px-3 py-2 text-sm disabled:opacity-40">Berikutnya</button></div>}
        </>}
      </>}
      <div className="rounded-xl border border-slate-200 bg-white p-4 flex gap-2 text-xs text-slate-600"><ShieldCheck size={18} className="shrink-0 text-sky-800"/><span>Hanya informasi tumpukan dari QR resmi. Tidak ada akses untuk mengubah stok atau membuka dokumen operasional.</span></div>
      <div className="flex justify-between text-sm"><a href="/lihat-tumpukan" className="text-sky-800 flex items-center gap-1"><QrCode size={16}/> QR lain</a><a href="/login" className="text-sky-800 flex items-center gap-1"><ArrowLeft size={16}/> Login petugas</a></div>
    </main>
  </div>;
};
export default PublicStackView;
