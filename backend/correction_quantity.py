"""Atomic, guarded quantity correction for simple completed good receipts."""
from typing import Literal
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from backend.server import db, require_admin, new_id, now_iso, normalize_channel
from backend.inventory_flow import _po_status, _validate_pack_qty
from backend.correction_receipts import normal_receipt_query, txn_quantities
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys
from backend.outbound_flow import _reserved_qty
from backend.stack_reservations import reserved_stack_qty

router = APIRouter(prefix="/api")
EPS = 1e-7


UNMAPPED = "UNMAPPED"


class LocationReduction(BaseModel):
    location: str = Field(min_length=1, max_length=80)
    qty: float = Field(gt=0, allow_inf_nan=False)


class QtyCorrection(BaseModel):
    transactionId: str = Field(min_length=1)
    expectedQty: float = Field(gt=0, allow_inf_nan=False)
    newQty: float = Field(gt=0, allow_inf_nan=False)
    correctDocumentQty: bool = False
    mode: Literal["normal", "historical"] = "normal"
    sourceMode: Literal["auto", "unmapped", "origin", "manual"] = "auto"
    reductions: list[LocationReduction] = Field(default_factory=list, max_length=200)
    reason: str = Field(default="", max_length=500)


def n(value):
    return float(value or 0)


def same(a, b):
    return abs(n(a) - n(b)) < EPS


def check_delta(old, new, stock, allocated, stack, lot_original, lot_remaining,
                reserved=0, stack_reserved=0, channel_stock=None, channel_reserved=0):
    delta = new - old
    errors = []
    if same(old, new):
        errors.append("Kuantitas baru sama dengan kuantitas lama.")
    if stock + delta < reserved - EPS:
        errors.append("Stok produk tidak cukup setelah memperhitungkan reservasi.")
    if channel_stock is not None and channel_stock + delta < channel_reserved - EPS:
        errors.append("Stok saluran tidak cukup setelah memperhitungkan reservasi.")
    if stack + delta < stack_reserved - EPS:
        errors.append(f"Stok tumpukan asal tidak cukup: {stack:g}, selisih {delta:+g}.")
    if allocated + delta > stock + delta + EPS:
        errors.append("Alokasi tumpukan melebihi stok produk; rekonsiliasi fisik diperlukan.")
    if not same(lot_original, old):
        errors.append("Kuantitas awal lot berbeda dari transaksi.")
    if lot_remaining < -EPS or lot_remaining > lot_original + EPS:
        errors.append("Saldo lot tidak konsisten.")
    if lot_remaining + delta < -EPS:
        errors.append(f"Lot telah terpakai {lot_original-lot_remaining:g}; kuantitas baru {new:g} lebih kecil dari jumlah yang telah digunakan.")
    if lot_remaining + delta > stack + delta + EPS:
        errors.append("Saldo lot melebihi tumpukan fisik; rekonsiliasi lot diperlukan.")
    return errors


def plan_reductions(required, source_mode, origin, locations, requested):
    """Allocate only explicitly selected physical locations. Auto never drains mapped stock."""
    errors = []
    candidates = {x["location"]: x for x in locations}
    selected = defaultdict(float)
    if source_mode in ("auto", "unmapped"):
        selected[UNMAPPED] = min(required, n(candidates[UNMAPPED]["available"]))
    elif source_mode == "origin":
        selected[origin] = required
    else:
        for loc, qty in requested:
            selected[loc] += qty
    selected = {loc: qty for loc, qty in selected.items() if qty > EPS}
    for loc, qty in selected.items():
        if loc not in candidates:
            errors.append(f"Lokasi {loc} tidak ditemukan untuk produk ini.")
        elif qty > n(candidates[loc]["available"]) + EPS:
            errors.append(f"Lokasi {loc}: pengurangan {qty:g} melebihi stok tersedia {candidates[loc]['available']:g}.")
    total = sum(selected.values())
    if not same(total, required):
        errors.append(f"Alokasi pengurangan belum sesuai: diperlukan {required:g}, dipilih {total:g}, sisa {required-total:g}.")
    return selected, errors


