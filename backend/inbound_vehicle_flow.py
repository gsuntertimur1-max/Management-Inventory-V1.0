from __future__ import annotations

import asyncio

from collections import defaultdict
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.server import (
    ROLE_ADMIN,
    ROLE_SUPERADMIN,
    canonical_role,
    db,
    get_current_user,
    new_id,
    next_sequence,
    now_iso,
    operational_now,
    require_write,
    require_master_write,
)
from backend.inventory_flow import (
    ReceiptInput,
    ReceiptItemInput,
    _hydrate_legacy_po,
    _po_status,
    _validate_pack_qty,
    _unloading_user_key,
    is_rice_50kg_product,
    receive_stock,
    historical_backdate_min_date,
    historical_backdate_label,
)
from backend.correction_receipts import enrich_receipt_result
from backend.stack_lots import record_receipt_lots
from backend.operational_guards import lock_keys, operation_guard, product_lock_keys

router = APIRouter(prefix="/api")
EPS = 1e-9
ACTIVE_STATUSES = ["Menunggu Bongkar", "Sedang Bongkar"]


async def ensure_inbound_load_indexes() -> None:
    await db.inbound_loads.create_index("id", unique=True)
    await db.inbound_loads.create_index("loadNo", unique=True)
    await db.inbound_loads.create_index([("poId", 1), ("status", 1)])
    await db.inbound_loads.create_index([("createdAt", -1)])
    await db.inbound_loads.create_index([("status", 1), ("createdAt", -1)])


class InboundPlanItem(BaseModel):
    productId: str
    qty: float = Field(gt=0)
    stackCode: str = ""
    exp: str = ""
    channel: str = ""


class InboundLoadCreate(BaseModel):
    poId: str
    items: list[InboundPlanItem] = Field(min_length=1)


class PurchaseOrderQuantityCorrectionItem(BaseModel):
    productId: str
    qty: float = Field(gt=0)


class PurchaseOrderQuantityCorrectionInput(BaseModel):
    items: list[PurchaseOrderQuantityCorrectionItem] = Field(min_length=1)
    reason: str = Field(min_length=3, max_length=500)
    polisi: str
    driver: str = ""
    keterangan: str = ""
    weighingForm: bool = False
    grossWeight: float = Field(default=0, ge=0)
    grossMin: float = Field(default=0, ge=0)
    grossMax: float = Field(default=0, ge=0)
    unloadingFeeChargeMode: str = "PENGIRIM"


class InboundCompleteItem(BaseModel):
    productId: str
    # For normal products goodQty is the physical primary-pack quantity.
    # For 50 kg rice with torn bags it is the number of intact good bags;
    # the torn bags are represented separately below.
    goodQty: float = Field(default=0, ge=0)
    damagedQty: float = Field(default=0, ge=0)
    shortBagCount: int = Field(default=0, ge=0)
    shortBagActualWeightKg: float = Field(default=0, ge=0)
    damagedPackageCount: int = Field(default=0, ge=0)
    damagedActualWeightKg: float = Field(default=0, ge=0)
    shortageClaimReason: str = Field(default="", max_length=300)
    discrepancyReason: str = Field(default="", max_length=300)
    overtimeQty: float | None = Field(default=None, ge=0)
    stackCode: str = ""
    exp: str = ""
    channel: str = ""


class InboundLoadComplete(BaseModel):
    items: list[InboundCompleteItem] = Field(min_length=1)
    note: str = ""
    actualCompletedAt: str = ""
    actualCompletionReason: str = Field(default="", max_length=500)


class InboundCancelInput(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class InboundStartInput(BaseModel):
    actualStartAt: str = ""
    reason: str = Field(default="", max_length=500)


def _normalize_unloading_fee_mode(value: str) -> str:
    """Inbound hanya memakai PENGIRIM atau TERMASUK.

    Beberapa antrian lama sempat tersimpan sebagai PENGAMBIL karena state form
    keluar terbawa saat membuka mode masuk. Perlakukan nilai legacy/invalid
    sebagai PENGIRIM agar antrian tersebut tetap dapat diselesaikan.
    """
    mode = str(value or "").strip().upper()
    return "TERMASUK" if mode == "TERMASUK" else "PENGIRIM"


async def _active_reserved(po_id: str, exclude_id: str = "") -> dict[str, float]:
    query = {"poId": po_id, "status": {"$in": ACTIVE_STATUSES}}
    if exclude_id:
        query["id"] = {"$ne": exclude_id}
    rows = await db.inbound_loads.find(query, {"_id": 0, "items": 1}).to_list(5000)
    totals: dict[str, float] = defaultdict(float)
    for row in rows:
        for item in row.get("items", []):
            totals[str(item.get("productId") or "")] += float(item.get("qty", 0) or 0)
    return dict(totals)


async def _load_po(po_id: str) -> dict:
    raw = await db.purchase_orders.find_one({"id": po_id}, {"_id": 0})
    if not raw:
        raise HTTPException(status_code=404, detail="Purchase Order tidak ditemukan")
    po = await _hydrate_legacy_po(raw)
    if po.get("status") == "Selesai" or "Dibatalkan" in str(po.get("status", "")):
        raise HTTPException(status_code=400, detail="PO sudah selesai atau sisa penerimaannya telah dibatalkan")
    return po


def _started_minutes(value: str) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        jakarta = operational_now().tzinfo
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=jakarta)
        else:
            dt = dt.astimezone(jakarta)
        return dt.hour * 60 + dt.minute
    except Exception:
        return None


