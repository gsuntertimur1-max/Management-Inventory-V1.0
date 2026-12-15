import { quantityIsValid, totalWeight } from './packaging';

export const CONNECTOR_PATH = '/dokumen-pengeluaran';
const KEY = 'pepeg_connector_pending_v2';
const MAX = 48000;
const TTL = 15 * 60 * 1000;
const prefix = '#pepeg-import=';
const clean = (value, max = 200) => typeof value === 'string' ? value.trim().slice(0, max) : '';
const finitePositive = value => typeof value === 'number' && Number.isFinite(value) && value > 0;
const soPattern = /^SO\/\d+\/\d{1,2}\/\d{4}\/\d+(?:\.\d+)?$/;
const channel = value => {
  const v = clean(value, 40).toUpperCase();
  return /^(KOM|KOMERSIL|KOMERSIAL|COMMERCIAL)$/.test(v) ? 'KOM' : v === 'PSO' ? 'PSO' : '';
};
const measure = value => {
  const v = clean(value, 30).toLowerCase();
  return ['l', 'liter', 'litre'].includes(v) ? 'liter' : ['kg', 'kilogram'].includes(v) ? 'kg' : v === 'pcs' ? 'pcs' : '';
};
export function normalizeConnector(raw) {
  if (!raw || raw.schemaVersion !== 2 || raw.source !== 'PEPEG_CONNECTOR' || raw.demo !== false ||
      raw.documentType !== 'SO' || !['SO','OUT'].includes(raw.kind) || !Array.isArray(raw.items) ||
      !raw.items.length || raw.items.length > 100) throw Error('Format data Connector tidak valid.');
  const documentNo = clean(raw.documentNo, 150).toUpperCase();
  const party = clean(raw.party);
  const municipality = clean(raw.municipality, 100), district = clean(raw.district, 100);
  if (!soPattern.test(documentNo) || !party || party.length < 2) throw Error('Nomor SO atau penerima tidak lengkap.');
  if (raw.kind === 'OUT' && raw.confirmedTotalSO !== true) throw Error('Total SO dari OUT belum dikonfirmasi.');
  if (/BADAN\s+PANGAN\s+NASIONAL|\bBAPANAS\b/i.test(party) && (!municipality || !district)) throw Error('Kabupaten/Kota dan Kecamatan BAPANAS wajib diisi.');
  const items = raw.items.map(row => {
    const sku = clean(row?.sku, 80).toUpperCase();
    if (!sku || !finitePositive(row?.orderedQty)) throw Error('SKU atau jumlah komoditi tidak valid.');
    if (row.quantum != null && !finitePositive(row.quantum)) throw Error('Kuantum tidak valid.');
    return {sku, orderedQty: row.orderedQty, quantum: row.quantum ?? null, quantumUnit: clean(row.quantumUnit,30), unit: clean(row.unit,40), channel: clean(row.channel,40)};
  });
  if (new Set(items.map(i => i.sku)).size !== items.length) throw Error('SKU ganda pada data Connector.');
  return {schemaVersion:2, source:'PEPEG_CONNECTOR', demo:false, documentType:'SO', kind:raw.kind, documentNo, party, municipality, district,
    outNo:clean(raw.outNo,150), orderDate:clean(raw.orderDate,40), scheduledDate:clean(raw.scheduledDate,40),
    allocationDate:clean(raw.allocationDate,40), basis:clean(raw.basis,150), confirmedTotalSO:raw.kind === 'SO' || raw.confirmedTotalSO === true, items};
}
export function decodeConnectorHash(hash) {
  if (!hash.startsWith(prefix) || hash.length > MAX) throw Error('Tautan Connector tidak valid atau terlalu panjang.');
  return normalizeConnector(JSON.parse(decodeURIComponent(hash.slice(prefix.length))));
}
// Capture before BrowserRouter redirects an unauthenticated user. Never use a
// query string, send credentials, or save business data on the server here.
export function captureConnectorDraft() {
  if (window.location.pathname.replace(/\/$/, '') !== CONNECTOR_PATH || !window.location.hash.startsWith(prefix)) return;
  try {
    const data = decodeConnectorHash(window.location.hash);
    sessionStorage.setItem(KEY, JSON.stringify({data, expires: Date.now() + TTL}));
  } catch (error) {
    try { sessionStorage.setItem(KEY, JSON.stringify({error: error.message || 'Data Connector tidak valid.', expires: Date.now() + TTL})); } catch {}
  } finally {
    window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
  }
}
export function readConnectorDraft() {
  try {
    const entry = JSON.parse(sessionStorage.getItem(KEY) || 'null');
    if (!entry || !Number.isFinite(entry.expires) || entry.expires < Date.now()) { clearConnectorDraft(); return null; }
    if (entry.error) return {error: clean(entry.error,200)};
    return {data: normalizeConnector(entry.data)};
  } catch { clearConnectorDraft(); return null; }
}
export function clearConnectorDraft() {
  try { sessionStorage.removeItem(KEY); } catch {}
}
export function parseConnectorDate(value) {
  const v = clean(value,40);
  let iso = '';
  const ind = v.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})(?:\s|$)/);
  const standard = v.match(/^(\d{4}-\d{2}-\d{2})(?:T|\s|$)/);
  if (ind) iso = ind[3] + '-' + ind[2].padStart(2,'0') + '-' + ind[1].padStart(2,'0');
  else if (standard) iso = standard[1];
  if (!iso) return '';
  const d = new Date(iso + 'T00:00:00Z');
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0,10) === iso ? iso : '';
}
export function prepareConnectorForm(data, products) {
  const errors = [], warnings = [];
  const order = parseConnectorDate(data.orderDate), scheduled = parseConnectorDate(data.scheduledDate);
  if (!order && scheduled) warnings.push('Tanggal dokumen diisi dari tanggal terjadwal ERP, bukan tanggal SO induk. Koreksi jika perlu.');
  if (!order && !scheduled) warnings.push('Tanggal SO tidak terbaca. Isi tanggal dokumen sebelum menyimpan.');
  const note = ['Sumber: PEPEG Connector', data.outNo && 'OUT: '+data.outNo,
    data.scheduledDate && 'Terjadwal: '+data.scheduledDate, data.allocationDate && 'Alokasi: '+data.allocationDate,
    data.basis && 'Dasar: '+data.basis].filter(Boolean).join(' | ').slice(0,500);
  const items = [];
  for (const row of data.items) {
    const matches = products.filter(p => clean(p.sku,80).toUpperCase() === row.sku);
    if (matches.length !== 1) { errors.push(row.sku + ': SKU tidak ditemukan atau ganda di master PEPEG.'); continue; }
    const p = matches[0], qty = row.orderedQty, weight = Number(p.weight || 0);
    if (!quantityIsValid(qty,p)) errors.push(row.sku + ': kuantitas tidak sesuai kemasan master.');
    if (channel(row.channel) && channel(row.channel) !== channel(p.channel || 'KOM')) errors.push(row.sku + ': saluran ERP berbeda dari master PEPEG.');
    if (row.quantum != null && weight > 0) {
      const expected = totalWeight(qty,p);
      if (Math.abs(expected-row.quantum) > Math.max(0.000001,Math.abs(expected)*1e-9))
        errors.push(row.sku + ': kuantum ERP ('+row.quantum+') berbeda dari hasil master ('+expected+').');
      if (row.quantumUnit && measure(row.quantumUnit) !== measure(p.measureUnit || 'kg')) errors.push(row.sku + ': satuan kuantum tidak sesuai master.');
    } else if (weight > 0) warnings.push(row.sku + ': kuantum ERP tidak terbaca; periksa hasil konversi PEPEG.');
    items.push({productId:p.id, inputMode:'QTY', inputValue:String(qty), orderedQty:qty});
  }
  const party = /BADAN\s+PANGAN\s+NASIONAL|\bBAPANAS\b/i.test(data.party)
    ? ['BADAN PANGAN NASIONAL',data.municipality,data.district].join('_').toUpperCase() : data.party;
  if (party.length > 200) errors.push('Nama penerima terlalu panjang.');
  return {errors,warnings,form:{documentType:'SO',documentNo:data.documentNo,documentDate:order||scheduled,
    party,transferScope:'',processMoNo:'',note,items}};
}
