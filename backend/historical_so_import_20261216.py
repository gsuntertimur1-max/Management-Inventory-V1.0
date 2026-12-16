"""One-time ERP historical SO import explicitly requested on 2026-12-16.
Production DB only, transactionally guarded, no returns and no guessed batch attribution.
"""
import logging
from pymongo import ReturnDocument
from backend.server import db, new_id, now_iso
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys, document_lock_keys
from backend.outbound_flow import _reserved_qty
from backend.stack_reservations import available_stack_qty

logger = logging.getLogger(__name__)
MARKER = "erp-bangpang-so-12777-12760-20261216-v1"
SKU = "B0010152Z"
PID = "f4dcf155bef645239f908325c7e3e34b"
STACK = "23/A02"
ACTOR = "Import historis ERP (permintaan GST)"
GROUP = "GRUP 2 - MP1/21-24"
DATA = [
    ("SO/12777/11/2026/09001", "2026-11-20", "BADAN PANGAN NASIONAL_CILANDAK_CIPETE SELATAN",
     [(900,"K 8944 BT"),(900,"K 8103 AC"),(852,"AA 8365 CJ"),(900,"B 9138 SYM")],
     {900:["18274","18279","18281"],852:["18278"]}),
    ("SO/12760/11/2026/09001", "2026-11-24", "BADAN PANGAN NASIONAL_PESANGGRAHAN_PETUKANGAN SELATAN",
     [(900,"B 9077 UQA"),(867,"AA 8365 CJ"),(900,"K 8103 AC"),(900,"B 9647 OT"),(900,"B 9295 IJ"),(900,"B 9295 TYZ")],
     {900:["18259","18316","18317","18318","18322"],867:["18321"]}),
]
TOTAL = sum(qty for _,_,_,rows,_ in DATA for qty,_ in rows)

async def allocate_number(collection, field, prefix, key, session, query=None):
    match = {**(query or {}), field: {"$regex": "^"+prefix}}
    row = await collection.find_one(match, {field:1}, sort=[(field,-1)], session=session)
    floor = 0
    if row:
        tail = str(row[field])[len(prefix):]
        if not tail.isdigit():
            raise RuntimeError("Format nomor dokumen tidak dapat diverifikasi")
        floor = int(tail)
    counter = await db.counters.find_one_and_update({"_id":key},
        [{"$set":{"value":{"$add":[{"$max":[{"$ifNull":["$value",0]},floor]},1]}}}],
        upsert=True, return_document=ReturnDocument.AFTER, session=session)
    return int(counter["value"])