@router.put("/purchase-orders-v2/{po_id}/quantity")
async def correct_purchase_order_quantity(
    po_id: str,
    body: PurchaseOrderQuantityCorrectionInput,
    user: dict = Depends(require_master_write),
):
    """Koreksi kuantum PO tanpa mengubah penerimaan yang sudah sah."""
    async with operation_guard([f"po:{po_id}"]):
        raw_po = await db.purchase_orders.find_one({"id": po_id}, {"_id": 0})
        if not raw_po:
            raise HTTPException(status_code=404, detail="Purchase Order tidak ditemukan")
        po = await _hydrate_legacy_po(raw_po)

        if str(po.get("sourceType") or "").upper() == "MOVE_IN" or po.get("moveInPlottingId"):
            raise HTTPException(
                status_code=400,
                detail="Kuantum PO hasil Move In mengikuti plotting/TM dan tidak dapat dikoreksi dari menu Purchase Order",
            )
        if "Dibatalkan" in str(po.get("status") or ""):
            raise HTTPException(
                status_code=400,
                detail="PO yang sisa kuantumnya sudah dibatalkan tidak dapat dikoreksi. Koreksi pembatalannya terlebih dahulu.",
            )

        existing_items = list(po.get("items") or [])
        existing_by_product = {str(item.get("productId") or ""): item for item in existing_items}
        requested_by_product = {str(item.productId or ""): float(item.qty) for item in body.items}
        if not existing_by_product or set(existing_by_product) != set(requested_by_product):
            raise HTTPException(
                status_code=400,
                detail="Koreksi kuantum harus memuat semua produk PO yang sama; produk tidak boleh ditambah atau dihapus.",
            )

        reserved = await _active_reserved(po_id)
        updated_items = []
        changes = []
        for item in existing_items:
            product_id = str(item.get("productId") or "")
            new_qty = float(requested_by_product[product_id])
            old_qty = float(item.get("qty", 0) or 0)
            received_qty = float(item.get("receivedQty", item.get("received_qty", 0)) or 0)
            pending_qty = float(reserved.get(product_id, 0) or 0)
            minimum_qty = received_qty + pending_qty

            if new_qty + EPS < minimum_qty:
                detail = (
                    f"Kuantum {item.get('name', 'produk')} minimal {_num_safe(minimum_qty)} {item.get('unit', '')}: "
                    f"sudah diterima {_num_safe(received_qty)}"
                )
                if pending_qty > EPS:
                    detail += f" dan sedang diproses kendaraan {_num_safe(pending_qty)}"
                raise HTTPException(status_code=400, detail=detail)

            product = await db.products.find_one({"id": product_id}, {"_id": 0})
            if product:
                _validate_pack_qty(product, new_qty)

            revised = dict(item)
            revised["qty"] = new_qty
            updated_items.append(revised)

            if abs(new_qty - old_qty) > EPS:
                changes.append({
                    "productId": product_id,
                    "sku": item.get("sku", ""),
                    "name": item.get("name", ""),
                    "unit": item.get("unit", ""),
                    "fromQty": old_qty,
                    "toQty": new_qty,
                    "receivedQty": received_qty,
                    "pendingQty": pending_qty,
                })

        if not changes:
            raise HTTPException(status_code=400, detail="Kuantum baru sama dengan kuantum PO saat ini")

        correction_time = now_iso()
        event = {
            "id": new_id(),
            "correctedAt": correction_time,
            "correctedBy": user.get("name", ""),
            "reason": body.reason.strip(),
            "changes": changes,
        }
        new_status = _po_status(updated_items)
        new_total = sum(float(item.get("qty", 0) or 0) * float(item.get("cost", 0) or 0) for item in updated_items)

        await db.purchase_orders.update_one(
            {"id": po_id},
            {"$set": {
                "items": updated_items,
                "status": new_status,
                "total": new_total,
                "updated_at": correction_time,
                "last_quantity_correction_at": correction_time,
                "last_quantity_correction_by": user.get("name", ""),
                "last_quantity_correction_reason": body.reason.strip(),
            }, "$push": {"quantity_correction_history": event}},
        )
        return await _hydrate_legacy_po(
            await db.purchase_orders.find_one({"id": po_id}, {"_id": 0}) or {**po, "items": updated_items}
        )


def _num_safe(value: float) -> str:
    number = float(value or 0)
    return f"{number:,.6f}".rstrip("0").rstrip(".").replace(",", ".")