async def plan(operation_id, body, session=None):
    opts = {"session": session} if session is not None else {}
    rows = await db.transactions.find(normal_receipt_query(operation_id), {"_id": 0}, **opts).to_list(101)
    row = next((x for x in rows if x.get("id") == body.transactionId), None)
    if not row:
        raise HTTPException(404, "Transaksi penerimaan tidak ditemukan")
    if not same(row.get("change"), body.expectedQty):
        raise HTTPException(409, "Kuantitas telah berubah; muat ulang halaman.")
    old = n(row["change"])
    new = body.newQty
    delta = new - old
    errors = []
    good, damaged = txn_quantities(row)
    if row.get("tm_correction_out_id") or row.get("tm_correction_in_id"):
        errors.append("Penerimaan sudah dikoreksi melalui TM Koreksi IN/OUT. Koreksi ganda tidak diizinkan.")
    if len(rows) != 1 or any(x.get("voided") for x in rows) or damaged > EPS or not same(good, old):
        errors.append("Versi ini hanya mendukung satu baris penerimaan Baik aktif tanpa pemisahan rusak.")
    if any(n(row.get(k)) > EPS for k in ("short_bag_count", "damaged_package_count", "shortage_claim_weight_kg")) or row.get("weighing_form"):
        errors.append("Penerimaan dengan klaim kurang timbang/penimbangan memerlukan koreksi khusus.")
    if not same(row.get("po_received_qty", old), old):
        errors.append("Kuantitas fisik dan realisasi dokumen berbeda.")
    fee = row.get("unloading_cost") or {}
    if any(n(fee.get(k)) > EPS for k in ("labor", "daily", "warehouse", "total", "chargeable", "baseTotal", "overtimeTotal", "holidayTotal", "holidayOvertimeTotal")) or n(fee.get("overtimeQty")) > EPS:
        errors.append("Penerimaan dengan biaya bongkar atau lembur memerlukan koreksi biaya khusus.")
    if any(n(v) != 0 for v in (fee.get("auditTheoreticalCost") or {}).values() if isinstance(v, (int, float))):
        errors.append("Penerimaan memiliki perhitungan biaya audit.")
    if await db.supplier_returns.find_one({"source_damage_operation_id": operation_id}, {"_id": 1}, **opts):
        errors.append("Penerimaan memiliki retur pemasok.")
    pid = row.get("product_id")
    product = await db.products.find_one({"id": pid}, {"_id": 0}, **opts)
    if not product:
        raise HTTPException(400, "Master produk tidak ditemukan")
    _validate_pack_qty(product, new)
    channel = normalize_channel(row.get("channel"), normalize_channel(product.get("channel")))
    bucket = (product.get("channelStock") or {}).get(channel)
    if not bucket:
        errors.append("Stok saluran belum tersedia.")
    stack_code = str(row.get("stackCode") or "").strip().upper()
    allocation = await db.stack_allocations.find_one({"productId": pid, "stackCode": stack_code}, {"_id": 0}, **opts)
    lot = await db.stack_lots.find_one({"sourceTransactionId": row["id"]}, {"_id": 0}, **opts)
    if not allocation or not stack_code:
        errors.append("Tumpukan asal tidak ditemukan.")
    if not lot or lot.get("stackCode") != stack_code or lot.get("productId") != pid:
        errors.append("Lot asal tidak ditemukan atau sudah berpindah.")
    stock = n(product.get("stock"))
    stack = n((allocation or {}).get("primaryQty"))
    allocations = await db.stack_allocations.find({"productId": pid}, {"_id": 0}, **opts).to_list(10001)
    allocated = sum(n(x.get("primaryQty")) for x in allocations)
    if len(allocations) >= 10001:
        errors.append("Terlalu banyak alokasi untuk dikoreksi otomatis.")
    reserved = await _reserved_qty(pid, "BAIK")
    channel_reserved = await _reserved_qty(pid, "BAIK", channel=channel)
    stack_reserved = await reserved_stack_qty(pid, stack_code) if stack_code else 0
    locations = []
    lot_usage = []
    selected = {}
    allocation_by_code = {str(x.get("stackCode") or ""): x for x in allocations}
    unmapped = stock - allocated
    # Unmapped reservations are conservatively bounded by total reserved stock.
    unmapped_available = max(0.0, unmapped-reserved)
    locations.append({"location": UNMAPPED, "qty": max(unmapped, 0), "available": unmapped_available})
    if body.mode == "historical":
        if delta >= -EPS:
            errors.append("Mode historis sumber pengurangan hanya untuk pengurangan; gunakan Koreksi Normal untuk penambahan.")
        if unmapped < -EPS:
            errors.append("Peta tumpukan sudah melebihi stok produk.")
        if len(allocation_by_code) != len(allocations):
            errors.append("Terdapat alokasi lokasi ganda; rekonsiliasi diperlukan.")
        # Existing physical allocations do not have channel-specific quantities.
        # Do not infer which channel an alternate allocation belongs to.
        if any(n(v.get("stock")) > EPS for k, v in (product.get("channelStock") or {}).items() if k != channel):
            errors.append("Stok terdiri dari beberapa saluran; sumber pengurangan historis perlu rekonsiliasi saluran.")
        if not same(stock, (bucket or {}).get("stock")):
            errors.append("Saldo stok saluran tidak sama dengan stok produk.")
        # Reserve by location; global product/channel reservation checks remain mandatory.
        for code, alloc in sorted(allocation_by_code.items()):
            qty = n(alloc.get("primaryQty"))
            held = await reserved_stack_qty(pid, code)
            locations.append({"location": code, "qty": qty, "available": max(qty-held, 0)})
        selected, selection_errors = plan_reductions(max(-delta, 0), body.sourceMode, stack_code, locations,
            [(x.location.strip().upper(), x.qty) for x in body.reductions])
        errors.extend(selection_errors)
        if stock+delta < reserved-EPS or n((bucket or {}).get("stock"))+delta < channel_reserved-EPS:
            errors.append("Stok produk/saluran tidak cukup setelah reservasi.")
        mapped_reduction = sum(q for code,q in selected.items() if code != UNMAPPED)
        if allocated-mapped_reduction > stock+delta+EPS:
            errors.append("Stok setelah koreksi lebih kecil daripada peta tumpukan. Selesaikan transaksi penerimaan/pengeluaran/retur terkait terlebih dahulu.")
        if lot:
            original, remaining = n(lot.get("originalQty")), n(lot.get("remainingQty"))
            if not same(original, old) or remaining < -EPS or remaining > original+EPS:
                errors.append("Saldo lot asal tidak konsisten; rekonsiliasi lot diperlukan.")
            if str(lot.get("status") or "").upper() == "DIBATALKAN":
                errors.append("Lot asal sudah dibatalkan.")
            if remaining+delta < -EPS:
                movements = await db.stack_lot_movements.find({"lotId": lot["id"], "movementType": "OUTBOUND_FEFO", "qty": {"$lt": 0}},
                    {"_id": 0, "sourceDocument": 1, "qty": 1}, **opts).to_list(10001)
                by_document = defaultdict(float)
                for movement in movements:
                    by_document[str(movement.get("sourceDocument") or "Tanpa referensi").strip().rstrip(".")] += -n(movement.get("qty"))
                lot_usage = [{"document": doc, "qty": qty} for doc, qty in sorted(by_document.items())]
                if len(movements) >= 10001:
                    errors.append("Daftar penggunaan lot terlalu besar untuk ditampilkan lengkap.")
                errors.append(f"Lot telah digunakan {original-remaining:g}, melebihi kuantitas baru {new:g}. Telusuri dokumen pengeluaran dan sumber lot pengganti; sistem tidak mengubah atribusi lot secara otomatis.")
        # Validate the post-correction lot balance for the original stack and every
        # selected mapped stack. Never silently remove unrelated lots.
        affected = {stack_code} | {c for c in selected if c != UNMAPPED}
        lot_conflicts = []
        for code in sorted(affected):
            if not code:
                continue
            physical_after = n((allocation_by_code.get(code) or {}).get("primaryQty"))-selected.get(code,0)
            tracked_rows = await db.stack_lots.find({"productId": pid, "stackCode": code, "remainingQty": {"$gt": 0},
                "status": {"$ne": "DIBATALKAN"}}, {"_id": 0, "remainingQty": 1, "sourceRef": 1, "id": 1}, **opts).to_list(10001)
            tracked = sum(n(x.get("remainingQty")) for x in tracked_rows)
            correction = delta if code == stack_code and lot else 0
            if code == stack_code and lot:
                # Display the lowest possible nonnegative remaining quantity even
                # if consumed-lot validation has already blocked the request.
                correction = max(delta, -n(lot.get("remainingQty")))
            after = tracked+correction
            if len(tracked_rows) >= 10001 or after > physical_after+EPS:
                errors.append(f"Lot {code} setelah koreksi masih {after:g}, melebihi stok peta {physical_after:g}. Rekonsiliasi lot diperlukan.")
                lot_conflicts.append({"location": code, "trackedBefore": tracked, "trackedAfter": after,
                    "physicalAfter": physical_after, "lots": tracked_rows[:100]})
            if code in selected and n((allocation_by_code.get(code) or {}).get("secondaryQty")) <= 0:
                errors.append(f"Kemasan sekunder lokasi {code} belum diatur.")
    else:
        lot_conflicts = []
        if lot and allocation:
            errors.extend(check_delta(old, new, stock, allocated, stack, n(lot.get("originalQty")),
                n(lot.get("remainingQty")), reserved, stack_reserved, n((bucket or {}).get("stock")), channel_reserved))
            stack_lots = await db.stack_lots.find({"productId": pid, "stackCode": stack_code, "remainingQty": {"$gt": 0}},
                {"_id": 0, "remainingQty": 1}, **opts).to_list(10001)
            if len(stack_lots) >= 10001 or sum(n(x.get("remainingQty")) for x in stack_lots) > stack + EPS:
                errors.append("Jumlah lot pada tumpukan melebihi stok peta tumpukan; rekonsiliasi fisik diperlukan.")
        if n((allocation or {}).get("secondaryQty")) <= 0:
            errors.append("Kemasan sekunder tumpukan belum diatur.")
    po = await db.purchase_orders.find_one({"id": row.get("po_id")}, {"_id": 0}, **opts) if row.get("po_id") else None
    if not po:
        errors.append("Dokumen PO/TM sumber tidak ditemukan.")
    items = [dict(x) for x in (po or {}).get("items", [])]
    matching = [x for x in items if x.get("productId") == pid]
    if len(matching) != 1 or (po or {}).get("moveInPlottingId") or str((po or {}).get("sourceType") or "").upper() == "MOVE_IN" or "Dibatalkan" in str((po or {}).get("status") or ""):
        errors.append("Struktur dokumen sumber tidak didukung.")
    loads = await db.inbound_loads.find({"operationId": operation_id}, {"_id": 0}, **opts).to_list(2)
    load = loads[0] if len(loads) == 1 else None
    if len(loads) > 1 or (load and (load.get("status") != "Selesai" or load.get("reversedAt") or load.get("shortageClaims") or len(load.get("actualItems") or []) != 1 or len(load.get("items") or []) != 1)):
        errors.append("Struktur kendaraan penerimaan tidak didukung.")
    active = await db.inbound_loads.find_one({"poId": row.get("po_id"), "status": {"$in": ["Menunggu Bongkar", "Sedang Bongkar"]}}, {"_id": 1}, **opts)
    if active:
        errors.append("Dokumen masih mempunyai kendaraan aktif.")
    if len(matching) == 1:
        item = matching[0]
        received = n(item.get("receivedQty", item.get("received_qty")))
        planned = n(item.get("qty"))
        if body.correctDocumentQty:
            if not same(received, old) or not same(planned, old):
                errors.append("Kuantitas dokumen hanya dapat ikut dikoreksi jika seluruh penerimaan SKU berasal dari transaksi ini.")
            else:
                item["qty"] = new
        if received + delta < -EPS or received + delta > n(item.get("qty")) + EPS:
            errors.append("Realisasi baru di luar kuantitas dokumen.")
        item["receivedQty"] = received + delta
    if load:
        actual = load["actualItems"][0] if len(load.get("actualItems") or []) == 1 else {}
        if actual.get("productId") != pid or not same(actual.get("actualQty"), old) or not same(actual.get("goodQty"), old) or n(actual.get("damagedQty")) > EPS or n(actual.get("overtimeQty")) > EPS:
            errors.append("Rincian kendaraan berbeda dari penerimaan atau memiliki lembur.")
    mapped_reduction = sum(q for code,q in selected.items() if code != UNMAPPED) if body.mode == "historical" else -delta
    mapped_after = allocated-mapped_reduction
    preview = {"allowed": not errors, "mode": body.mode, "sourceMode": body.sourceMode,
        "locations": locations, "reductions": [{"location": c, "qty": q} for c,q in selected.items()],
        "remainingReduction": max(-delta, 0)-sum(selected.values()) if body.mode == "historical" else 0,
        "unmappedBefore": unmapped, "unmappedAfter": stock+delta-mapped_after,
        "mappedAfter": mapped_after, "lotConflicts": lot_conflicts, "lotUsage": lot_usage, "errors": errors, "oldQty": old, "newQty": new, "delta": delta,
        "weight": n(row.get("weight")), "unit": row.get("unit"), "stock": stock, "stockAfter": stock+delta,
        "allocated": allocated, "stackCode": stack_code, "stackQty": stack, "stackAfter": stack-selected.get(stack_code,0) if body.mode == "historical" else stack+delta,
        "lotOriginal": n((lot or {}).get("originalQty")), "lotRemaining": n((lot or {}).get("remainingQty")),
        "lotUsed": n((lot or {}).get("originalQty"))-n((lot or {}).get("remainingQty"))}
    return preview, row, product, allocation, lot, po, items, load, channel, allocation_by_code


