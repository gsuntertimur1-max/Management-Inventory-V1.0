import asyncio
import re
from collections import defaultdict
from typing import List, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.server import db, get_current_user, new_id, now_iso, normalize_channel, require_write, require_master_write
from backend.outbound_flow import PARTIAL_DOCUMENT_TYPES, _doc_key, _document_type, _so_balance, _balance_from_master, _validate_pack_qty, ensure_document_not_retired, CLOSED_DOCUMENT_STATES, _so_usage, DocumentNumberCorrectionInput, correct_linked_number_under_document_lock
from backend.role_four_config import has_role_permission

router = APIRouter(prefix="/api")

PROCESS_SCOPES = {"REBAGGING", "REPROSES"}


class OutboundMasterItemInput(BaseModel):
    productId: str
    orderedQty: float = Field(gt=0, allow_inf_nan=False)
    inputMode: Literal["QTY", "WEIGHT"] = "QTY"
    inputValue: float = Field(gt=0, allow_inf_nan=False)


class OutboundMasterCreateInput(BaseModel):
    documentType: Literal["SO", "TM", "CT", "ND", "MEMO"]
    documentNo: str = Field(min_length=2, max_length=150)
    documentDate: str = Field(default="", max_length=20)
    party: str = Field(min_length=2, max_length=200)
    items: List[OutboundMasterItemInput] = Field(min_length=1, max_length=100)
    transferScope: Literal["", "LOKAL", "REGIONAL", "NASIONAL", "REBAGGING", "REPROSES"] = ""
    processMoNo: str = Field(default="", max_length=100)
    note: str = Field(default="", max_length=500)


MASTER_SORT = [("documentDate", -1), ("createdAt", -1), ("_id", -1)]
USAGE_PROJECTION = {"_id": 0, "document_type": 1, "ref": 1, "documents": 1, "status": 1,
                    "items.documentNo": 1, "items.productId": 1, "items.qty": 1}
COUNTED_STATUSES = {"Menunggu", "Sedang Dimuat", "Selesai"}


def master_keys(masters):
    keys = set()
    for master in masters:
        number = _doc_key(master.get("documentNo"))
        try:
            kind = _document_type(number)
        except HTTPException:
            continue
        if master.get("documentNo") == number and master.get("documentType") == kind:
            keys.add((kind, number))
    return keys


def collect_usage(loads, keys):
    """Match _so_usage: same document type, linked ref, item ownership and status."""
    usage = defaultdict(lambda: defaultdict(lambda: {"completedQty": 0.0, "reservedQty": 0.0}))
    for load in loads:
        status = load.get("status")
        if status not in COUNTED_STATUSES:
            continue
        kind = load.get("document_type")
        refs = {str(value).upper().removesuffix("\n") for value in [load.get("ref"), *(load.get("documents") or [])] if value}
        linked = {(kind, ref) for ref in refs} & keys
        if not linked:
            continue
        fallback = _doc_key(load.get("ref"))
        field = "completedQty" if status == "Selesai" else "reservedQty"
        for item in load.get("items", []):
            target = (kind, _doc_key(item.get("documentNo") or fallback))
            product_id = str(item.get("productId") or "")
            if target in linked and product_id:
                usage[target][product_id][field] += float(item.get("qty", 0) or 0)
    return usage


async def batch_balances(masters, *, bounded=False):
    keys = master_keys(masters)
    if not keys:
        return []
    query = {"document_type": {"$in": sorted({kind for kind, _ in keys})},
             "status": {"$in": sorted(COUNTED_STATUSES)}}
    if bounded:
        regex = "^(?:" + "|".join(re.escape(number) for number in sorted({number for _, number in keys})) + ")$"
        query["$or"] = [{field: {"$regex": regex, "$options": "i"}} for field in ("ref", "documents")]
    loads = await db.outbound_loads.find(query, USAGE_PROJECTION).to_list(None)
    usage = collect_usage(loads, keys)
    return [_balance_from_master(master, usage.get((master.get("documentType"), master.get("documentNo")), {}))
            for master in masters if (master.get("documentType"), master.get("documentNo")) in keys]