@router.get("/inbound-loads")
async def list_inbound_loads(
    view: str = "",
    page: int = 1,
    pageSize: int = 10,
    user: dict = Depends(get_current_user),
):
    normalized_view = str(view or "").strip().lower()
    safe_page = max(int(page or 1), 1)
    safe_page_size = min(max(int(pageSize or 10), 1), 100)

    if normalized_view == "active":
        return await db.inbound_loads.find(
            {"status": {"$in": ACTIVE_STATUSES}},
            {"_id": 0},
        ).sort("createdAt", -1).to_list(500)

    if normalized_view == "history":
        history_query = {"status": {"$in": ["Selesai", "Dibatalkan"]}}
        skip = (safe_page - 1) * safe_page_size
        total, completed, items = await asyncio.gather(
            db.inbound_loads.count_documents(history_query),
            db.inbound_loads.count_documents({"status": "Selesai"}),
            db.inbound_loads.find(history_query, {"_id": 0})
                .sort("createdAt", -1)
                .skip(skip)
                .limit(safe_page_size)
                .to_list(safe_page_size),
        )
        return {
            "items": items,
            "total": total,
            "completed": completed,
            "page": safe_page,
            "pageSize": safe_page_size,
        }

    # Backward-compatible response for existing callers.
    return await db.inbound_loads.find({}, {"_id": 0}).sort("createdAt", -1).to_list(1000)


@router.get("/inbound-loads/reservations")
async def inbound_load_reservations(user: dict = Depends(get_current_user)):
    rows = await db.inbound_loads.find(
        {"status": {"$in": ACTIVE_STATUSES}},
        {"_id": 0, "poId": 1, "items": 1},
    ).to_list(5000)
    result: dict[str, dict[str, float]] = {}
    for row in rows:
        po_map = result.setdefault(str(row.get("poId") or ""), {})
        for item in row.get("items", []):
            product_id = str(item.get("productId") or "")
            po_map[product_id] = po_map.get(product_id, 0.0) + float(item.get("qty", 0) or 0)
    return result


@router.post("/inbound-loads")
async def create_inbound_load(body: InboundLoadCreate, user: dict = Depends(require_write)):
    if not body.poId.strip():
        raise HTTPException(status_code=400, detail="Pilih PO untuk membuat antrian bongkar")
    if not body.polisi.strip():
        raise HTTPException(status_code=400, detail="Nomor polisi kendaraan wajib diisi")
    if body.weighingForm and (body.grossWeight <= 0 or body.grossMin <= 0 or body.grossMax <= 0):
        raise HTTPException(status_code=400, detail="Rata-rata bruto serta rentang timbang wajib diisi")
    if body.weighingForm and not body.grossMin <= body.grossWeight <= body.grossMax:
        raise HTTPException(status_code=400, detail="Rata-rata bruto harus berada di dalam rentang timbang")

    product_ids = [item.productId for item in body.items]
    async with operation_guard(lock_keys([f"po:{body.poId}"], product_lock_keys(product_ids))):
        po = await _load_po(body.poId)
        po_items = {str(item.get("productId") or ""): item for item in po.get("items", [])}
        reserved = await _active_reserved(body.poId)

        seen: set[str] = set()
        stored_items = []
        for item in body.items:
            if item.productId in seen:
                raise HTTPException(status_code=400, detail="Produk yang sama tidak boleh muncul dua kali pada satu kendaraan")
            seen.add(item.productId)
            po_item = po_items.get(item.productId)
            if not po_item:
                raise HTTPException(status_code=400, detail="Produk kendaraan tidak tercantum pada PO")
            ordered = float(po_item.get("qty", 0) or 0)
            received = float(po_item.get("receivedQty", 0) or 0)
            pending = float(reserved.get(item.productId, 0) or 0)
            available = max(ordered - received - pending, 0)
            if float(item.qty) > available + EPS:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Jumlah kendaraan untuk {po_item.get('name', 'produk')} melebihi sisa yang dapat dijadwalkan "
                        f"({available:g} {po_item.get('unit', '')})."
                    ),
                )
            stored_items.append({
                "productId": item.productId,
                "sku": po_item.get("sku", ""),
                "name": po_item.get("name", ""),
                "unit": po_item.get("unit", ""),
                "qty": float(item.qty),
                "stackCode": item.stackCode.strip().upper(),
                "exp": item.exp.strip(),
                "channel": item.channel or po_item.get("channel", "KOM"),
            })

        today = operational_now().strftime("%Y%m%d")
        number = await next_sequence(f"inbound-load:{today}")
        load_no = f"PB-{today}-{number:03d}"
        now = now_iso()
        doc = {
            "id": new_id(),
            "loadNo": load_no,
            "poId": po["id"],
            "poNo": po.get("no", ""),
            "party": po.get("supplier", ""),
            "polisi": body.polisi.strip().upper(),
            "driver": body.driver.strip(),
            "items": stored_items,
            "status": "Menunggu Bongkar",
            "keterangan": body.keterangan.strip(),
            "weighingForm": bool(body.weighingForm),
            "grossWeight": float(body.grossWeight or 0),
            "grossMin": float(body.grossMin or 0),
            "grossMax": float(body.grossMax or 0),
            "unloadingFeeChargeMode": _normalize_unloading_fee_mode(body.unloadingFeeChargeMode),
            "sourceType": str(po.get("sourceType") or ""),
            "moveInPlottingId": str(po.get("moveInPlottingId") or ""),
            "moveInScope": str(po.get("moveInScope") or ""),
            "createdAt": now,
            "createdBy": user.get("name", ""),
            "history": [{
                "time": now,
                "status": "Menunggu Bongkar",
                "by": user.get("name", ""),
                "note": "Kendaraan didaftarkan; belum mengubah stok atau penerimaan PO.",
            }],
        }
        await db.inbound_loads.insert_one(dict(doc))
        return doc