@router.post("/operational-corrections/receipts/{operation_id}/quantity/preview")
async def preview_quantity(operation_id: str, body: QtyCorrection, user: dict = Depends(require_admin)):
    return (await plan(operation_id, body))[0]


@router.put("/operational-corrections/receipts/{operation_id}/quantity")
async def correct_quantity(operation_id: str, body: QtyCorrection, user: dict = Depends(require_admin)):
    if len(body.reason.strip()) < 3:
        raise HTTPException(400, "Alasan koreksi minimal 3 karakter.")
    initial = await db.transactions.find_one({"operation_id": operation_id, "id": body.transactionId}, {"_id": 0})
    if not initial:
        raise HTTPException(404, "Penerimaan tidak ditemukan")
    keys = lock_keys([f"receipt-correction:{operation_id}"], product_lock_keys([initial.get("product_id")]),
                     [f"po:{initial['po_id']}"] if initial.get("po_id") else [])
    async with operation_guard(keys):
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                preview, row, product, allocation, lot, po, items, load, channel, allocation_by_code = await plan(operation_id, body, session)
                if not preview["allowed"]:
                    raise HTTPException(409, " | ".join(preview["errors"]))
                old, new, delta = preview["oldQty"], body.newQty, preview["delta"]
                time = now_iso()
                actor = user.get("name", "")
                cid = new_id()
                event = {"id": cid, "time": time, "by": actor, "reason": body.reason.strip(),
                         "beforeQty": old, "afterQty": new, "delta": delta,
                         "documentQtyCorrected": body.correctDocumentQty, "mode": body.mode,
                         "sourceMode": body.sourceMode, "reductions": preview["reductions"]}
                opts = {"session": session}
                # All writes share one MongoDB transaction; a failed write aborts everything.
                await db.products.update_one({"id": product["id"]}, {"$inc": {"stock": delta, f"channelStock.{channel}.stock": delta}}, **opts)
                affected_changes = ({x["location"]: -x["qty"] for x in preview["reductions"] if x["location"] != UNMAPPED}
                    if body.mode == "historical" else {allocation["stackCode"]: delta})
                for code, change in affected_changes.items():
                    target = allocation_by_code[code]
                    remaining = n(target["primaryQty"])+change
                    per = n(target["secondaryQty"])
                    patch = {"primaryQty": remaining, "secondaryCount": int(remaining // per),
                        "primaryRemainder": remaining % per, "length": 0, "width": 0, "height": 0,
                        "arrangements": [], "extraPrimary": 0, "extraSecondary": 0, "arrangementAdjusted": True, "updatedAt": time}
                    if remaining <= EPS:
                        await db.stack_allocations.delete_one({"id": target["id"]}, **opts)
                    else:
                        await db.stack_allocations.update_one({"id": target["id"]}, {"$set": patch}, **opts)
                    await db.stack_history.insert_one({"id": new_id(), "time": time, "action": "KOREKSI_KUANTITAS_PENERIMAAN",
                        "operator": actor, "stackCode": code, "allocation": {**target, **patch}, "correction": event}, **opts)
                lot_remaining = max(n(lot["remainingQty"]) + delta, 0)
                await db.stack_lots.update_one({"id": lot["id"]}, {"$set": {"originalQty": new, "remainingQty": lot_remaining,
                    "status": "AKTIF" if lot_remaining > EPS else "HABIS", "updatedAt": time}, "$push": {"quantityCorrectionHistory": event}}, **opts)
                await db.stack_lot_movements.insert_one({"id": new_id(), "time": time, "lotId": lot["id"], "lotCode": lot.get("lotCode"),
                    "movementType": "RECEIPT_QTY_CORRECTION", "productId": product["id"], "sku": row.get("sku"),
                    "stackCode": allocation["stackCode"], "sourceDocument": row.get("ref"), "qty": delta,
                    "unit": row.get("unit"), "note": body.reason.strip()}, **opts)
                txpatch = {"change": new, "good_change": new, "po_received_qty": new, "total_weight": new*n(row.get("weight"))}
                if row.get("unloading_cost"):
                    txpatch.update({"unloading_cost.regularQty": new, "unloading_cost_basis_qty": new})
                if row.get("unloading_work"):
                    txpatch["unloading_work.regularQty"] = new
                await db.transactions.update_one({"id": row["id"]}, {"$set": txpatch, "$push": {"quantity_correction_history": event}}, **opts)
                await db.purchase_orders.update_one({"id": po["id"]}, {"$set": {"items": items, "status": _po_status(items),
                    "total": sum(n(x.get("qty"))*n(x.get("cost")) for x in items), "last_correction_at": time,
                    "last_correction_by": actor}, "$push": {"receipt_quantity_correction_history": event}}, **opts)
                if load:
                    actual = dict(load["actualItems"][0])
                    planned = dict(load["items"][0])
                    for key in ("goodQty", "intactGoodQty", "physicalActualQty", "documentActualQty", "actualQty", "normalQty"):
                        actual[key] = new
                    if body.correctDocumentQty:
                        planned["qty"] = new
                        actual["plannedQty"] = new
                    actual["varianceQty"] = new - n(actual.get("plannedQty", planned.get("qty")))
                    actual["varianceStatus"] = "Sesuai" if same(actual["varianceQty"], 0) else ("Lebih" if actual["varianceQty"] > 0 else "Kurang")
                    await db.inbound_loads.update_one({"id": load["id"]}, {"$set": {"actualItems": [actual], "items": [planned]},
                        "$push": {"history": {"time": time, "status": "Koreksi Kuantitas", "by": actor, "note": body.reason.strip(), "correction": event}}}, **opts)
                # The original receipt date and number stay intact; do not add another stock transaction.
                await db.receipt_quantity_audit.insert_one({**event, "operationId": operation_id,
                    "transactionId": row["id"], "ref": row.get("ref"), "sku": row.get("sku"),
                    "before": {"transaction": row, "product": product, "allocation": allocation, "affectedAllocations": [allocation_by_code[c] for c in affected_changes], "lot": lot, "po": po, "load": load}}, **opts)
    return {"correctionId": cid, **preview}
