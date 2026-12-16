"""One-time, user-authorized stock reconciliation, not a physical SO dispatch."""
import logging
from backend.server import db, new_id, now_iso
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys, document_lock_keys
from backend.outbound_flow import _reserved_qty
from backend.stack_reservations import available_stack_qty
from backend.partner_variances import reserved_partner_excess_qty

logger = logging.getLogger(__name__)
MARKER = "sphp-stock-reconciliation-11844-20261216-v1"
PID = "8ba2e03c0b98482dbc305841e8a25b28"
SKU = "B0010201Z"
REF = "SO/11844/10/2026/09001"
STACK = "24/B04"
ACTOR = "Rekonsiliasi ERP (permintaan GST)"
BEFORE, QTY, AFTER = 28412, 754, 27658
EFFECTIVE = "2026-10-22"
LOT_SNAPSHOT = {"496a4d9bfeb14584b4695f91ad8fd157": 10000, "798868584f894974b7ebd3c7b7730d81": 18412}
NOTE = ("Penyesuaian stok hasil rekonsiliasi ERP dan PEPEG atas permintaan pengguna: "
        "754 pack (3.770 kg). Referensi SO/11844/10/2026/09001 tanggal 22/10/2026, PT Tip Top Rawamangun. "
        "Kuantum SO ERP 1.954 pack (9.770 kg); 754 pack adalah selisih stok, bukan kuantum SO aktual. "
        "Pengeluaran fisik tambahan tidak terkonfirmasi; bukan pemuatan atau penjualan baru. "
        "Tanggal referensi historis; penyesuaian pembukuan dan alokasi lot dilakukan saat pencatatan aktual. Tanpa biaya muat.")