def master_filter(document_type, q):
    condition = {"documentType": document_type} if document_type != "SEMUA" else {}
    if q.strip():
        literal = re.escape(q.strip())
        condition["$or"] = [{field: {"$regex": literal, "$options": "i"}}
                            for field in ("documentNo", "party", "documentType", "transferScope", "processMoNo",
                                          "items.name", "items.sku")]
    return condition


@router.get("/outbound-document-masters")
async def list_outbound_document_masters(user: dict = Depends(get_current_user)):
    docs = await db.outbound_documents.find({}, {"_id": 0}).sort(MASTER_SORT).to_list(2000)
    return await batch_balances(docs)


@router.get("/outbound-document-masters/page")
async def list_outbound_document_page(
    page: int = Query(1, ge=1),
    pageSize: int = Query(10, ge=1, le=50),
    documentType: Literal["SEMUA", "SO", "TM", "CT", "ND", "MEMO"] = "SEMUA",
    q: str = Query("", max_length=200),
    lifecycle: Literal["SEMUA", "AKTIF", "ARSIP"] = "SEMUA",
    user: dict = Depends(get_current_user),
):
    if not has_role_permission(user.get("role"), "mainInventory"):
        raise HTTPException(403, "Akses Gudang Utama tidak diizinkan")
    query = master_filter(documentType, q)
    if lifecycle == "AKTIF":
        query["documentLifecycle"] = {"$nin": sorted(CLOSED_DOCUMENT_STATES)}
    elif lifecycle == "ARSIP":
        query["documentLifecycle"] = {"$in": sorted(CLOSED_DOCUMENT_STATES)}
    masters, total = await asyncio.gather(
        db.outbound_documents.find(query, {"_id": 0}).sort(MASTER_SORT)
        .skip((page - 1) * pageSize).limit(pageSize).to_list(pageSize),
        db.outbound_documents.count_documents(query),
    )
    return {"items": await batch_balances(masters, bounded=True), "total": total}


@router.post("/outbound-document-masters")
async def create_outbound_document_master(body: OutboundMasterCreateInput, user: dict = Depends(require_write)):
    from backend.operational_guards import operation_guard, document_lock_keys
    async with operation_guard(document_lock_keys([body.documentNo])):
        return await _create_outbound_document_master(body, user)


async def _create_outbound_document_master(body: OutboundMasterCreateInput, user: dict):
    document_no = _doc_key(body.documentNo)
    detected_type = _document_type(document_no)
    if detected_type != body.documentType:
        expected = {"SO": "SO/", "TM": "TM", "CT": "CT", "ND": "ND", "MEMO": "MEMO"}[body.documentType]
        raise HTTPException(status_code=400, detail=f"Nomor dokumen harus sesuai jenis {body.documentType} (awalan {expected})")

    if body.documentType not in PARTIAL_DOCUMENT_TYPES:
        raise HTTPException(status_code=400, detail="Jenis dokumen tidak mendukung outstanding")

    existing = await db.outbound_documents.find_one(
        {"documentNo": document_no, "documentType": body.documentType},
        {"_id": 0},
    )
    if existing:
        raise HTTPException(status_code=409, detail=f"{body.documentType} {document_no} sudah terdaftar")

    await ensure_document_not_retired(document_no)
    transfer_scope = body.transferScope.strip().upper()
    process_mo_no = body.processMoNo.strip().upper()
    if body.documentType == "TM":
        if not transfer_scope:
            raise HTTPException(status_code=400, detail="Pilih cakupan Transfer Move")
        if transfer_scope in PROCESS_SCOPES and not process_mo_no:
            raise HTTPException(status_code=400, detail="Nomor MO wajib diisi untuk TM Rebagging/Reproses")
    else:
        transfer_scope = ""
        process_mo_no = ""

    seen = set()
    items = []
    for row in body.items:
        if row.productId in seen:
            raise HTTPException(status_code=400, detail="Produk yang sama tidak boleh muncul dua kali dalam satu dokumen")
        seen.add(row.productId)
        product = await db.products.find_one({"id": row.productId}, {"_id": 0})
        if not product:
            raise HTTPException(status_code=404, detail="Produk dokumen tidak ditemukan")
        ordered = float(row.orderedQty)
        _validate_pack_qty(product, ordered)
        items.append({
            "productId": product["id"],
            "sku": product.get("sku", ""),
            "name": product.get("name", ""),
            "unit": product.get("unit", ""),
            "channel": normalize_channel(product.get("channel"), "KOM"),
            "orderedQty": ordered,
            "inputMode": row.inputMode,
            "inputValue": float(row.inputValue),
            "unitWeight": float(product.get("weight", 0) or 0),
        })

    now = now_iso()
    doc = {
        "id": new_id(),
        "documentNo": document_no,
        "documentType": body.documentType,
        "documentDate": body.documentDate.strip(),
        "party": body.party.strip(),
        "items": items,
        "transferScope": transfer_scope,
        "processMoNo": process_mo_no,
        "note": body.note.strip(),
        "createdAt": now,
        "createdBy": user.get("name", ""),
        "updatedAt": now,
        "updatedBy": user.get("name", ""),
        "source": "MASTER_PRELOAD",
    }
    await db.outbound_documents.insert_one(dict(doc))
    return await _so_balance(document_no)


