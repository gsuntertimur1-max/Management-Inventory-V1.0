"""Explicitly requested one-time SPHP Thailand historical SO reconciliation.
All business writes are in one Mongo transaction, scoped to the production DB.
"""
import logging
from backend.server import db, new_id, now_iso
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys, document_lock_keys
from backend.outbound_flow import _reserved_qty, loading_units_from_items, _crew_group
from backend.stack_reservations import available_stack_qty
from backend.historical_so_import_20261216 import allocate_number

logger = logging.getLogger(__name__)
MARKER = "erp-sphp-thailand-10120-10131-12806-20261216-v1"
PID = "5b9aa6cbd3ca4f379b417ef8f06a9872"
SKU = "B0010134Y"
ACTOR = "Import historis ERP (permintaan GST)"
BEFORE = {"20/B04": 369, "24/A01": 570, "RTR/A01": 41}
TOTAL = 980
EXISTING_REF = "SO/10120/09/2026/09001"
EXISTING_LOAD = "9ff0fdeccd2f497cb9838c712d400020"
DATA = [
    (EXISTING_REF, "2026-09-21", "2026-09-21", "RPK TOKO MAC", "A 8424 PF", 400,
     [("20/B04", 200, "OUT/13418/09/2026/09001.012", "LT12165054/12/2024/09001")]),
    ("SO/10131/09/2026/09001", "2026-09-21", "2026-09-23",
     "PELANGGAN UMUM (BULOG KANWIL JAKARTA & BANTEN)_BLG", "-", 35,
     [("20/B04", 35, "OUT/13419/09/2026/09001.012", "LT12165054/12/2024/09001")]),
    ("SO/12806/11/2026/09001", "2026-11-23", "2026-11-24",
     "TRI_PT TRANS RETAIL INDONESIA JAKARTA KOTA KASABLANKA", "D 8434 TH", 745,
     [("24/A01", 570, "OUT/18291/11/2026/09001.022", "LT13262160/12/2024/09001"),
      ("20/B04", 134, "OUT/13677/11/2026/09001.012", "LT12165054/12/2024/09001"),
      ("RTR/A01", 41, "OUT/13677/11/2026/09001.012", "LT11860328/12/2024/09001")]),
]