async def reconcile_requested_stock():
    if db.name != "mi_rail_prod_20260925" or await db.migration_markers.find_one({"_id": MARKER}):
        return
    async with operation_guard(lock_keys(product_lock_keys([PID]), document_lock_keys([REF]))):
        if await db.migration_markers.find_one({"_id": MARKER}):
            return
        if await _reserved_qty(PID, "BAIK") or await _reserved_qty(PID, "BAIK", channel="PSO") or await reserved_partner_excess_qty(PID):
            raise RuntimeError("Reservasi produk aktif; penyesuaian dihentikan")
        reserved, free = await available_stack_qty(PID, STACK, BEFORE)
        if reserved or free < QTY:
            raise RuntimeError("Reservasi tumpukan aktif; penyesuaian dihentikan")
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                opts = {"session": session}
                if await db.migration_markers.find_one({"_id": MARKER}, **opts):
                    return
                prod = await db.products.find_one({"id": PID, "sku": SKU}, {"_id": 0}, **opts)
                allocs = await db.stack_allocations.find({"productId": PID}, {"_id": 0}, **opts).to_list(10)
                if not prod or prod.get("stock") != BEFORE or prod.get("channelStock", {}).get("PSO", {}).get("stock") != BEFORE or prod.get("damaged", 0) != 0 or prod.get("weight") != 5 or prod.get("unit") != "Pack" or prod.get("secondaryQty") != 5:
                    raise RuntimeError("Saldo/master produk berubah")
                if len(allocs) != 1 or allocs[0].get("stackCode") != STACK or allocs[0].get("primaryQty") != BEFORE or allocs[0].get("secondaryQty") != 5:
                    raise RuntimeError("Saldo tumpukan berubah")
                alloc = allocs[0]
                if await db.transactions.find_one({"$or": [{"ref": REF}, {"stockReconciliation": MARKER}]}, **opts) or await db.outbound_documents.find_one({"documentNo": REF}, **opts) or await db.outbound_loads.find_one({"$or": [{"ref": REF}, {"documents": REF}]}, **opts):
                    raise RuntimeError("Referensi sudah tercatat; penyesuaian dihentikan")
                lots = await db.stack_lots.find({"productId": PID, "remainingQty": {"$gt": 0}, "status": {"$ne": "DIBATALKAN"}}, {"_id": 0}, **opts).to_list(20)
                if len(lots) != 2 or {x["id"]: x["remainingQty"] for x in lots} != LOT_SNAPSHOT or any(x.get("stackCode") != STACK or x.get("channel") != "PSO" or x.get("status") != "AKTIF" for x in lots):
                    raise RuntimeError("Saldo lot berubah")
                # Administrative allocation of the present-day correction, not an assertion
                # about the lot physically dispatched on the historical SO date.
                lot = sorted(lots, key=lambda x: (x.get("exp") or "9999", x.get("receivedAt") or "", x["id"]))[0]
                if lot["remainingQty"] < QTY:
                    raise RuntimeError("Lot administrasi tidak cukup")
                now = now_iso()
                txid, opid = new_id(), new_id()
                result = await db.products.update_one({"id": PID, "stock": BEFORE, "channelStock.PSO.stock": BEFORE}, {"$inc": {"stock": -QTY, "channelStock.PSO.stock": -QTY}}, **opts)
                if result.modified_count != 1:
                    raise RuntimeError("Saldo produk berubah")
                patch = {"primaryQty": AFTER, "secondaryCount": AFTER//5, "primaryRemainder": AFTER%5, "length": 0, "width": 0, "height": 0, "arrangements": [], "extraSecondary": 0, "extraPrimary": AFTER%5, "arrangementAdjusted": True, "updatedAt": now}
                result = await db.stack_allocations.update_one({"id": alloc["id"], "primaryQty": BEFORE}, {"$set": patch}, **opts)
                if result.modified_count != 1:
                    raise RuntimeError("Saldo tumpukan berubah")
                result = await db.stack_lots.update_one({"id": lot["id"], "remainingQty": lot["remainingQty"]}, {"$inc": {"remainingQty": -QTY}, "$set": {"updatedAt": now}}, **opts)
                if result.modified_count != 1:
                    raise RuntimeError("Saldo lot berubah")
                await db.transactions.insert_one({"id": txid, "operation_id": opid, "time": now, "recorded_at": now,
                    "reference_date": EFFECTIVE, "ref": REF, "source_document": REF, "type": "PENYESUAIAN",
                    "document_type": "REKONSILIASI_STOK", "kondisi": "BAIK", "product_id": PID, "product": prod["name"], "sku": SKU,
                    "change": -QTY, "good_change": -QTY, "damaged_change": 0, "unit": "Pack", "weight": 5, "total_weight": QTY*5,
                    "secondary": "Karung", "secondaryQty": 5, "channel": "PSO", "stackCode": STACK, "penerima": "PT Tip Top Rawamangun (referensi ERP)",
                    "operator": ACTOR, "keterangan": NOTE, "stockReconciliation": MARKER, "erp_so_qty": 1954,
                    "erp_so_weight": 9770, "physical_dispatch_confirmed": False, "historical_fee_excluded": True,
                    "stock_before": BEFORE, "stock_after": AFTER}, **opts)
                await db.stack_history.insert_one({"id": new_id(), "time": now, "action": "PENYESUAIAN_REKONSILIASI", "operator": ACTOR,
                    "stackCode": STACK, "allocation": {**alloc, **patch}, "reference": REF, "reference_date": EFFECTIVE,
                    "stockReconciliation": MARKER, "note": NOTE}, **opts)
                await db.stack_lot_movements.insert_one({"id": new_id(), "time": now, "recorded_at": now, "loadId": "",
                    "lotId": lot["id"], "lotCode": lot["lotCode"], "movementType": "STOCK_RECONCILIATION_ADJUSTMENT",
                    "productId": PID, "sku": SKU, "product": prod["name"], "stackCode": STACK, "sourceDocument": REF, "qty": -QTY,
                    "unit": "Pack", "exp": lot.get("exp", ""), "sourceTransactionId": txid, "stockReconciliation": MARKER,
                    "note": "Alokasi administrasi FEFO dari lot saat penyesuaian sekarang; bukan bukti lot SO historis. " + NOTE}, **opts)
                await db.migration_markers.insert_one({"_id": MARKER, "completedAt": now, "sku": SKU, "ref": REF, "referenceDate": EFFECTIVE,
                    "qty": QTY, "weightKg": QTY*5, "stockBefore": BEFORE, "stockAfter": AFTER, "stackCode": STACK, "transactionId": txid,
                    "lotId": lot["id"], "lotCode": lot["lotCode"], "lotBefore": lot["remainingQty"], "lotAfter": lot["remainingQty"]-QTY,
                    "actualDispatchConfirmed": False, "feeExcluded": True, "note": NOTE}, **opts)
    logger.info("Stock reconciliation %s committed: -%s pack", MARKER, QTY)