class MasterAdminInput(BaseModel):
    action: Literal["NUMBER", "PARTY", "CANCEL"]
    documentNo: str = Field(min_length=2, max_length=150)
    expectedUpdatedAt: str = Field(default="", max_length=80)
    newDocumentNo: str = Field(default="", max_length=150)
    newParty: str = Field(default="", max_length=200)
    reason: str = Field(min_length=3, max_length=500)


def reference_filter(number, fields):
    value = {"$regex": f"^{re.escape(number)}$", "$options": "i"}
    return {"$or": [{field: value} for field in fields]}


LOAD_REFERENCE_FIELDS = ("ref", "documents", "items.documentNo", "request_document",
                         "document_links.no", "document_links.sourceDocumentNo",
                         "document_links.sourceDocumentNos", "document_links.sources.sourceDocumentNo",
                         "cancelled_documents", "cancellation_history.documents", "cancellation_history.items.documentNo")
SJ_REFERENCE_FIELDS = ("ref", "documents", "items.documentNo", "request_document")
TX_REFERENCE_FIELDS = ("ref", "source_document", "parent_document", "request_document")


async def has_document_references(number):
    rows = await asyncio.gather(
        db.outbound_loads.find_one(reference_filter(number, LOAD_REFERENCE_FIELDS), {"_id": 1}),
        db.surat_jalan.find_one(reference_filter(number, SJ_REFERENCE_FIELDS), {"_id": 1}),
        db.transactions.find_one(reference_filter(number, TX_REFERENCE_FIELDS), {"_id": 1}),
    )
    return any(rows)


def validate_closure(master, usage, active=False, linked=False):
    if active or any(float(row.get("reservedQty", 0) or 0) > 1e-9 for row in usage.values()):
        raise HTTPException(409, "Masih ada antrean atau pemuatan aktif. Selesaikan/batalkan pemuatan terlebih dahulu.")
    if linked:
        raise HTTPException(409, "Nomor sudah digunakan sebagai dokumen tautan. Gunakan koreksi penyelesaian dokumen.")
    ids = {str(row.get("productId") or "") for row in master.get("items", [])}
    if any(pid not in ids and float(row.get("completedQty", 0) or 0) > 1e-9 for pid, row in usage.items()):
        raise HTTPException(409, "Ada komoditi pemuatan di luar master. Selesaikan koreksi integritas dahulu.")
    items = []
    any_completed = False
    for row in master.get("items", []):
        ordered = float(row.get("orderedQty", 0) or 0)
        completed = float(usage.get(str(row.get("productId") or ""), {}).get("completedQty", 0) or 0)
        if completed > ordered + 1e-9:
            raise HTTPException(409, "Kuantitas selesai melebihi master. Koreksi integritas dahulu.")
        any_completed = any_completed or completed > 1e-9
        items.append({"productId": row.get("productId"), "sku": row.get("sku"), "name": row.get("name"),
                      "unit": row.get("unit"), "orderedQty": ordered, "completedQty": completed,
                      "closedRemainderQty": max(0.0, ordered - completed)})
    if not any(row["closedRemainderQty"] > 1e-9 for row in items):
        raise HTTPException(409, "Dokumen telah selesai penuh; tidak ada sisa yang dapat dibatalkan.")
    return ("DITUTUP" if any_completed else "DIBATALKAN"), items


