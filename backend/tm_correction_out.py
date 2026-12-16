"""Internal TM correction OUT for excess unmapped book stock, not a physical shipment."""
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from backend.server import db, require_admin, new_id, now_iso, normalize_channel
from backend.inventory_flow import _validate_pack_qty
from backend.correction_receipts import normal_receipt_query, txn_quantities
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys
from backend.outbound_flow import _reserved_qty

router = APIRouter(prefix="/api")
EPS = 1e-7


class TMCorrectionOutInput(BaseModel):
    productId: str = Field(min_length=1, max_length=100)
    sourceRef: str = Field(min_length=3, max_length=150)
    qty: float = Field(gt=0, allow_inf_nan=False)
    reason: str = Field(default="", max_length=500)
    expectedStock: float | None = Field(default=None, allow_inf_nan=False)
    expectedMapped: float | None = Field(default=None, allow_inf_nan=False)
    acknowledgeLot: bool = False


def n(value):
    return float(value or 0)


def unmapped_capacity(stock, mapped, reserved, channel_stock, channel_reserved):
    return max(0.0, min(stock-mapped-reserved, channel_stock-channel_reserved))


def correction_number(source_ref, sku):
    return f"TM-KOREKSI/{source_ref.removeprefix('TM/')}/{sku}"


async def get_plan(body, session=None):
    opts = {"session": session} if session is not None else {}
    product = await db.products.find_one({"id": body.productId}, {"_id": 0}, **opts)
    if not product:
        raise HTTPException(404, "Master produk tidak ditemukan.")
    _validate_pack_qty(product, body.qty)
    source = body.sourceRef.strip().upper()
    if not source.startswith("TM/"):
        raise HTTPException(400, "Nomor referensi harus berupa TM penerimaan.")
    query = {**normal_receipt_query(), "ref": source, "product_id": body.productId, "voided": {"$ne": True}}
    rows = await db.transactions.find(query, {"_id": 0}, **opts).to_list(2)
    if len(rows) != 1:
        raise HTTPException(400, "Harus ditemukan tepat satu baris TM penerimaan aktif untuk SKU ini.")
    row = rows[0]
    good, damaged = txn_quantities(row)
    if good <= EPS or damaged > EPS or body.qty >= good-EPS:
        raise HTTPException(400, "Koreksi harus lebih kecil dari penerimaan Baik sumber. Gunakan prosedur lain untuk pembatalan seluruh penerimaan.")
    channel = normalize_channel(row.get("channel"), normalize_channel(product.get("channel")))
    channels = product.get("channelStock") or {}
    channel_stock = n((channels.get(channel) or {}).get("stock"))
    stock = n(product.get("stock"))
    allocation_rows = await db.stack_allocations.find({"productId": body.productId}, {"_id": 0, "primaryQty": 1}, **opts).to_list(10001)
    mapped = sum(n(a.get("primaryQty")) for a in allocation_rows)
    reserved = await _reserved_qty(body.productId, "BAIK")
    channel_reserved = await _reserved_qty(body.productId, "BAIK", channel=channel)
    available = unmapped_capacity(stock, mapped, reserved, channel_stock, channel_reserved)
    errors = []
    if len(allocation_rows) >= 10001 or any(n(a.get("primaryQty")) < -EPS for a in allocation_rows):
        errors.append("Peta tumpukan tidak dapat diverifikasi.")
    if mapped > stock+EPS:
        errors.append("Peta tumpukan sudah melebihi saldo master.")
    if abs(channel_stock-stock) > EPS or any(abs(n(v.get("stock"))) > EPS for k,v in channels.items() if k != channel):
        errors.append("Saldo beberapa saluran belum direkonsiliasi; koreksi otomatis diblokir.")
    if body.qty > available+EPS:
        errors.append(f"Kuantitas melebihi stok belum terpetakan yang aman dikoreksi ({available:g}).")
    if row.get("tm_correction_out_id") or row.get("tm_correction_in_id") or row.get("quantity_correction_history"):
        errors.append("TM penerimaan ini sudah memiliki koreksi kuantitas. Cegah koreksi ganda.")
    number = correction_number(source, product.get("sku",""))
    if await db.tm_correction_out.find_one({"_id": number}, {"_id": 1}, **opts):
        errors.append("Nomor TM Koreksi sudah digunakan.")
    if await db.outbound_documents.find_one({"documentNo": number}, {"_id": 1}, **opts):
        errors.append("Nomor koreksi sudah terdaftar pada dokumen pengeluaran.")
    lots = await db.stack_lots.find({"productId": body.productId, "remainingQty": {"$gt": 0}, "status": {"$ne": "DIBATALKAN"}},
        {"_id": 0, "remainingQty": 1}, **opts).to_list(10001)
    tracked = sum(n(l.get("remainingQty")) for l in lots)
    if len(lots) >= 10001:
        errors.append("Data lot terlalu banyak untuk diperiksa.")
    lot = await db.stack_lots.find_one({"sourceTransactionId": row["id"]}, {"_id": 0}, **opts)
    lot_review = bool(lot) or tracked > stock-body.qty+EPS
    result = {"allowed": not errors, "errors": errors, "documentNo": number, "sourceRef": source,
        "productId": body.productId, "sku": product.get("sku"), "product": product.get("name"),
        "unit": product.get("unit"), "weight": n(product.get("weight")), "qty": body.qty, "channel": channel,
        "stock": stock, "stockAfter": stock-body.qty, "mapped": mapped, "unmapped": stock-mapped,
        "unmappedAfter": stock-body.qty-mapped, "available": available, "reserved": reserved,
        "damaged": n(product.get("damaged")), "sourceQty": good, "trackedLotQty": tracked,
        "lotReviewRequired": lot_review}
    return result, row, product


