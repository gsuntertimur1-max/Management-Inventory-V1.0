"""User-authorized historical ERP TM dispatches and separate reported storage shrinkage."""
import logging
from backend.server import db, new_id, now_iso
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys, document_lock_keys
from backend.outbound_flow import _reserved_qty, _crew_group
from backend.stack_reservations import available_stack_qty
from backend.partner_variances import reserved_partner_excess_qty
from backend.historical_so_import_20261216 import allocate_number

logger = logging.getLogger(__name__)
MARKER = "erp-rebag-34923-34929-susut-20261216-v1"
ACTOR = "Rekonsiliasi ERP (permintaan GST)"
PARTY = "Manager Pengolahan DKI Jakarta"
PLATE = "REBAGGING SPHP 5 KG"
P1 = "a0541c2a3eaf425caca18900df885eae"
P2 = "c45e14e5da2241aca167577f90addb4b"
P3 = "5246a29aaf2f4842925986ee968284ac"
PRODUCTS = {P1: ("B0010053Z", 39.2), P2: ("A0010011Y", 77), P3: ("A0010009Y", 24)}
STACKS = {P1: {"21/A02": 39.2}, P2: {"23/A04": 9, "24/A01": 57, "24/C04": 11}, P3: {"24/A03": 8, "24/A04": 9, "24/C02": 7}}
TM = [
    (P2, "24/A01", 57, "TM/34923/10/2026/09001", "2026-10-26", "OUT/18111/10/2026/09001.022", "LT5061070/12/2024/00001"),
    (P1, "21/A02", 39.2, "TM/34929/10/2026/09001", "2026-11-04", "OUT/18114/10/2026/09001.022", "LT11564754/08/2026/09001"),
]
SCRAP = [
    (P2, "23/A04", 9), (P2, "24/C04", 11),
    (P3, "24/A03", 8), (P3, "24/A04", 9), (P3, "24/C02", 7),
]
SCRAP_REF = "PENYESUAIAN/SUSUT-SIMPAN/20261216/GST"