@router.post("/inbound-loads/{load_id}/start")
async def start_inbound_load(
    load_id: str,
    body: InboundStartInput | None = None,
    user: dict = Depends(require_write),
):
    user_key = _unloading_user_key(user)
    now = operational_now()
    requested_start = str((body.actualStartAt if body else "") or "").strip()
    reason = str((body.reason if body else "") or "").strip()
    is_backdated = bool(requested_start)

    if is_backdated:
        if canonical_role(user.get("role")) not in {ROLE_SUPERADMIN, ROLE_ADMIN}:
            raise HTTPException(status_code=403, detail="Waktu mulai aktual hanya dapat diubah oleh Superadmin atau Admin Operasional")
        if len(reason) < 3:
            raise HTTPException(status_code=400, detail="Alasan penggunaan waktu mulai aktual minimal 3 karakter")
        try:
            started = datetime.fromisoformat(requested_start.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Format waktu mulai aktual tidak valid") from exc
        if started.tzinfo is None:
            started = started.replace(tzinfo=now.tzinfo)
        else:
            started = started.astimezone(now.tzinfo)
        if started > now:
            raise HTTPException(status_code=400, detail="Waktu mulai aktual tidak boleh berada di masa depan")
        if started.date() < historical_backdate_min_date(now, user):
            raise HTTPException(
                status_code=400,
                detail=f"Backdate waktu mulai bongkar hanya diizinkan maksimal {historical_backdate_label(user)} ke belakang",
            )
    else:
        started = now

    # Lock hanya kendaraan yang sedang diubah. Jangan lock per akun: di lapangan
    # satu operator dapat mengawasi beberapa kendaraan bongkar secara paralel.
    async with operation_guard([f"inbound-load:{load_id}"]):
        load = await db.inbound_loads.find_one({"id": load_id}, {"_id": 0})
        if not load:
            raise HTTPException(status_code=404, detail="Kendaraan penerimaan tidak ditemukan")
        if load.get("status") != "Menunggu Bongkar":
            raise HTTPException(status_code=409, detail="Kendaraan tidak lagi berstatus Menunggu Bongkar")

        session_id = new_id()
        vehicle_session_key = f"inbound-vehicle:{load_id}:{user_key}"
        recorded_at = now_iso()
        session = {
            "id": session_id,
            "status": "BERJALAN",
            "startedAt": started.isoformat(),
            "startedBy": user.get("name", ""),
            # Kunci sesi dibuat unik per kendaraan agar sesi bongkar kendaraan
            # tidak dianggap sebagai sesi bongkar manual milik akun yang sama.
            "startedByKey": vehicle_session_key,
            "startedByUserKey": user_key,
            "vehicleSessionKey": vehicle_session_key,
            "sessionType": "INBOUND_VEHICLE",
            "createdAt": recorded_at,
            "inboundLoadId": load_id,
            "startTimeSource": "BACKDATED_ACTUAL" if is_backdated else "SYSTEM",
            "actualStartReason": reason if is_backdated else "",
            "actualStartRecordedAt": recorded_at if is_backdated else "",
            "actualStartRecordedBy": user.get("name", "") if is_backdated else "",
        }
        await db.unloading_sessions.insert_one(dict(session))
        event_note = (
            f"Mulai bongkar · waktu aktual {started.strftime('%d-%m-%Y %H:%M')} · alasan: {reason}"
            if is_backdated else
            "Mulai bongkar"
        )
        event = {
            "time": recorded_at,
            "status": "Sedang Bongkar",
            "by": user.get("name", ""),
            "note": event_note,
            "actualTime": started.isoformat() if is_backdated else "",
            "timeSource": "BACKDATED_ACTUAL" if is_backdated else "SYSTEM",
        }
        update_fields = {
            "status": "Sedang Bongkar",
            "startedAt": started.isoformat(),
            "startedBy": user.get("name", ""),
            "unloadingSessionId": session_id,
            "startTimeSource": "BACKDATED_ACTUAL" if is_backdated else "SYSTEM",
        }
        if is_backdated:
            update_fields.update({
                "actualStartReason": reason,
                "actualStartRecordedAt": recorded_at,
                "actualStartRecordedBy": user.get("name", ""),
            })
        result = await db.inbound_loads.update_one(
            {"id": load_id, "status": "Menunggu Bongkar"},
            {"$set": update_fields, "$push": {"history": event}},
        )
        if result.matched_count == 0:
            await db.unloading_sessions.delete_one({"id": session_id})
            raise HTTPException(status_code=409, detail="Status kendaraan berubah. Muat ulang halaman.")
        return {
            **load,
            **update_fields,
            "history": list(load.get("history") or []) + [event],
        }


@router.post("/inbound-loads/{load_id}/cancel")
async def cancel_inbound_load(load_id: str, body: InboundCancelInput, user: dict = Depends(require_write)):
    async with operation_guard([f"inbound-load:{load_id}"]):
        load = await db.inbound_loads.find_one({"id": load_id}, {"_id": 0})
        if not load:
            raise HTTPException(status_code=404, detail="Kendaraan penerimaan tidak ditemukan")
        if load.get("status") == "Selesai":
            raise HTTPException(status_code=400, detail="Penerimaan sudah selesai. Gunakan Koreksi Operasional untuk reversal.")
        if load.get("status") == "Dibatalkan":
            raise HTTPException(status_code=409, detail="Kendaraan ini sudah dibatalkan")
        if load.get("status") not in ACTIVE_STATUSES:
            raise HTTPException(status_code=409, detail="Status kendaraan tidak dapat dibatalkan")

        now = now_iso()
        session_id = str(load.get("unloadingSessionId") or "")
        if session_id:
            await db.unloading_sessions.update_one(
                {"id": session_id, "status": "BERJALAN"},
                {"$set": {"status": "DIBATALKAN", "cancelledAt": now, "cancelledBy": user.get("name", "")}},
            )
        event = {"time": now, "status": "Dibatalkan", "by": user.get("name", ""), "note": body.reason.strip()}
        await db.inbound_loads.update_one(
            {"id": load_id, "status": {"$in": ACTIVE_STATUSES}},
            {"$set": {
                "status": "Dibatalkan",
                "cancelledAt": now,
                "cancelledBy": user.get("name", ""),
                "cancelReason": body.reason.strip(),
            }, "$push": {"history": event}},
        )
        return {**load, "status": "Dibatalkan", "cancelledAt": now, "cancelledBy": user.get("name", ""), "cancelReason": body.reason.strip()}


@router.post("/inbound-loads/{load_id}/complete")
async def complete_inbound_load(load_id: str, body: InboundLoadComplete, user: dict = Depends(require_write)):
    load = await db.inbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Kendaraan penerimaan tidak ditemukan")
    if load.get("status") != "Sedang Bongkar":
        raise HTTPException(status_code=409, detail="Kendaraan harus berstatus Sedang Bongkar")

    planned = {str(item.get("productId") or ""): item for item in load.get("items", [])}
    product_ids = list(planned)
    async with operation_guard(lock_keys([f"inbound-load:{load_id}", f"po:{load.get('poId', '')}"], product_lock_keys(product_ids))):
        load = await db.inbound_loads.find_one({"id": load_id}, {"_id": 0})
        if not load or load.get("status") != "Sedang Bongkar":
            raise HTTPException(status_code=409, detail="Status kendaraan berubah. Muat ulang halaman.")

        completion_map = {item.productId: item for item in body.items}
        raw_po = await db.purchase_orders.find_one({"id": str(load.get("poId") or "")}, {"_id": 0}) or {}
        is_move_in = str(raw_po.get("sourceType") or load.get("sourceType") or "").upper() == "MOVE_IN" or bool(raw_po.get("moveInPlottingId") or load.get("moveInPlottingId"))
        po_items_by_id = {str(item.get("productId") or ""): item for item in raw_po.get("items", [])}
        other_reserved = await _active_reserved(str(load.get("poId") or ""), exclude_id=load_id)
        product_rows = await db.products.find({"id": {"$in": product_ids}}, {"_id": 0}).to_list(len(product_ids) or 1)
        products_by_id = {str(row.get("id") or ""): row for row in product_rows}
        receipt_items = []
        stored_actual = []
        total_actual = 0.0
        started_minutes = _started_minutes(str(load.get("startedAt") or ""))
        current_now = operational_now()
        try:
            started_at = datetime.fromisoformat(str(load.get("startedAt") or "").replace("Z", "+00:00"))
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=current_now.tzinfo)
            else:
                started_at = started_at.astimezone(current_now.tzinfo)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="Waktu mulai bongkar kendaraan tidak valid. Batalkan sesi dan mulai kembali.") from exc

        requested_completed = str(body.actualCompletedAt or "").strip()
        completion_reason = str(body.actualCompletionReason or "").strip()
        historical_start = started_at.date() < current_now.date()
        if requested_completed:
            if canonical_role(user.get("role")) not in {ROLE_SUPERADMIN, ROLE_ADMIN}:
                raise HTTPException(status_code=403, detail="Waktu selesai aktual hanya dapat diubah oleh Superadmin atau Admin Operasional")
            if len(completion_reason) < 3:
                raise HTTPException(status_code=400, detail="Alasan waktu selesai aktual minimal 3 karakter")
            try:
                completed_at = datetime.fromisoformat(requested_completed.replace("Z", "+00:00"))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Format waktu selesai aktual tidak valid") from exc
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=current_now.tzinfo)
            else:
                completed_at = completed_at.astimezone(current_now.tzinfo)
            if completed_at > current_now:
                raise HTTPException(status_code=400, detail="Waktu selesai aktual tidak boleh berada di masa depan")
            if completed_at < started_at:
                raise HTTPException(status_code=400, detail="Waktu selesai aktual tidak boleh lebih awal dari waktu mulai bongkar")
            if completed_at.date() != started_at.date():
                raise HTTPException(status_code=400, detail="Untuk penerimaan historis, waktu mulai dan selesai harus pada tanggal operasional yang sama")
            if completed_at.date() < historical_backdate_min_date(current_now, user):
                raise HTTPException(
                    status_code=400,
                    detail=f"Penerimaan historis hanya dapat dicatat maksimal {historical_backdate_label(user)} ke belakang",
                )
        else:
            if historical_start:
                raise HTTPException(status_code=400, detail="Isi waktu selesai aktual untuk penerimaan yang dimulai pada tanggal sebelumnya")
            completed_at = current_now
        completed_minutes = completed_at.hour * 60 + completed_at.minute

        for product_id, planned_item in planned.items():
            actual = completion_map.get(product_id)
            if not actual:
                continue
            product = products_by_id.get(product_id)
            if not product:
                raise HTTPException(status_code=404, detail=f"Master produk {planned_item.get('name', '')} tidak ditemukan")

            intact_good = float(actual.goodQty or 0)
            damaged_full = float(actual.damagedQty or 0)
            short_bag_count = int(actual.shortBagCount or 0)
            short_actual_kg = float(actual.shortBagActualWeightKg or 0)
            damaged_package_count = int(actual.damagedPackageCount or 0)
            damaged_actual_kg = float(actual.damagedActualWeightKg or 0)
            rice_50kg = is_rice_50kg_product(product)
            unit_weight_kg = float(product.get("weight", 0) or 0)
            weight_based_kg = str(product.get("measureUnit") or "kg").strip().lower() == "kg" and unit_weight_kg > 0

            if short_bag_count > 0 and not rice_50kg:
                raise HTTPException(status_code=400, detail=f"Karung tidak utuh lama hanya dapat digunakan untuk beras 50 kg: {planned_item.get('name', 'produk')}")
            if short_bag_count == 0 and short_actual_kg > EPS:
                raise HTTPException(status_code=400, detail=f"Isi jumlah karung tidak utuh untuk {planned_item.get('name', 'produk')}")

            short_expected_kg = float(short_bag_count) * 50.0
            if short_actual_kg > short_expected_kg + EPS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Berat aktual karung tidak utuh {planned_item.get('name', 'beras')} melebihi berat seharusnya {short_expected_kg:g} kg",
                )

            if damaged_package_count > 0 and not weight_based_kg:
                raise HTTPException(status_code=400, detail=f"BS kurang timbang hanya dapat digunakan untuk produk berbasis kg: {planned_item.get('name', 'produk')}")
            if damaged_package_count == 0 and damaged_actual_kg > EPS:
                raise HTTPException(status_code=400, detail=f"Isi jumlah kemasan BS untuk {planned_item.get('name', 'produk')}")
            damaged_expected_kg = float(damaged_package_count) * unit_weight_kg
            if damaged_package_count > 0 and damaged_actual_kg <= EPS:
                raise HTTPException(status_code=400, detail=f"Isi berat aktual BS {planned_item.get('name', 'produk')}")
            if damaged_actual_kg > damaged_expected_kg + EPS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Berat aktual BS {planned_item.get('name', 'produk')} melebihi berat seharusnya {damaged_expected_kg:g} kg",
                )

            # Dokumen menghitung jumlah kemasan fisik yang datang. Saldo stok menghitung
            # berat aktual sebagai ekuivalen pack untuk kemasan kurang timbang.
            document_total = intact_good + damaged_full + float(short_bag_count) + float(damaged_package_count)
            physical_good = intact_good + (short_actual_kg / 50.0 if rice_50kg and short_bag_count > 0 else 0.0)
            physical_damaged = damaged_full + (damaged_actual_kg / unit_weight_kg if damaged_package_count > 0 and unit_weight_kg > 0 else 0.0)
            physical_total = physical_good + physical_damaged
            legacy_shortage_weight_kg = max(short_expected_kg - short_actual_kg, 0.0) if rice_50kg else 0.0
            damaged_shortage_weight_kg = max(damaged_expected_kg - damaged_actual_kg, 0.0) if damaged_package_count > 0 else 0.0
            shortage_weight_kg = legacy_shortage_weight_kg + damaged_shortage_weight_kg

            if document_total <= EPS:
                continue
            planned_qty = float(planned_item.get("qty", 0) or 0)
            variance_qty = document_total - planned_qty
            variance_status = "SESUAI"
            if variance_qty < -EPS:
                variance_status = "KURANG_KIRIM"
            elif variance_qty > EPS:
                variance_status = "LEBIH_KIRIM"

            if abs(variance_qty) > EPS and is_move_in and len(actual.discrepancyReason.strip()) < 3:
                raise HTTPException(
                    status_code=400,
                    detail=f"Isi alasan selisih penerimaan {planned_item.get('name', 'produk')} ({'kurang' if variance_qty < 0 else 'lebih'} {abs(variance_qty):g} {planned_item.get('unit', '')})",
                )

            if document_total > planned_qty + EPS:
                if not is_move_in:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Total dokumen {planned_item.get('name', 'produk')} melebihi rencana kendaraan ({planned_qty:g} {planned_item.get('unit', '')})",
                    )
                po_item = po_items_by_id.get(product_id, {})
                ordered = float(po_item.get("qty", 0) or 0)
                received = float(po_item.get("receivedQty", 0) or 0)
                pending_other = float(other_reserved.get(product_id, 0) or 0)
                available_for_this_vehicle = max(ordered - received - pending_other, 0.0)
                if document_total > available_for_this_vehicle + EPS:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Lebih kirim {planned_item.get('name', 'produk')} melebihi sisa plotting yang tersedia "
                            f"({available_for_this_vehicle:g} {planned_item.get('unit', '')}). Koreksi plotting terlebih dahulu."
                        ),
                    )

            if started_minutes is None:
                raise HTTPException(status_code=409, detail="Waktu mulai bongkar kendaraan tidak valid. Batalkan sesi dan mulai kembali.")
            if started_minutes >= 16 * 60:
                # Biaya bongkar dihitung dari jumlah kemasan yang ditangani,
                # termasuk karung tidak utuh, bukan ekuivalen stok fisiknya.
                overtime = document_total
            elif completed_minutes < 16 * 60:
                overtime = 0.0
            else:
                if actual.overtimeQty is None:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Isi jumlah {planned_item.get('name', 'produk')} yang dibongkar setelah pukul 16.00.",
                    )
                overtime = float(actual.overtimeQty)
            if overtime > document_total + EPS:
                raise HTTPException(status_code=400, detail=f"Jumlah setelah 16.00 {planned_item.get('name', 'produk')} tidak boleh melebihi total dokumen")
            normal = max(document_total - overtime, 0)

            stack_code = actual.stackCode.strip().upper() or str(planned_item.get("stackCode") or "").strip().upper()
            receipt_items.append(ReceiptItemInput(
                productId=product_id,
                qty=physical_total,
                goodQty=physical_good,
                damagedQty=physical_damaged,
                poReceivedQty=document_total,
                shortBagCount=short_bag_count,
                shortBagActualWeightKg=short_actual_kg,
                damagedPackageCount=damaged_package_count,
                damagedActualWeightKg=damaged_actual_kg,
                shortageClaimReason=actual.shortageClaimReason.strip() or ("Kemasan rusak / kurang timbang saat pembongkaran" if shortage_weight_kg > EPS else ""),
                normalQtyBefore1600=normal,
                exp=actual.exp.strip() or str(planned_item.get("exp") or ""),
                stackCode=stack_code,
                channel=actual.channel or str(planned_item.get("channel") or ""),
            ))
            stored_actual.append({
                "productId": product_id,
                "sku": planned_item.get("sku", ""),
                "name": planned_item.get("name", ""),
                "unit": planned_item.get("unit", ""),
                "plannedQty": planned_qty,
                "goodQty": physical_good,
                "intactGoodQty": intact_good,
                "damagedQty": physical_damaged,
                "damagedFullQty": damaged_full,
                "damagedPackageCount": damaged_package_count,
                "damagedActualWeightKg": damaged_actual_kg,
                "damagedExpectedWeightKg": damaged_expected_kg,
                "damagedShortageWeightKg": damaged_shortage_weight_kg,
                "shortBagCount": short_bag_count,
                "shortBagActualWeightKg": short_actual_kg,
                "shortBagExpectedWeightKg": short_expected_kg,
                "shortageClaimWeightKg": shortage_weight_kg,
                "shortageClaimReason": actual.shortageClaimReason.strip() or ("Kemasan rusak / kurang timbang saat pembongkaran" if shortage_weight_kg > EPS else ""),
                "physicalActualQty": physical_total,
                "documentActualQty": document_total,
                "actualQty": physical_total,
                "varianceQty": variance_qty,
                "varianceStatus": variance_status,
                "discrepancyReason": actual.discrepancyReason.strip(),
                "overtimeQty": overtime,
                "normalQty": normal,
                "stackCode": stack_code,
                "exp": actual.exp.strip() or str(planned_item.get("exp") or ""),
                "channel": actual.channel or str(planned_item.get("channel") or ""),
            })
            total_actual += document_total

        if total_actual <= EPS:
            raise HTTPException(status_code=400, detail="Isi minimal satu jumlah aktual penerimaan. Jika kendaraan tidak jadi bongkar, gunakan Batalkan.")

        session_id = str(load.get("unloadingSessionId") or "")
        if not session_id:
            raise HTTPException(status_code=409, detail="Sesi bongkar kendaraan tidak ditemukan")
        session = await db.unloading_sessions.find_one(
            {"id": session_id, "status": "BERJALAN"},
            {"_id": 0},
        )
        if not session:
            raise HTTPException(status_code=409, detail="Sesi bongkar kendaraan tidak aktif")
        original_session_key = str(
            session.get("vehicleSessionKey")
            or session.get("startedByKey")
            or f"inbound-vehicle:{load_id}:{_unloading_user_key(user)}"
        )
        # receive_stock tetap memakai validasi kepemilikan sesi. Kunci sesi
        # dipinjam hanya selama penyelesaian transaksi lalu otomatis ditutup.
        await db.unloading_sessions.update_one(
            {"id": session_id, "status": "BERJALAN"},
            {"$set": {"startedByKey": _unloading_user_key(user)}},
        )

        receipt_body = ReceiptInput(
            poId=str(load.get("poId") or ""),
            items=receipt_items,
            party=str(load.get("party") or ""),
            ref=str(load.get("poNo") or ""),
            polisi=str(load.get("polisi") or ""),
            keterangan=(body.note.strip() or str(load.get("keterangan") or "")),
            weighingForm=bool(load.get("weighingForm")),
            grossWeight=float(load.get("grossWeight", 0) or 0),
            grossMin=float(load.get("grossMin", 0) or 0),
            grossMax=float(load.get("grossMax", 0) or 0),
            unloadingFeeChargeMode=_normalize_unloading_fee_mode(load.get("unloadingFeeChargeMode")),
            unloadingSessionId=session_id,
            inboundLoadId=load_id,
            operationalAt=completed_at.isoformat() if requested_completed else "",
        )
        try:
            result = await receive_stock(receipt_body, user)
            result = await enrich_receipt_result(receipt_body, result)
            await record_receipt_lots(receipt_body, result)
        except Exception:
            # Jika validasi/penyimpanan gagal, kembalikan identitas sesi ke
            # kendaraan agar tidak mengunci sesi bongkar manual akun tersebut.
            await db.unloading_sessions.update_one(
                {"id": session_id, "status": "BERJALAN"},
                {"$set": {"startedByKey": original_session_key}},
            )
            raise

        cost_keys = ("labor", "daily", "warehouse", "total", "chargeable", "baseTotal", "overtimeTotal", "holidayTotal", "holidayOvertimeTotal")
        unloading_cost = {key: 0.0 for key in cost_keys}
        unloading_groups: set[str] = set()
        for transaction in result.get("transactions", []):
            fee = transaction.get("unloading_cost") or {}
            for key in cost_keys:
                unloading_cost[key] += float(fee.get(key, 0) or 0)
            group = str(transaction.get("unloading_group") or "").strip()
            if group:
                unloading_groups.add(group)
        unloading_cost["groups"] = sorted(unloading_groups)

        recorded_at = now_iso()
        completed_value = completed_at.isoformat() if requested_completed else recorded_at
        event_note = body.note.strip() or "Bongkar selesai"
        if requested_completed:
            event_note = f"{event_note} · waktu selesai aktual {completed_at.strftime('%d-%m-%Y %H:%M')} · alasan: {completion_reason}"
        event = {
            "time": recorded_at,
            "actualTime": completed_value if requested_completed else "",
            "timeSource": "BACKDATED_ACTUAL" if requested_completed else "SYSTEM",
            "status": "Selesai",
            "by": user.get("name", ""),
            "note": event_note,
        }
        completed_load = {
            **load,
            "status": "Selesai",
            "completedAt": completed_value,
            "completedBy": user.get("name", ""),
            "operationId": result.get("operationId", ""),
            "actualItems": stored_actual,
            "shortageClaims": result.get("shortageClaims", []),
            "unloadingCost": unloading_cost,
            "completionTimeSource": "BACKDATED_ACTUAL" if requested_completed else "SYSTEM",
            "actualCompletionReason": completion_reason if requested_completed else "",
            "actualCompletionRecordedAt": recorded_at if requested_completed else "",
            "actualCompletionRecordedBy": user.get("name", "") if requested_completed else "",
        }
        await db.inbound_loads.update_one(
            {"id": load_id, "status": "Sedang Bongkar"},
            {"$set": {
                "status": "Selesai",
                "completedAt": completed_value,
                "completedBy": user.get("name", ""),
                "operationId": result.get("operationId", ""),
                "actualItems": stored_actual,
                "shortageClaims": result.get("shortageClaims", []),
                "unloadingCost": unloading_cost,
                "completionTimeSource": "BACKDATED_ACTUAL" if requested_completed else "SYSTEM",
                "actualCompletionReason": completion_reason if requested_completed else "",
                "actualCompletionRecordedAt": recorded_at if requested_completed else "",
                "actualCompletionRecordedBy": user.get("name", "") if requested_completed else "",
            }, "$push": {"history": event}},
        )
        return {
            "load": completed_load,
            "operationId": result.get("operationId", ""),
            "purchaseOrder": result.get("purchaseOrder"),
            "transactions": result.get("transactions", []),
            "shortageClaims": result.get("shortageClaims", []),
        }