@router.get("/tm-correction-out")
async def list_tm_corrections(user: dict = Depends(require_admin)):
    return await db.tm_correction_out.find({}, {"_id": 0, "before": 0}).sort("createdAt", -1).limit(100).to_list(100)


@router.post("/tm-correction-out/preview")
async def preview_tm_correction(body: TMCorrectionOutInput, user: dict = Depends(require_admin)):
    return (await get_plan(body))[0]


@router.post("/tm-correction-out")
async def create_tm_correction(body: TMCorrectionOutInput, user: dict = Depends(require_admin)):
    if len(body.reason.strip()) < 3:
        raise HTTPException(400, "Alasan koreksi wajib diisi.")
    if body.expectedStock is None or body.expectedMapped is None:
        raise HTTPException(400, "Jalankan simulasi sebelum menyimpan.")
    initial = await db.transactions.find_one({"ref": body.sourceRef.strip().upper(), "product_id": body.productId, "type": "MASUK", "voided": {"$ne": True}}, {"_id": 0})
    if not initial:
        raise HTTPException(404, "TM penerimaan tidak ditemukan.")
    keys = lock_keys(product_lock_keys([body.productId]), [f"receipt-correction:{initial.get('operation_id','')}"],
        [f"po:{initial['po_id']}"] if initial.get("po_id") else [])
    async with operation_guard(keys):
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                preview, row, product = await get_plan(body, session)
                if not preview["allowed"]:
                    raise HTTPException(409, " | ".join(preview["errors"]))
                if abs(preview["stock"]-body.expectedStock)>EPS or abs(preview["mapped"]-body.expectedMapped)>EPS:
                    raise HTTPException(409, "Saldo berubah; ulangi simulasi.")
                if preview["lotReviewRequired"] and not body.acknowledgeLot:
                    raise HTTPException(400, "Konfirmasi bahwa riwayat lot tetap perlu direkonsiliasi.")
                cid, txn_id, timestamp = new_id(), new_id(), now_iso()
                number, channel, qty = preview["documentNo"], preview["channel"], body.qty
                actor = user.get("name", "")
                date = datetime.now(ZoneInfo("Asia/Jakarta")).date().isoformat()
                opts = {"session": session}
                change = await db.products.update_one({"id": body.productId, "stock": preview["stock"],
                    f"channelStock.{channel}.stock": preview["stock"]},
                    {"$inc": {"stock": -qty, f"channelStock.{channel}.stock": -qty}}, **opts)
                if change.modified_count != 1:
                    raise HTTPException(409, "Saldo stok berubah.")
                source_change = await db.transactions.update_one({"id": row["id"], "voided": {"$ne": True},
                    "tm_correction_out_id": {"$exists": False}}, {"$set": {"tm_correction_out_id": cid, "tm_correction_out_no": number}}, **opts)
                if source_change.modified_count != 1:
                    raise HTTPException(409, "TM sumber berubah atau sudah dikoreksi.")
                tx = {"id": txn_id, "operation_id": cid, "time": timestamp, "operational_date": date, "ref": number,
                    "type": "KOREKSI", "document_type": "TM_KOREKSI_OUT", "kondisi": "BAIK", "channel": channel,
                    "parent_document": preview["sourceRef"], "correction_for_operation": row["operation_id"],
                    "product_id": body.productId, "product": preview["product"], "sku": preview["sku"],
                    "change": -qty, "good_change": -qty, "damaged_change": 0, "unit": preview["unit"],
                    "weight": preview["weight"], "total_weight": -qty*preview["weight"], "secondary": product.get("secondary",""),
                    "secondaryQty": n(product.get("secondaryQty")), "stackCode": "", "location_type": "UNMAPPED",
                    "operator": actor, "keterangan": body.reason.strip(), "correction_reason": body.reason.strip(),
                    "administrative_only": True, "lot_reconciliation_pending": preview["lotReviewRequired"]}
                await db.transactions.insert_one(tx, **opts)
                doc = {"_id": number, "id": cid, "documentNo": number, "documentType": "TM_KOREKSI_OUT",
                    "documentDate": date, "sourceRef": preview["sourceRef"], "sourceTransactionId": row["id"],
                    "productId": body.productId, "sku": preview["sku"], "product": preview["product"], "qty": qty,
                    "unit": preview["unit"], "totalWeight": qty*preview["weight"], "channel": channel,
                    "sourceLocation": "BELUM DITEMPATKAN", "status": "SELESAI", "reason": body.reason.strip(),
                    "createdAt": timestamp, "createdBy": actor, "transactionId": txn_id,
                    "stockBefore": preview["stock"], "stockAfter": preview["stockAfter"], "mappedQty": preview["mapped"],
                    "lotReconciliationPending": preview["lotReviewRequired"], "before": {"product": product, "source": row}}
                await db.tm_correction_out.insert_one(doc, **opts)
    return {k:v for k,v in doc.items() if k not in ("_id","before")}