async def reconcile_rebag_susut():
    if db.name != "mi_rail_prod_20260925" or await db.migration_markers.find_one({"_id": MARKER}):
        return
    refs = [x[3] for x in TM] + [SCRAP_REF]
    async with operation_guard(lock_keys(product_lock_keys(PRODUCTS), document_lock_keys(refs))):
        if await db.migration_markers.find_one({"_id": MARKER}):
            return
        for pid in PRODUCTS:
            if await _reserved_qty(pid, "BAIK") or await _reserved_qty(pid, "BAIK", channel="PSO") or await reserved_partner_excess_qty(pid):
                raise RuntimeError("Reservasi aktif: " + pid)
            for stack, qty in STACKS[pid].items():
                reserved, free = await available_stack_qty(pid, stack, qty)
                if reserved or free < qty:
                    raise RuntimeError("Reservasi tumpukan aktif: " + stack)
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                opts = {"session": session}
                if await db.migration_markers.find_one({"_id": MARKER}, **opts):
                    return
                if await db.outbound_documents.find_one({"documentNo": {"$in": refs}}, **opts) or await db.outbound_loads.find_one({"$or": [{"ref": {"$in": refs}}, {"documents": {"$in": refs}}]}, **opts) or await db.transactions.find_one({"ref": {"$in": refs}}, **opts):
                    raise RuntimeError("Referensi sudah ada")
                products, allocations = {}, {}
                for pid, (sku, qty) in PRODUCTS.items():
                    prod = await db.products.find_one({"id": pid, "sku": sku}, {"_id": 0}, **opts)
                    if not prod or prod.get("stock") != qty or prod.get("channelStock", {}).get("PSO", {}).get("stock") != qty or prod.get("damaged", 0) != 0 or prod.get("weight") != 50 or prod.get("unit") != "Karung" or prod.get("secondaryQty") != 1:
                        raise RuntimeError("Saldo/master berubah: " + sku)
                    rows = await db.stack_allocations.find({"productId": pid}, {"_id": 0}, **opts).to_list(20)
                    if len(rows) != len(STACKS[pid]) or {x["stackCode"]: x["primaryQty"] for x in rows} != STACKS[pid]:
                        raise RuntimeError("Saldo tumpukan berubah: " + sku)
                    if await db.stack_lots.find_one({"productId": pid, "remainingQty": {"$gt": 0}, "status": {"$ne": "DIBATALKAN"}}, **opts):
                        raise RuntimeError("Ada lot terlacak: " + sku)
                    products[pid] = prod
                    allocations.update({(pid, x["stackCode"]): x for x in rows})
                now = now_iso()
                tx_ids, load_ids = [], []
                zero = {k: 0 for k in ("labor","daily","warehouse","total","chargeable","baseTotal","overtimeTotal","holidayTotal","holidayOvertimeTotal")}
                fee = {**zero, "mode": "TERMASUK", "settlementExcluded": True, "settlementReason": "IMPORT_HISTORIS_BIAYA_BELUM_DIVERIFIKASI", "auditTheoreticalCost": {}}
                for pid, stack, qty, ref, date, out, lotref in TM:
                    prod = products[pid]
                    loc = stack.split("/")[0]
                    group = _crew_group(loc)
                    time = date+"T23:59:59+07:00"
                    note = "Import pengeluaran TM ERP untuk rebagging SPHP 5 kg, dikonfirmasi pengguna; jam aktual tidak diketahui (penanda akhir tanggal), nomor MO belum tersedia, biaya historis tidak dibebankan ulang. Tidak membuat MO atau penerimaan hasil baru."
                    master_item = {"productId":pid,"sku":prod["sku"],"name":prod["name"],"unit":"Karung","channel":"PSO","orderedQty":qty}
                    meta = {"historicalImport":MARKER,"recorded_at":now,"actual_time_unknown":True,"erp_out_no":out,"erp_lot_reference":lotref,"historical_fee_pending":True,"historical_mo_pending":True}
                    await db.outbound_documents.insert_one({"id":new_id(),"documentNo":ref,"documentType":"TM","documentDate":"2026-10-22","party":PARTY,
                        "transferScope":"REBAGGING","processMoNo":"","items":[master_item],"createdAt":now,"updatedAt":now,"createdBy":ACTOR,"updatedBy":ACTOR,
                        "historicalImport":MARKER,"historical_mo_pending":True,"historicalImportedQtyOnly":True,"note":note},**opts)
                    load_id,opid,sjid,txid = new_id(),new_id(),new_id(),new_id()
                    bn = "BM-"+date.replace("-","")+"-"
                    bon = bn+f"{await allocate_number(db.outbound_loads,'bon_no',bn,'bon-muat:'+date,session,{'operational_date':date}):03d}"
                    queue = loc+"-"+f"{await allocate_number(db.outbound_loads,'antrian',loc+'-','loading-queue:'+date+':'+loc,session,{'operational_date':date}):03d}"
                    month = date[:7].replace("-","")
                    sp = "SJ/09100-09200/"+month+"/"
                    sjno = sp+f"{await allocate_number(db.surat_jalan,'no',sp,'surat-jalan:'+month,session):04d}"
                    item = {"productId":pid,"documentNo":ref,"sku":prod["sku"],"name":prod["name"],"channel":"PSO","qty":qty,"unit":"Karung","weight":50,"measureUnit":"kg","berat":round(qty*50,2),
                        "secondary":"-","secondaryQty":1,"location":"-","stackCode":stack,"locationCode":loc,"locationName":"GBB "+loc,"crewGroup":group,"loadingFee":fee,
                        "documentQty":qty,"fefoPolicy":"CONSERVATIVE_LEGACY_FIRST","fefoMode":"LEGACY_FIRST","fefoSelectionStatus":"LEGACY","fefoExceptionReason":"Lot historis tidak terlacak di PEPEG"}
                    progress = {ref:[{**master_item,"completedBefore":0,"reservedBefore":0,"currentLoadQty":qty,"remainingAfter":0}]}
                    common = {"operation_id":opid,"bon_no":bon,"antrian":queue,"operational_date":date,"penerima":PARTY,"ref":ref,"documents":[ref],"document_type":"TM",
                        "transfer_scope":"REBAGGING","process_mo_no":"","request_document":"","document_parties":{ref:PARTY},"so_document_parties":{},
                        "polisi":PLATE,"pengambil":"-","unit_loading":"Unit "+loc,"status":"Selesai",**meta}
                    await db.outbound_loads.insert_one({"id":load_id,**common,"bon_format_version":"BON_72_V3","created_at":time,"started_at":time,"completed_at":time,"party":PARTY,
                        "crew_groups":[group],"kondisi":"BAIK","keterangan":note,"dispatch_purpose":"","consignment_destination":"","consignment_zone":"","weighing_form":False,
                        "gross_weight":0,"gross_min":0,"gross_max":0,"weighing_entries":[],"document_links":[],"document_progress":progress,"so_document_progress":{},
                        "document_status":"Selesai","loading_cost":{**zero,"settlementExcluded":True,"settlementReason":fee["settlementReason"]},"loading_fee_payments":[],
                        "loading_fee_payment_total":0,"loading_fee_payment_status":"BELUM_DIVERIFIKASI","items":[item],"total_unit":qty,"total_berat":round(qty*50,2),
                        "created_by":ACTOR,"started_by":ACTOR,"completed_by":ACTOR,"surat_jalan_id":sjid,"surat_jalan_no":sjno,
                        "fefo_policy":"CONSERVATIVE_LEGACY_FIRST","fefo_sync_status":"SYNCED","fefo_sync_error":"","fefo_synced_at":now,"fefo_tracked_qty":0,"fefo_untracked_qty":qty,"fefo_legacy_protected_qty":0},**opts)
                    sj_item = {k:item[k] for k in ("productId","name","sku","channel","qty","unit","berat","stackCode","documentNo","secondary","secondaryQty","measureUnit")}
                    sj_item.update({"location":stack,"sec":f"{qty:g} Karung"})
                    await db.surat_jalan.insert_one({"id":sjid,**common,"load_id":load_id,"no":sjno,"format_version":"SJ_A4_HALF_V3","time":time,"issued_at":now,
                        "operator":ACTOR,"items":[sj_item],"berat":round(qty*50,2),"unit":qty,"historical_archive_reconstruction":True},**opts)
                    await db.transactions.insert_one({"id":txid,"operation_id":opid,"load_id":load_id,"time":time,"operational_date":date,"ref":ref,"source_document":ref,
                        "stackCode":stack,"bon_no":bon,"antrian":queue,"type":"KELUAR","kondisi":"BAIK","product_id":pid,"product":prod["name"],"sku":prod["sku"],
                        "change":-qty,"good_change":-qty,"damaged_change":0,"unit":"Karung","weight":50,"total_weight":round(qty*50,2),"secondary":"-","secondaryQty":1,
                        "channel":"PSO","penerima":PARTY,"pengambil":"-","polisi":PLATE,"operator":ACTOR,"keterangan":note,"document_type":"TM","transfer_scope":"REBAGGING",
                        "process_mo_no":"","parent_document":"","request_document":"","fefo_policy":"CONSERVATIVE_LEGACY_FIRST","fefo_mode":"LEGACY_FIRST","fefo_selection_status":"LEGACY",**meta},**opts)
                    await db.stack_lot_movements.insert_one({"id":new_id(),"time":time,"recorded_at":now,"loadId":load_id,"lotId":"","lotCode":"","movementType":"OUTBOUND_UNTRACKED",
                        "productId":pid,"sku":prod["sku"],"product":prod["name"],"stackCode":stack,"sourceDocument":ref,"qty":-qty,"unit":"Karung","note":note,"historicalImport":MARKER},**opts)
                    tx_ids.append(txid)
                    load_ids.append(load_id)
                scrap_note = "Scrap/susut simpan berdasarkan keterangan pengguna saat rekonsiliasi; bukan pengeluaran TM atau SO, tanggal kejadian fisik dan dokumen BA belum diberikan. Penyesuaian saldo saat pencatatan; tidak menyatakan pemusnahan fisik baru."
                for pid, stack, qty in SCRAP:
                    prod = products[pid]
                    txid = new_id()
                    await db.transactions.insert_one({"id":txid,"operation_id":new_id(),"time":now,"recorded_at":now,"ref":SCRAP_REF,"type":"PENYESUAIAN","document_type":"SUSUT_SIMPAN",
                        "kondisi":"BAIK","product_id":pid,"product":prod["name"],"sku":prod["sku"],"change":-qty,"good_change":-qty,"damaged_change":0,"unit":"Karung","weight":50,
                        "total_weight":qty*50,"secondary":"-","secondaryQty":1,"channel":"PSO","stackCode":stack,"operator":ACTOR,"keterangan":scrap_note,
                        "historicalImport":MARKER,"scrap_reason":"SUSUT_SIMPAN","actual_event_date_unknown":True},**opts)
                    tx_ids.append(txid)
                for pid, (sku, qty) in PRODUCTS.items():
                    result = await db.products.update_one({"id":pid,"stock":qty,"channelStock.PSO.stock":qty},{"$inc":{"stock":-qty,"channelStock.PSO.stock":-qty}},**opts)
                    if result.modified_count != 1:
                        raise RuntimeError("Saldo produk berubah")
                    for stack, amount in STACKS[pid].items():
                        alloc = allocations[(pid,stack)]
                        tm_row = next((x for x in TM if x[0]==pid and x[1]==stack),None)
                        when = tm_row[4]+"T23:59:59+07:00" if tm_row else now
                        ref = tm_row[3] if tm_row else SCRAP_REF
                        await db.stack_history.insert_one({"id":new_id(),"time":when,"recorded_at":now,"action":"PENGELUARAN_HABIS" if tm_row else "PENYESUAIAN_SUSUT_SIMPAN",
                            "operator":ACTOR,"stackCode":stack,"allocation":{**alloc,"primaryQty":0,"secondaryCount":0,"primaryRemainder":0,"length":0,"width":0,"height":0,"arrangements":[],"extraSecondary":0,"extraPrimary":0,"updatedAt":now},
                            "reference":ref,"historicalImport":MARKER},**opts)
                        result = await db.stack_allocations.delete_one({"id":alloc["id"],"primaryQty":amount},**opts)
                        if result.deleted_count != 1:
                            raise RuntimeError("Saldo tumpukan berubah")
                await db.migration_markers.insert_one({"_id":MARKER,"completedAt":now,"refs":refs,"loadIds":load_ids,"transactionIds":tx_ids,"tmQty":96.2,"tmKg":4810,
                    "scrapQty":44,"scrapKg":2200,"stockBefore":{sku:qty for sku,qty in PRODUCTS.values()},"stockAfter":{sku:0 for sku,_ in PRODUCTS.values()},
                    "source":"ERP Pengeluaran 1 dan 2 baris 498 dan 502; susut simpan dikonfirmasi pengguna","historicalMoPending":True,"scrapActualDateUnknown":True},**opts)
    logger.info("Historical TM and storage shrinkage reconciliation committed: %s", MARKER)
