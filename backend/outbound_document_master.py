import asyncio
import re
from collections import defaultdict
from typing import List, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.server import db, get_current_user, new_id, now_iso, normalize_channel, require_write
from backend.outbound_flow import PARTIAL_DOCUMENT_TYPES, _doc_key, _document_type, _so_balance, _balance_from_master, _validate_pack_qty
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
    user: dict = Depends(get_current_user),
):
    if not has_role_permission(user.get("role"), "mainInventory"):
        raise HTTPException(403, "Akses Gudang Utama tidak diizinkan")
    query = master_filter(documentType, q)
    masters, total = await asyncio.gather(
        db.outbound_documents.find(query, {"_id": 0}).sort(MASTER_SORT)
        .skip((page - 1) * pageSize).limit(pageSize).to_list(pageSize),
        db.outbound_documents.count_documents(query),
    )
    return {"items": await batch_balances(masters, bounded=True), "total": total}


@router.post("/outbound-document-masters")
async def create_outbound_document_master(body: OutboundMasterCreateInput, user: dict = Depends(require_write)):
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