async def import_requested_so():
    if db.name != "mi_rail_prod_20260925":
        return
    if await db.migration_markers.find_one({"_id":MARKER}):
        return
    refs = [x[0] for x in DATA]
    async with operation_guard(lock_keys(product_lock_keys([PID]),document_lock_keys(refs))):
        if await db.migration_markers.find_one({"_id":MARKER}):
            return
        reserved_product = await _reserved_qty(PID,"BAIK")
        reserved_channel = await _reserved_qty(PID,"BAIK",channel="PSO")
        reserved, free = await available_stack_qty(PID,STACK,9616)
        if free < TOTAL:
            raise RuntimeError(f"Stok bebas tumpukan {free:g} tidak mencukupi; impor dihentikan")
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                opts = {"session":session}
                if await db.migration_markers.find_one({"_id":MARKER},**opts):
                    return
                product = await db.products.find_one({"id":PID,"sku":SKU},{"_id":0},**opts)
                alloc = await db.stack_allocations.find_one({"productId":PID,"stackCode":STACK},{"_id":0},**opts)
                if not product or not alloc or product.get("stock")!=181643 or (product.get("channelStock") or {}).get("PSO",{}).get("stock")!=181643 or alloc.get("primaryQty")!=9616:
                    raise RuntimeError("Saldo berbeda dari snapshot yang disetujui; impor dihentikan tanpa perubahan")
                if product["stock"]-TOTAL < reserved_product or product["channelStock"]["PSO"]["stock"]-TOTAL < reserved_channel:
                    raise RuntimeError("Saldo setelah impor tidak mencukupi reservasi produk/saluran")
                if product.get("unit")!="Pack" or product.get("weight")!=10 or alloc.get("secondaryQty")!=1:
                    raise RuntimeError("Master satuan berubah")
                if await db.stack_lots.find_one({"productId":PID,"stackCode":STACK,"remainingQty":{"$gt":0},"status":{"$ne":"DIBATALKAN"}},**opts):
                    raise RuntimeError("Tumpukan sekarang memiliki lot terlacak; perlu rekonsiliasi manual")
                if await db.outbound_documents.find_one({"documentNo":{"$in":refs}},**opts) or await db.outbound_loads.find_one({"$or":[{"ref":{"$in":refs}},{"documents":{"$in":refs}}]},**opts) or await db.transactions.find_one({"ref":{"$in":refs},"sku":SKU},**opts):
                    raise RuntimeError("SO sudah ada; cegah pencatatan ganda")
                now = now_iso()
                load_ids = []
                all_out = []
                balance = 9616
                name = product["name"]
                for ref,date,party,rows,out_numbers in DATA:
                    ordered = sum(q for q,_ in rows)
                    # ERP lists completed quantities only; master is provisional for
                    # imported scope, not a verified full SO commitment.
                    master_item = {"productId":PID,"sku":SKU,"name":name,"unit":"Pack","channel":"PSO","orderedQty":ordered}
                    await db.outbound_documents.insert_one({"id":new_id(),"documentNo":ref,"documentType":"SO","documentDate":"2026-11-20",
                        "party":party,"items":[master_item],"createdAt":now,"updatedAt":now,"createdBy":ACTOR,"updatedBy":ACTOR,
                        "historicalImport":MARKER,"historicalImportedQtyOnly":True,"note":"Kuantum master sementara mengikuti total pengeluaran yang diimpor; kuantum induk SO perlu verifikasi dokumen asli."},**opts)
                    completed = 0
                    # ERP gives date only; use midnight WIB as storage placeholder.
                    time = date+"T00:00:00+07:00"
                    for qty,plate in rows:
                        load_id,operation_id,sj_id,txn_id = new_id(),new_id(),new_id(),new_id()
                        bn = "BM-"+date.replace("-","")+"-"
                        bon = bn+f"{await allocate_number(db.outbound_loads,'bon_no',bn,'bon-muat:'+date,session,{'operational_date':date}):03d}"
                        queue = f"23-{await allocate_number(db.outbound_loads,'antrian','23-','loading-queue:'+date+':23',session,{'operational_date':date}):03d}"
                        sj_prefix = "SJ/09100-09200/202611/"
                        sj_no = sj_prefix+f"{await allocate_number(db.surat_jalan,'no',sj_prefix,'surat-jalan:202611',session):04d}"
                        # Matching repeated 900-pack ERP rows to actual plates is
                        # ambiguous: store candidates, not guessed exact OUT IDs.
                        candidates = ["OUT/"+x+"/11/2026/09001.022" for x in out_numbers[qty]]
                        all_out.extend(candidates)
                        note = "Import historis ERP; jam tidak tersedia (00:00 penanda tanggal). Nopol sesuai konfirmasi pengguna. Biaya muat belum diverifikasi, tidak dibebankan ulang."
                        zero = {"labor":0,"daily":0,"warehouse":0,"total":0,"chargeable":0,"baseTotal":0,"overtimeTotal":0,"holidayTotal":0,"holidayOvertimeTotal":0}
                        fee = {**zero,"mode":"TERMASUK","settlementExcluded":True,"settlementReason":"IMPORT_HISTORIS_BIAYA_BELUM_DIVERIFIKASI","auditTheoreticalCost":{}}
                        item = {"productId":PID,"documentNo":ref,"sku":SKU,"name":name,"channel":"PSO","qty":qty,"unit":"Pack","weight":10,"measureUnit":"kg","berat":qty*10,"secondary":"-","secondaryQty":1,"location":"-","stackCode":STACK,"locationCode":"23","locationName":"GBB 23","crewGroup":GROUP,"loadingFee":fee,"documentQty":ordered,
                            "fefoPolicy":"CONSERVATIVE_LEGACY_FIRST","fefoMode":"LEGACY_FIRST","fefoSelectionStatus":"LEGACY","fefoExceptionReason":"Import historis, lot asal tidak diketahui"}
                        progress = {ref:[{**master_item,"completedBefore":completed,"reservedBefore":0,"currentLoadQty":qty,"remainingAfter":ordered-completed-qty}]}
                        meta = {"historicalImport":MARKER,"recorded_at":now,"actual_time_unknown":True,"erp_out_candidates":candidates,
                            "erp_out_no":candidates[0] if len(candidates)==1 else "","historical_fee_pending":True}
                        load = {"id":load_id,"operation_id":operation_id,"bon_no":bon,"bon_format_version":"BON_72_V3","antrian":queue,"operational_date":date,
                            "created_at":time,"started_at":time,"completed_at":time,"party":party,"penerima":party,"ref":ref,"documents":[ref],"polisi":plate,"pengambil":"JPL",
                            "unit_loading":"Unit 23","crew_groups":[GROUP],"kondisi":"BAIK","keterangan":note,"document_type":"SO","transfer_scope":"","request_document":"",
                            "dispatch_purpose":"","consignment_destination":"","consignment_zone":"","weighing_form":False,"gross_weight":0,"gross_min":0,"gross_max":0,"weighing_entries":[],
                            "document_links":[],"document_progress":progress,"so_document_progress":progress,"document_parties":{ref:party},"so_document_parties":{ref:party},
                            "document_status":"Selesai","loading_cost":{**zero,"settlementExcluded":True,"settlementReason":"IMPORT_HISTORIS_BIAYA_BELUM_DIVERIFIKASI"},
                            "loading_fee_payments":[],"loading_fee_payment_total":0,"loading_fee_payment_status":"BELUM_DIVERIFIKASI","items":[item],"total_unit":qty,"total_berat":qty*10,
                            "status":"Selesai","created_by":ACTOR,"started_by":ACTOR,"completed_by":ACTOR,"surat_jalan_id":sj_id,"surat_jalan_no":sj_no,
                            "fefo_policy":"CONSERVATIVE_LEGACY_FIRST","fefo_sync_status":"SYNCED","fefo_sync_error":"","fefo_synced_at":now,
                            "fefo_tracked_qty":0,"fefo_untracked_qty":qty,"fefo_legacy_protected_qty":0,**meta}
                        # These are PEPEG internal reconstructed archive numbers,
                        # not assertions of original signed ERP/Bulog documents.
                        sj_item = {k:item[k] for k in ("productId","name","sku","channel","qty","unit","berat","stackCode","documentNo","secondary","secondaryQty","measureUnit")}
                        sj_item.update({"location":STACK,"sec":f"{qty} pack"})
                        sj = {"id":sj_id,"operation_id":operation_id,"load_id":load_id,"no":sj_no,"format_version":"SJ_A4_HALF_V3","bon_no":bon,"antrian":queue,"operational_date":date,"time":time,"issued_at":now,
                            "penerima":party,"document_parties":{ref:party},"so_document_parties":{ref:party},"pengambil":"JPL","polisi":plate,"unit_loading":"Unit 23",
                            "operator":ACTOR,"status":"Selesai","ref":ref,"document_type":"SO","documents":[ref],"items":[sj_item],"berat":qty*10,"unit":qty,
                            "historical_archive_reconstruction":True,**meta}
                        tx = {"id":txn_id,"operation_id":operation_id,"load_id":load_id,"time":time,"operational_date":date,"ref":ref,"source_document":ref,
                            "stackCode":STACK,"bon_no":bon,"antrian":queue,"type":"KELUAR","kondisi":"BAIK","product_id":PID,"product":name,"sku":SKU,
                            "change":-qty,"good_change":-qty,"damaged_change":0,"unit":"Pack","weight":10,"total_weight":qty*10,"secondary":"-","secondaryQty":1,
                            "channel":"PSO","penerima":party,"pengambil":"JPL","polisi":plate,"operator":ACTOR,"keterangan":note,"document_type":"SO",
                            "parent_document":"","request_document":"","fefo_policy":"CONSERVATIVE_LEGACY_FIRST","fefo_mode":"LEGACY_FIRST","fefo_selection_status":"LEGACY",**meta}
                        await db.outbound_loads.insert_one(load,**opts)
                        await db.surat_jalan.insert_one(sj,**opts)
                        await db.transactions.insert_one(tx,**opts)
                        await db.stack_lot_movements.insert_one({"id":new_id(),"time":time,"recorded_at":now,"loadId":load_id,"lotId":"","lotCode":"","movementType":"OUTBOUND_UNTRACKED",
                            "productId":PID,"sku":SKU,"product":name,"stackCode":STACK,"sourceDocument":ref,"qty":-qty,"unit":"Pack","note":note,"historicalImport":MARKER},**opts)
                        balance -= qty
                        patch = {"primaryQty":balance,"secondaryCount":balance,"primaryRemainder":0,"length":0,"width":0,"height":0,"arrangements":[],"extraSecondary":0,"extraPrimary":0,"arrangementAdjusted":True,"updatedAt":now}
                        await db.stack_history.insert_one({"id":new_id(),"time":time,"recorded_at":now,"action":"PENGELUARAN_OTOMATIS","operator":ACTOR,
                            "stackCode":STACK,"allocation":{**alloc,**patch},"historicalImport":MARKER,"reference":ref},**opts)
                        completed += qty
                        load_ids.append(load_id)
                change = await db.products.update_one({"id":PID,"stock":181643,"channelStock.PSO.stock":181643},{"$inc":{"stock":-TOTAL,"channelStock.PSO.stock":-TOTAL}},**opts)
                if change.modified_count!=1:
                    raise RuntimeError("Saldo produk berubah")
                change = await db.stack_allocations.update_one({"id":alloc["id"],"primaryQty":9616},{"$set":patch},**opts)
                if change.modified_count!=1:
                    raise RuntimeError("Saldo tumpukan berubah")
                await db.migration_markers.insert_one({"_id":MARKER,"completedAt":now,"sku":SKU,"source":"Laporan Rekapitulasi BANPANG.xlsx + nopol/penerima dari pengguna",
                    "refs":refs,"loadIds":load_ids,"erpOutNos":sorted(set(all_out)),"qty":TOTAL,"stockBefore":181643,"stockAfter":181643-TOTAL,
                    "stackBefore":9616,"stackAfter":balance,"returnsImported":0,"historicalFeePending":True},**opts)
    logger.info("Historical SO import %s committed: %s pack",MARKER,TOTAL)