@router.post("/outbound-document-masters/admin-correction")
async def admin_correct_master(body: MasterAdminInput, request: Request, user: dict = Depends(require_master_write)):
    from backend.operational_guards import idempotent_operation, document_lock_keys
    number = _doc_key(body.documentNo)
    new_number = _doc_key(body.newDocumentNo)
    if len(body.reason.strip()) < 3:
        raise HTTPException(400, "Alasan koreksi minimal 3 karakter")
    async def action():
        master = await db.outbound_documents.find_one({"documentNo": number}, {"_id": 0})
        if not master:
            raise HTTPException(404, "Dokumen induk tidak ditemukan")
        await ensure_document_not_retired(number, master)
        if str(master.get("updatedAt") or "") != body.expectedUpdatedAt:
            raise HTTPException(409, "Dokumen berubah. Perbarui daftar sebelum melakukan koreksi.")
        now = now_iso()
        event = {"id": new_id(), "action": body.action, "time": now, "by": user.get("name", ""),
                 "reason": body.reason.strip(), "documentNo": number}
        updates = {"updatedAt": now, "updatedBy": user.get("name", "")}
        if body.action == "NUMBER":
            if not new_number or number == new_number or _document_type(new_number) != master.get("documentType"):
                raise HTTPException(400, "Nomor baru wajib berbeda dan jenis dokumen harus sama")
            if await db.outbound_documents.find_one({"documentNo": new_number}, {"_id": 1}) or await has_document_references(new_number):
                raise HTTPException(409, "Nomor baru sudah digunakan")
            await ensure_document_not_retired(new_number)
            if await has_document_references(number):
                # Delegate existing linked-document correction, including SJ and
                # transaction snapshots, under the same document + product locks.
                anchor = await db.outbound_loads.find_one(
                    {"$and": [{"status": {"$in": ["Menunggu", "Sedang Dimuat", "Selesai"]}},
                              {"$or": [{field: number} for field in ("ref", "documents", "items.documentNo")]}]},
                    {"_id": 0, "id": 1})
                if not anchor or not anchor.get("id"):
                    raise HTTPException(409, "Hanya ada referensi historis/tautan tanpa pemuatan yang dapat dikoreksi. Periksa Koreksi Nomor di Pengeluaran.")
                return await correct_linked_number_under_document_lock(
                    anchor["id"], DocumentNumberCorrectionInput(oldDocumentNo=number, newDocumentNo=new_number, reason=body.reason), user)
            updates["documentNo"] = new_number
            event.update({"oldDocumentNo": number, "newDocumentNo": new_number})
        elif body.action == "PARTY":
            party = body.newParty.strip()
            if len(party) < 2 or party == str(master.get("party") or ""):
                raise HTTPException(400, "Penerima baru wajib berbeda dan minimal 2 karakter")
            if await has_document_references(number):
                raise HTTPException(409, "Dokumen memiliki riwayat pemuatan/SJ/transaksi. Perubahan penerima langsung tidak diizinkan agar dokumen historis tetap konsisten.")
            updates["party"] = party
            event.update({"oldParty": master.get("party", ""), "newParty": party})
        else:
            active, linked, usage = await asyncio.gather(
                db.outbound_loads.find_one({"$and": [{"status": {"$in": ["Menunggu", "Sedang Dimuat"]}}, reference_filter(number, ("ref", "documents", "items.documentNo"))]}, {"_id": 1}),
                db.outbound_loads.find_one(reference_filter(number, ["document_links.no"]), {"_id": 1}),
                _so_usage(number),
            )
            state, items = validate_closure(master, usage, bool(active), bool(linked))
            updates.update({"documentLifecycle": state, "closedAt": now, "closedBy": user.get("name", ""), "closureReason": body.reason.strip()})
            event.update({"newStatus": state, "items": items})
        result = await db.outbound_documents.update_one(
            {"id": master.get("id"), "documentNo": number, "updatedAt": master.get("updatedAt")},
            {"$set": updates, "$push": {"masterCorrectionHistory": event}},
        )
        if result.matched_count != 1:
            raise HTTPException(409, "Dokumen berubah selama koreksi. Muat ulang.")
        return {"ok": True, "documentNo": updates.get("documentNo", number), "event": event}
    return await idempotent_operation(request, user, "master-document-admin:" + number,
                                      document_lock_keys([number, new_number] if body.action == "NUMBER" else [number]), action)