async def import_requested_sphp():
    if db.name != "mi_rail_prod_20260925" or await db.migration_markers.find_one({"_id": MARKER}):
        return
    refs = [x[0] for x in DATA]
    async with operation_guard(lock_keys(product_lock_keys([PID]), document_lock_keys(refs))):
        if await db.migration_markers.find_one({"_id": MARKER}):
            return
        if await _reserved_qty(PID, "BAIK") > 0 or await _reserved_qty(PID, "BAIK", channel="PSO") > 0:
            raise RuntimeError("Reservasi produk aktif; impor dihentikan")
        for stack, qty in BEFORE.items():
            reserved, free = await available_stack_qty(PID, stack, qty)
            if reserved > 0 or free < qty:
                raise RuntimeError("Reservasi tumpukan aktif: " + stack)
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                opts = {"session": session}
                if await db.migration_markers.find_one({"_id": MARKER}, **opts):
                    return
                prod = await db.products.find_one({"id": PID, "sku": SKU}, {"_id": 0}, **opts)
                if not prod or prod.get("stock") != TOTAL or prod.get("weight") != 5 or prod.get("unit") != "Pack" or prod.get("secondaryQty") != 5 or prod.get("damaged", 0) != 0 or prod.get("channelStock", {}).get("PSO", {}).get("stock") != TOTAL:
                    raise RuntimeError("Saldo/master produk berubah")
                allocations = await db.stack_allocations.find({"productId": PID}, {"_id": 0}, **opts).to_list(100)
                if len(allocations) != 3 or {a["stackCode"]: a["primaryQty"] for a in allocations} != BEFORE or any(a.get("secondaryQty") != 5 for a in allocations):
                    raise RuntimeError("Alokasi tumpukan berubah")
                if await db.stack_lots.find_one({"productId": PID, "remainingQty": {"$gt": 0}, "status": {"$ne": "DIBATALKAN"}}, **opts):
                    raise RuntimeError("Ada lot terlacak; perlu rekonsiliasi manual")
                masters = await db.outbound_documents.find({"documentNo": {"$in": refs}}, {"_id": 0}, **opts).to_list(10)
                loads = await db.outbound_loads.find({"$or": [{"ref": {"$in": refs}}, {"documents": {"$in": refs}}]}, {"_id": 0}, **opts).to_list(20)
                txs = await db.transactions.find({"ref": {"$in": refs}, "product_id": PID}, {"_id": 0}, **opts).to_list(20)
                if len(masters) != 1 or len(loads) != 1 or len(txs) != 1:
                    raise RuntimeError("Dokumen/pemuatan sumber berubah atau duplikat")
                master, old_load, old_tx = masters[0], loads[0], txs[0]
                if master.get("documentNo") != EXISTING_REF or master.get("documentLifecycle") or len(master.get("items", [])) != 1 or master["items"][0].get("productId") != PID or master["items"][0].get("orderedQty") != 200:
                    raise RuntimeError("Master SO 10120 berubah")
                if old_load.get("id") != EXISTING_LOAD or old_load.get("status") != "Selesai" or old_load.get("polisi") != "B 9964 PAP" or len(old_load.get("items", [])) != 1 or old_load["items"][0].get("qty") != 200 or old_load["items"][0].get("productId") != PID or old_tx.get("load_id") != EXISTING_LOAD or old_tx.get("change") != -200:
                    raise RuntimeError("Pengeluaran lama SO 10120 berubah")
                now = now_iso()
                balances = dict(BEFORE)
                allocmap = {a["stackCode"]: a for a in allocations}
                load_ids, tx_ids = [], []
                name = prod["name"]
                zero = {k: 0 for k in ("labor", "daily", "warehouse", "total", "chargeable", "baseTotal", "overtimeTotal", "holidayTotal", "holidayOvertimeTotal")}
                fee = {**zero, "mode": "TERMASUK", "settlementExcluded": True, "settlementReason": "IMPORT_HISTORIS_BIAYA_BELUM_DIVERIFIKASI", "auditTheoreticalCost": {}}
                for ref, docdate, date, party, plate, ordered, parts in DATA:
                    qty = sum(x[1] for x in parts)
                    master_item = {"productId": PID, "sku": SKU, "name": name, "unit": "Pack", "channel": "PSO", "orderedQty": ordered}
                    master_patch = {"documentDate": docdate, "items": [master_item], "updatedAt": now, "updatedBy": ACTOR, "historicalImport": MARKER,
                        "historicalImportedQtyOnly": True, "historicalImportNote": "Kuantum master mengikuti total pengeluaran ERP yang diketahui; kuantum asli SO belum diverifikasi."}
                    if ref == EXISTING_REF:
                        result = await db.outbound_documents.update_one({"id": master["id"], "items.0.orderedQty": 200}, {"$set": master_patch}, **opts)
                        if result.modified_count != 1:
                            raise RuntimeError("Master SO 10120 berubah")
                    else:
                        await db.outbound_documents.insert_one({"id": new_id(), "documentNo": ref, "documentType": "SO", "party": party, "createdAt": now, "createdBy": ACTOR, **master_patch}, **opts)
                    # ERP supplies date only. End-of-day is a technical placeholder,
                    # including 21 Sep so the receipt follows the opening snapshot.
                    time = date + "T23:59:59+07:00"
                    note = "Import historis ERP; jam aktual tidak tersedia (23:59:59 penanda tanggal), nama pengambil tidak tersedia. Biaya historis tidak dibebankan ulang. Tumpukan sesuai saldo dan alokasi yang disetujui pengguna."
                    load_id, op_id, sj_id = new_id(), new_id(), new_id()
                    items = []
                    for stack, amount, outno, lotref in parts:
                        loc = stack.split("/")[0]
                        items.append({"productId": PID, "documentNo": ref, "sku": SKU, "name": name, "channel": "PSO", "qty": amount, "unit": "Pack",
                            "weight": 5, "measureUnit": "kg", "berat": amount*5, "secondary": "Karung", "secondaryQty": 5, "location": "-", "stackCode": stack,
                            "locationCode": loc, "locationName": "GBB "+loc if loc.isdigit() else loc, "crewGroup": _crew_group(loc), "loadingFee": dict(fee), "documentQty": ordered,
                            "fefoPolicy": "CONSERVATIVE_LEGACY_FIRST", "fefoMode": "LEGACY_FIRST", "fefoSelectionStatus": "LEGACY",
                            "fefoExceptionReason": "Import historis, lot PEPEG tidak terlacak", "erp_out_no": outno, "erp_lot_reference": lotref})
                    unit_loading, prefix = loading_units_from_items(items)
                    groups = sorted({i["crewGroup"] for i in items if i["crewGroup"]})
                    bn = "BM-" + date.replace("-", "") + "-"
                    bon = bn + f"{await allocate_number(db.outbound_loads, 'bon_no', bn, 'bon-muat:'+date, session, {'operational_date': date}):03d}"
                    queue = prefix + "-" + f"{await allocate_number(db.outbound_loads, 'antrian', prefix+'-', 'loading-queue:'+date+':'+prefix, session, {'operational_date':date}):03d}"
                    month = date[:7].replace("-", "")
                    sjprefix = "SJ/09100-09200/" + month + "/"
                    sjno = sjprefix + f"{await allocate_number(db.surat_jalan, 'no', sjprefix, 'surat-jalan:'+month, session):04d}"
                    meta = {"historicalImport": MARKER, "recorded_at": now, "actual_time_unknown": True, "historical_fee_pending": True,
                        "erp_out_nos": sorted({x[2] for x in parts}), "actual_driver_unknown": True}
                    progress = {ref: [{**master_item, "completedBefore": 0, "reservedBefore": 0, "currentLoadQty": qty, "remainingAfter": ordered-qty}]}
                    doc_status = "Sebagian" if ordered > qty else "Selesai"
                    common = {"operation_id": op_id, "bon_no": bon, "antrian": queue, "operational_date": date, "penerima": party, "ref": ref,
                        "documents": [ref], "document_type": "SO", "document_parties": {ref: party}, "so_document_parties": {ref: party},
                        "polisi": plate, "pengambil": "-", "unit_loading": unit_loading, "status": "Selesai", **meta}
                    load = {"id": load_id, **common, "bon_format_version": "BON_72_V3", "created_at": time, "started_at": time, "completed_at": time,
                        "party": party, "crew_groups": groups, "kondisi": "BAIK", "keterangan": note, "transfer_scope": "", "request_document": "",
                        "dispatch_purpose": "", "consignment_destination": "", "consignment_zone": "", "weighing_form": False, "gross_weight": 0,
                        "gross_min": 0, "gross_max": 0, "weighing_entries": [], "document_links": [], "document_progress": progress, "so_document_progress": progress,
                        "document_status": doc_status, "loading_cost": {**zero, "settlementExcluded": True, "settlementReason": fee["settlementReason"]},
                        "loading_fee_payments": [], "loading_fee_payment_total": 0, "loading_fee_payment_status": "BELUM_DIVERIFIKASI",
                        "items": items, "total_unit": qty, "total_berat": qty*5, "created_by": ACTOR, "started_by": ACTOR, "completed_by": ACTOR,
                        "surat_jalan_id": sj_id, "surat_jalan_no": sjno, "fefo_policy": "CONSERVATIVE_LEGACY_FIRST",
                        "fefo_sync_status": "SYNCED", "fefo_sync_error": "", "fefo_synced_at": now, "fefo_tracked_qty": 0, "fefo_untracked_qty": qty, "fefo_legacy_protected_qty": 0}
                    sj_items = []
                    for item in items:
                        amount = item["qty"]
                        sj_item = {k: item[k] for k in ("productId","name","sku","channel","qty","unit","berat","stackCode","documentNo","secondary","secondaryQty","measureUnit")}
                        sj_item.update({"location": item["stackCode"], "sec": f"{amount//5} karung + {amount%5} pack"})
                        sj_items.append(sj_item)
                    sj = {"id": sj_id, **common, "load_id": load_id, "no": sjno, "format_version": "SJ_A4_HALF_V3", "time": time, "issued_at": now, "operator": ACTOR,
                        "items": sj_items, "berat": qty*5, "unit": qty, "historical_archive_reconstruction": True}
                    await db.outbound_loads.insert_one(load, **opts)
                    await db.surat_jalan.insert_one(sj, **opts)
                    load_ids.append(load_id)
                    for stack, amount, outno, lotref in parts:
                        txn_id = new_id()
                        tx = {"id": txn_id, "operation_id": op_id, "load_id": load_id, "time": time, "operational_date": date, "ref": ref,
                            "source_document": ref, "stackCode": stack, "bon_no": bon, "antrian": queue, "type": "KELUAR", "kondisi": "BAIK",
                            "product_id": PID, "product": name, "sku": SKU, "change": -amount, "good_change": -amount, "damaged_change": 0,
                            "unit": "Pack", "weight": 5, "total_weight": amount*5, "secondary": "Karung", "secondaryQty": 5, "channel": "PSO",
                            "penerima": party, "pengambil": "-", "polisi": plate, "operator": ACTOR, "keterangan": note, "document_type": "SO",
                            "parent_document": "", "request_document": "", "fefo_policy": "CONSERVATIVE_LEGACY_FIRST", "fefo_mode": "LEGACY_FIRST",
                            "fefo_selection_status": "LEGACY", **meta, "erp_out_no": outno, "erp_lot_reference": lotref}
                        await db.transactions.insert_one(tx, **opts)
                        tx_ids.append(txn_id)
                        await db.stack_lot_movements.insert_one({"id": new_id(), "time": time, "recorded_at": now, "loadId": load_id, "lotId": "", "lotCode": "",
                            "movementType": "OUTBOUND_UNTRACKED", "productId": PID, "sku": SKU, "product": name, "stackCode": stack, "sourceDocument": ref,
                            "qty": -amount, "unit": "Pack", "note": note, "historicalImport": MARKER, "erp_lot_reference": lotref}, **opts)
                        balances[stack] -= amount
                        if balances[stack] < 0:
                            raise RuntimeError("Alokasi impor negatif")
                        rem = balances[stack]
                        patch = {"primaryQty": rem, "secondaryCount": rem//5, "primaryRemainder": rem%5, "length": 0, "width": 0, "height": 0,
                            "arrangements": [], "extraSecondary": 0, "extraPrimary": rem%5, "arrangementAdjusted": True, "updatedAt": now}
                        await db.stack_history.insert_one({"id": new_id(), "time": time, "recorded_at": now, "action": "PENGELUARAN_OTOMATIS" if rem else "PENGELUARAN_HABIS",
                            "operator": ACTOR, "stackCode": stack, "allocation": {**allocmap[stack], **patch}, "historicalImport": MARKER, "reference": ref,
                            "note": "Saldo tumpukan saat rekonsiliasi, bukan rekonstruksi saldo historis."}, **opts)
                if any(balances.values()) or len(tx_ids) != 5 or len(load_ids) != 3:
                    raise RuntimeError("Total impor tidak cocok")
                change = await db.products.update_one({"id": PID, "stock": TOTAL, "channelStock.PSO.stock": TOTAL}, {"$inc": {"stock": -TOTAL, "channelStock.PSO.stock": -TOTAL}}, **opts)
                if change.modified_count != 1:
                    raise RuntimeError("Saldo produk berubah")
                for stack, qty in BEFORE.items():
                    result = await db.stack_allocations.delete_one({"id": allocmap[stack]["id"], "primaryQty": qty}, **opts)
                    if result.deleted_count != 1:
                        raise RuntimeError("Saldo tumpukan berubah")
                await db.migration_markers.insert_one({"_id": MARKER, "completedAt": now, "sku": SKU, "refs": refs, "qty": TOTAL,
                    "weightKg": TOTAL*5, "stockBefore": TOTAL, "stockAfter": 0, "stackBefore": BEFORE, "stackAfter": balances,
                    "loadIds": load_ids, "transactionIds": tx_ids, "existingMasterBefore": master, "existingLoadPreserved": EXISTING_LOAD,
                    "source": "Laporan Rekapitulasi Pengeluaran 1 dan 2.xlsx, rows 23-28, 975-977; user-approved stack allocations",
                    "historicalFeePending": True, "actualTimeUnknown": True}, **opts)
    logger.info("Historical SPHP Thailand import %s committed: %s pack", MARKER, TOTAL)
