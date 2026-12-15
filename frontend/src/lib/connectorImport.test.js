import { decodeConnectorHash, normalizeConnector, prepareConnectorForm, parseConnectorDate, captureConnectorDraft, readConnectorDraft, clearConnectorDraft } from './connectorImport';

const data = {schemaVersion:2,source:'PEPEG_CONNECTOR',demo:false,kind:'OUT',documentType:'SO',documentNo:'SO/13454/12/2026/09001',party:'RPK KKMP UTAN KAYU UTARA',outNo:'OUT/13836/12/2026/09001.012',scheduledDate:'10/12/2026 14:46:04',confirmedTotalSO:true,items:[{sku:'B0100152X',orderedQty:600,quantum:1200,quantumUnit:'L',channel:'Komersil'}]};
const product={id:'P1',sku:'B0100152X',weight:2,measureUnit:'liter',unit:'Pouch',secondaryQty:6,channel:'KOM'};
test('connector prefill and conversion validation',()=>{
  const result=prepareConnectorForm(normalizeConnector(data),[product]);
  expect(result.errors).toEqual([]);
  expect(result.form.items[0]).toEqual({productId:'P1',inputMode:'QTY',inputValue:'600',orderedQty:600});
  expect(result.form.documentDate).toBe('2026-12-10');
  expect(result.warnings.length).toBe(1);
  expect(prepareConnectorForm(normalizeConnector(data),[]).errors.length).toBe(1);
  expect(prepareConnectorForm(normalizeConnector({...data,items:[{...data.items[0],quantum:120}]}),[product]).errors.length).toBe(1);
});
test('reject demo, unconfirmed OUT, missing BAPANAS and duplicate SKU',()=>{
  for(const bad of [{...data,demo:true},{...data,confirmedTotalSO:false},{...data,party:'Badan Pangan Nasional'},{...data,items:[data.items[0],data.items[0]]}]) expect(()=>normalizeConnector(bad)).toThrow();
  const b=prepareConnectorForm(normalizeConnector({...data,party:'Badan Pangan Nasional',municipality:'Jakarta Pusat',district:'Menteng'}),[product]);
  expect(b.form.party).toBe('BADAN PANGAN NASIONAL_JAKARTA PUSAT_MENTENG');
});
test('invalid dates and fragment capture before login',()=>{
  expect(parseConnectorDate('31/02/2026')).toBe('');
  expect(decodeConnectorHash('#pepeg-import='+encodeURIComponent(JSON.stringify(data))).documentNo).toBe(data.documentNo);
  window.history.replaceState({},'', '/dokumen-pengeluaran#pepeg-import='+encodeURIComponent(JSON.stringify(data)));
  captureConnectorDraft();
  expect(window.location.hash).toBe('');
  expect(readConnectorDraft().data.documentNo).toBe(data.documentNo);
  clearConnectorDraft();
  expect(readConnectorDraft()).toBe(null);
});
