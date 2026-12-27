from collections import defaultdict
from datetime import datetime
import re
import random
from typing import List, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from backend.server import (
    db,
    get_current_user,
    max_suffix,
    new_id,
    next_sequence,
    now_iso,
    operational_now,
    require_write,
    require_admin,
    require_master_write,
    require_cost_view,
    ensure_channel_stock,
    normalize_channel,
    channel_balance,
    get_operational_location,
    has_role_permission,
)
from backend.stack_allocations import valid_stack_codes, allocate_stock_to_stack, decrease_stack_allocation, reconcile_product_allocations
from backend.fefo_selection import get_fefo_pick_guide, selection_requires_reason
from backend.stack_reservations import available_stack_qty
from backend.consignment_locations import normalize_consignment_stack_code
from backend.work_time_costs import handling_fee, holiday_from_settings, local_datetime, work_split

router = APIRouter(prefix="/api")


def _validate_pack_qty(product: dict, qty: float) -> None:
    if float(product.get("secondaryQty", 0) or 0) > 0 and abs(qty - round(qty)) > 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"Jumlah {product.get('name', 'produk')} harus berupa kemasan primer/pack utuh",
        )


class OutboundItemInput(BaseModel):
    productId: str
    qty: float = Field(gt=0, allow_inf_nan=False)
    documentNo: str = ""
    # Total kuantum dokumen induk; pengambilan berikutnya memakai master tersimpan.
    documentQty: float = Field(default=0, ge=0, allow_inf_nan=False)
    stackCode: str = ""
    channel: str = ""
    fefoExceptionReason: str = Field(default="", max_length=500)


class OutboundCreateInput(BaseModel):
    items: List[OutboundItemInput] = Field(min_length=1)
    party: str
    ref: str = ""
    polisi: str = ""
    pengambil: str = ""
    kondisi: Literal["BAIK", "RUSAK"] = "BAIK"
    keterangan: str = ""
    documentType: Literal["SO", "TM", "CT", "ND", "MEMO"] = "SO"
    transferScope: Literal["", "LOKAL", "REGIONAL", "NASIONAL", "REBAGGING", "REPROSES"] = ""
    processMoNo: str = Field(default="", max_length=100)
    documents: List[str] = Field(default_factory=list, max_length=20)
    # Penerima/Tujuan melekat pada masing-masing nomor dokumen outbound.
    # party tetap dipertahankan sebagai ringkasan kendaraan/kompatibilitas data lama.
    documentParties: dict[str, str] = Field(default_factory=dict)
    requestDocument: str = ""
    dispatchPurpose: Literal["BAZAR", "ECOMMERCE", "PEMINJAMAN", "LAINNYA", "PAKET_GST1"] = "LAINNYA"
    packageCount: int = Field(default=0, ge=0, strict=True)
    packageName: str = Field(default="", max_length=28)
    consignmentDestination: str = ""
    consignmentZone: str = ""
    weighingForm: bool = False
    grossWeight: float = Field(default=0, ge=0)
    grossMin: float = Field(default=0, ge=0)
    grossMax: float = Field(default=0, ge=0)
    # Kosong memakai pengaturan master produk. PENGAMBIL berarti ditagihkan,
    # TERMAKSUK berarti biaya sudah melekat pada SO/harga dokumen.
    loadingFeeChargeMode: Literal["", "PENGAMBIL", "TERMASUK"] = ""

    @model_validator(mode="after")
    def validate_package(self):
        if self.dispatchPurpose == "PAKET_GST1":
            if self.documentType != "MEMO" or self.kondisi != "BAIK" or self.consignmentDestination or self.consignmentZone:
                raise ValueError("Paket GST I wajib melalui Memo stok baik tanpa tujuan konsinyasi")
            if not self.packageCount or not self.packageName.strip() or not self.packageName.isprintable():
                raise ValueError("Nama dan jumlah paket GST I wajib diisi")
        elif self.packageCount or self.packageName:
            raise ValueError("Data paket hanya untuk pengeluaran paket GST I")
        return self


async def _gst_package(body, refs):
    if body.dispatchPurpose != "PAKET_GST1":
        return {}
    if len(refs) != 1:
        raise HTTPException(400, "Gunakan satu Memo per pengeluaran paket GST I")
    memo = await _so_balance(refs[0])
    remaining = {item["productId"]: item["remainingQty"] for item in memo["items"]}
    totals = defaultdict(float)
    for item in body.items:
        if not re.fullmatch(r"(17|18|19|20)/[ABC]0[1-4]", item.stackCode.strip().upper()):
            raise HTTPException(400, "Pilih tumpukan gudang utama GST I (GBB 17–20)")
        if not item.qty.is_integer():
            raise HTTPException(400, "Isi paket harus berupa satuan primer utuh")
        totals[item.productId] += item.qty
    for product_id, qty in totals.items():
        # New Memos use _prepare_so_documents under the same locks as regular
        # loads. It checks original totals, prior usage and active reservations.
        # Registered Memos must never gain extra products through package entry.
        if memo["exists"] and qty > remaining.get(product_id, 0):
            raise HTTPException(409, "Komoditi tidak terdaftar atau sisa Memo tidak cukup untuk paket")
        if qty % body.packageCount:
            raise HTTPException(400, "Jumlah komoditi harus terbagi rata ke seluruh paket")
    return {"gst_package": {
        "count": body.packageCount, "name": body.packageName.strip(),
        "perPackage": {key: int(qty / body.packageCount) for key, qty in totals.items()},
    }}


class LoadingFeePaymentInput(BaseModel):
    amount: float = Field(gt=0)
    method: Literal["TUNAI", "TRANSFER", "PIUTANG"] = "TUNAI"
    payer: str = ""
    note: str = ""


class LoadingCompletionItemInput(BaseModel):
    index: int = Field(ge=0)
    normalQtyBefore1600: float = Field(ge=0)


class LoadingCompletionInput(BaseModel):
    items: List[LoadingCompletionItemInput] = Field(default_factory=list, max_length=200)


class DocumentCancelInput(BaseModel):
    documentNo: str = ""
    reason: str = Field(min_length=3, max_length=500)


class SOQuantityCorrectionInput(BaseModel):
    documentNo: str
    productId: str
    orderedQty: float = Field(gt=0, allow_inf_nan=False)
    reason: str = Field(min_length=3, max_length=500)
    expectedUpdatedAt: str | None = Field(default=None, max_length=80)


class DocumentNumberCorrectionInput(BaseModel):
    oldDocumentNo: str
    newDocumentNo: str
    reason: str = Field(min_length=3, max_length=500)


class OutboundEditInput(BaseModel):
    items: List[OutboundItemInput] = Field(min_length=1)
    documents: List[str] = Field(min_length=1, max_length=20)
    polisi: str = ""
    pengambil: str = ""


class VehiclePlateCorrectionInput(BaseModel):
    polisi: str = Field(min_length=1, max_length=30)
    reason: str = Field(min_length=3, max_length=500)


class DailyLoadingSettlementInput(BaseModel):
    recipient: Literal["BURUH", "HARIAN"]
    group: str = ""
    note: str = ""


def _crew_group(unit_loading: str) -> str:
    """Normalize canonical group labels and physical loading locations.

    A non-empty but unknown label must never silently become the all-groups bucket.
    """
    text = str(unit_loading or "").strip().upper()
    if not text:
        return ""

    # Canonical/legacy group labels from the UI.
    if "GRUP 3" in text or "RTR" in text:
        return "GRUP 3 - RTR"
    if "GRUP 2" in text or "MP1" in text or "21-24" in text or "21/24" in text:
        return "GRUP 2 - MP1/21-24"
    if "GRUP 1" in text or "17-20" in text or "17/20" in text:
        return "GRUP 1 - GBB 17-20"

    # Physical stack/location compatibility.
    if any(re.search(rf"(?:UNIT\\s*)?{x}(?:/|\\b)", text) for x in ("21", "22", "23", "24")):
        return "GRUP 2 - MP1/21-24"
    if any(re.search(rf"(?:UNIT\\s*)?{x}(?:/|\\b)", text) for x in ("17", "18", "19", "20")):
        return "GRUP 1 - GBB 17-20"
    return ""


def _loading_fee(
    product: dict,
    qty: float,
    when=None,
    apply_overtime=None,
    apply_holiday=None,
    charge_mode_override: str = "",
    overtime_qty: float | None = None,
    holiday_override: bool | None = None,
) -> dict:
    current = when or operational_now()
    if isinstance(current, str):
        current = datetime.fromisoformat(current.replace("Z", "+00:00")).astimezone(operational_now().tzinfo)
    if overtime_qty is None:
        is_overtime = current.hour >= 16
        if apply_overtime is not None:
            is_overtime = bool(apply_overtime)
        overtime_qty = float(qty or 0) if is_overtime else 0.0
    result = handling_fee(
        product,
        qty,
        overtime_qty,
        current,
        "loading",
        "PENGAMBIL",
        charge_mode_override,
        holiday_override if apply_holiday is None else bool(apply_holiday),
    )
    return result

class ReturnPlacementInput(BaseModel):
    goodQty: float = Field(gt=0)
    stackCode: str


class ReturnItemInput(BaseModel):
    productId: str
    goodQty: float = Field(default=0, ge=0)
    damagedQty: float = Field(default=0, ge=0)
    stackCode: str = ""
    placements: List[ReturnPlacementInput] = Field(default_factory=list, max_length=10)


class ConsignmentReturnInput(BaseModel):
    documentNo: str
    sourceDocumentNo: str = ""
    items: List[ReturnItemInput] = Field(default_factory=list, max_length=100)
    note: str = ""
    returnType: Literal["CR", "RETUR"] = "CR"
    # CR administratif adalah dokumen payung. Saat dibuat tidak ada mutasi stok.
    # SO dan/atau realisasi fisik kemudian menghabiskan saldo administratif CR.
    administrativeOnly: bool = False
    physicalRealization: bool = False
    crDocumentNo: str = ""


class SalesReturnInput(BaseModel):
    documentNo: str
    sourceDocumentNo: str
    items: List[ReturnItemInput] = Field(min_length=1)
    note: str = ""


class SettlementItemInput(BaseModel):
    productId: str
    qty: float = Field(gt=0)


class SettlementInput(BaseModel):
    documentNo: str
    sourceDocumentNo: str = ""
    party: str = ""
    items: List[SettlementItemInput] = Field(min_length=1)
    note: str = ""


class MultiSettlementSourceInput(BaseModel):
    loadId: str
    sourceDocumentNo: str
    items: List[SettlementItemInput] = Field(min_length=1)


class MultiSettlementInput(BaseModel):
    documentNo: str
    party: str = ""
    sources: List[MultiSettlementSourceInput] = Field(min_length=1, max_length=100)
    note: str = ""


class SettlementCorrectionInput(BaseModel):
    documentNo: str = ""
    party: str = ""
    sources: List[MultiSettlementSourceInput] = Field(default_factory=list, max_length=100)
    note: str = ""
    reason: str = Field(min_length=3, max_length=500)
    cancel: bool = False


PARTIAL_DOCUMENT_TYPES = {"SO", "TM", "ND", "MEMO", "CT"}
CLOSED_DOCUMENT_STATES = {"DIBATALKAN", "DITUTUP"}


async def ensure_document_not_retired(document_no: str, master=None):
    """Reject closed masters and superseded numbers."""
    key = _doc_key(document_no)
    if master is None:
        master = await db.outbound_documents.find_one(
            {"documentNo": key}, {"_id": 0, "documentLifecycle": 1},
        )
    if (master or {}).get("documentLifecycle") in CLOSED_DOCUMENT_STATES:
        raise HTTPException(409, f"Dokumen {key} sudah dibatalkan/ditutup dan tidak dapat digunakan")
    if not master:
        renamed = await db.outbound_documents.find_one(
            {"masterCorrectionHistory": {"$elemMatch": {"action": "NUMBER", "oldDocumentNo": key}}},
            {"_id": 0, "documentNo": 1},
        )
        if renamed:
            raise HTTPException(409, f"Nomor {key} sudah dikoreksi. Gunakan {renamed.get('documentNo', '')}")



def _document_type(document_no: str) -> str:
    key = _doc_key(document_no)
    for kind in ("MEMO", "SO", "TM", "ND", "CT"):
        if key.startswith("SO/" if kind == "SO" else kind):
            return kind
    raise HTTPException(status_code=400, detail="Jenis dokumen tidak mendukung pengambilan bertahap")


def _doc_key(value: str) -> str:
    return str(value or "").strip().upper()


async def _so_usage(document_no: str, exclude_load_id: str = "") -> dict[str, dict]:
    target = _doc_key(document_no)
    query: dict = {
        "document_type": _document_type(target),
        "status": {"$ne": "Dibatalkan"},
        "$or": [{"ref": {"$regex": f"^{re.escape(target)}$", "$options": "i"}}, {"documents": {"$regex": f"^{re.escape(target)}$", "$options": "i"}}],
    }
    if exclude_load_id:
        query["id"] = {"$ne": exclude_load_id}
    loads = await db.outbound_loads.find(query, {"_id": 0, "id": 1, "ref": 1, "status": 1, "items": 1}).to_list(None)
    usage: dict[str, dict] = defaultdict(lambda: {"completedQty": 0.0, "reservedQty": 0.0})
    for load in loads:
        status = str(load.get("status") or "")
        if status not in {"Menunggu", "Sedang Dimuat", "Selesai"}:
            continue
        fallback = _doc_key(load.get("ref", ""))
        for item in load.get("items", []):
            if _doc_key(item.get("documentNo") or fallback) != target:
                continue
            product_id = str(item.get("productId") or "")
            if not product_id:
                continue
            qty = float(item.get("qty", 0) or 0)
            if status == "Selesai":
                usage[product_id]["completedQty"] += qty
            else:
                usage[product_id]["reservedQty"] += qty
    return dict(usage)


async def _so_balance(document_no: str, exclude_load_id: str = "") -> dict:
    key = _doc_key(document_no)
    master = await db.outbound_documents.find_one({"documentNo": key, "documentType": _document_type(key)}, {"_id": 0})
    usage = await _so_usage(key, exclude_load_id=exclude_load_id)
    if not master:
        return {
            "exists": False,
            "documentNo": key,
            "documentType": _document_type(key),
            "status": "BELUM_TERDAFTAR",
            "items": [],
            "legacyUsage": usage,
        }

    return _balance_from_master(master, usage)


def _balance_from_master(master: dict, usage: dict[str, dict]) -> dict:
    """Shared balance calculation for authoritative and batched read paths."""
    closed = master.get("documentLifecycle") in CLOSED_DOCUMENT_STATES
    rows = []
    all_complete = bool(master.get("items"))
    any_completed = False
    for item in master.get("items", []):
        product_id = str(item.get("productId") or "")
        ordered = float(item.get("orderedQty", 0) or 0)
        used = usage.get(product_id, {})
        completed = float(used.get("completedQty", 0) or 0)
        reserved = float(used.get("reservedQty", 0) or 0)
        committed = completed + reserved
        remaining = max(ordered - committed, 0.0)
        any_completed = any_completed or completed > 1e-9
        all_complete = all_complete and completed + 1e-9 >= ordered
        rows.append({
            **item,
            "completedQty": completed,
            "reservedQty": reserved,
            "committedQty": committed,
            "remainingQty": 0.0 if closed else remaining,
            "closedRemainderQty": remaining if closed else 0.0,
        })
    status = master["documentLifecycle"] if closed else "SELESAI" if all_complete else "SEBAGIAN" if any_completed else "BELUM_DIAMBIL"
    return {**master, "exists": True, "status": status, "items": rows}


async def _prepare_so_documents(
    *,
    refs: list[str],
    body_items: list[OutboundItemInput],
    products: dict[str, dict],
    party: str,
    document_parties: dict[str, str] | None = None,
    exclude_load_id: str = "",
) -> tuple[list[dict], dict[str, list[dict]]]:
    """Validate document capacity under the caller's document/product locks.

    Keep the historical helper name for existing SO imports. Legacy loads count
    as usage; require the original total rather than guessing extra capacity.
    """
    requested: dict[tuple[str, str], float] = defaultdict(float)
    supplied_totals: dict[tuple[str, str], set[float]] = defaultdict(set)
    for item in body_items:
        document_no = _doc_key(item.documentNo or (refs[0] if refs else ""))
        if not document_no:
            continue
        key = (document_no, item.productId)
        requested[key] += float(item.qty)
        if float(item.documentQty or 0) > 1e-9:
            supplied_totals[key].add(float(item.documentQty))

    prepared_docs: list[dict] = []
    progress: dict[str, list[dict]] = {}
    for raw_ref in refs:
        document_no = _doc_key(raw_ref)
        current = await db.outbound_documents.find_one(
            {"documentNo": document_no, "documentType": _document_type(document_no)},
            {"_id": 0},
        )
        await ensure_document_not_retired(document_no, current)
        if _document_type(document_no) != "SO":
            linked = await db.outbound_loads.find_one({"document_links.no": {"$regex": f"^{re.escape(document_no)}$", "$options": "i"}}, {"_id": 1})
            if linked:
                raise HTTPException(status_code=409, detail=f"Nomor dokumen {document_no} sudah digunakan sebagai dokumen tautan")
        current_party = str((current or {}).get("party") or "").strip()
        normalized_parties = {
            _doc_key(key): str(value or "").strip()
            for key, value in (document_parties or {}).items()
            if _doc_key(key)
        }
        requested_party = normalized_parties.get(document_no, "") or (party.strip() if len(refs) == 1 else "")
        # Identitas penerima melekat pada nomor SO, bukan pada kendaraan. Master
        # SO yang sudah ada selalu menjadi sumber kebenaran untuk penerimanya.
        if current_party and requested_party and current_party != requested_party:
            raise HTTPException(
                status_code=409,
                detail=f"{_document_type(document_no)} {document_no} sudah terdaftar untuk penerima {current.get('party', '')}.",
            )
        if not current_party and not requested_party:
            raise HTTPException(
                status_code=400,
                detail=f"Penerima/Tujuan untuk {_document_type(document_no)} {document_no} wajib diisi.",
            )
        resolved_party = current_party or requested_party

        usage = await _so_usage(document_no, exclude_load_id=exclude_load_id)
        existing_items = {
            str(item.get("productId") or ""): dict(item)
            for item in (current or {}).get("items", [])
            if str(item.get("productId") or "")
        }
        document_progress = []
        document_product_ids = sorted({
            product_id
            for (doc_no, product_id), qty in requested.items()
            if doc_no == document_no and qty > 1e-9
        })

        for product_id in document_product_ids:
            product = products.get(product_id) or {}
            req = float(requested.get((document_no, product_id), 0) or 0)
            totals = supplied_totals.get((document_no, product_id), set())
            if len(totals) > 1:
                raise HTTPException(
                    status_code=400,
                    detail=f"Kuantum induk {_document_type(document_no)} {document_no} untuk {product.get('name', 'produk')} tidak konsisten pada beberapa baris.",
                )
            supplied = next(iter(totals), 0.0)
            existing = existing_items.get(product_id)
            if existing:
                ordered = float(existing.get("orderedQty", 0) or 0)
                if supplied > 1e-9 and abs(supplied - ordered) > 1e-9:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Kuantum induk {_document_type(document_no)} {document_no} untuk {product.get('name', 'produk')} sudah tercatat {ordered:g} {product.get('unit', '')} dan tidak boleh berubah saat pengambilan.",
                    )
            else:
                if supplied <= 1e-9:
                    legacy = usage.get(product_id, {})
                    legacy_used = float(legacy.get("completedQty", 0) or 0) + float(legacy.get("reservedQty", 0) or 0)
                    extra = f" Pengambilan lama yang sudah tercatat {legacy_used:g} {product.get('unit', '')}." if legacy_used > 1e-9 else ""
                    raise HTTPException(
                        status_code=400,
                        detail=f"Isi Kuantum dokumen total untuk {product.get('name', 'produk')} pada {document_no}.{extra}",
                    )
                ordered = supplied
                existing = {
                    "productId": product_id,
                    "sku": product.get("sku", ""),
                    "name": product.get("name", ""),
                    "unit": product.get("unit", ""),
                    "channel": normalize_channel(product.get("channel"), "KOM"),
                    "orderedQty": ordered,
                }
                existing_items[product_id] = existing

            used = usage.get(product_id, {})
            completed = float(used.get("completedQty", 0) or 0)
            reserved = float(used.get("reservedQty", 0) or 0)
            committed = completed + reserved
            remaining_before = max(ordered - committed, 0.0)
            if req > remaining_before + 1e-9:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Sisa {_document_type(document_no)} {document_no} untuk {product.get('name', 'produk')} hanya {remaining_before:g} {product.get('unit', '')}. "
                        f"Total dokumen {ordered:g}; selesai {completed:g}; masih terreservasi {reserved:g}."
                    ),
                )
            document_progress.append({
                "productId": product_id,
                "name": product.get("name", ""),
                "unit": product.get("unit", ""),
                "orderedQty": ordered,
                "completedBefore": completed,
                "reservedBefore": reserved,
                "currentLoadQty": req,
                "remainingAfter": max(remaining_before - req, 0.0),
            })

        if not current:
            now = now_iso()
            current = {
                "id": new_id(),
                "documentNo": document_no,
                "documentType": _document_type(document_no),
                "party": resolved_party,
                "items": [],
                "createdAt": now,
                "createdBy": "",
                "updatedAt": now,
            }
        current = {
            **current,
            "documentNo": document_no,
            "documentType": _document_type(document_no),
            "party": resolved_party,
            "items": list(existing_items.values()),
            "updatedAt": now_iso(),
        }
        prepared_docs.append(current)
        progress[document_no] = document_progress

    return prepared_docs, progress


async def _persist_so_documents(prepared_docs: list[dict], operator: str) -> None:
    for doc in prepared_docs:
        saved = dict(doc)
        if not saved.get("createdBy"):
            saved["createdBy"] = operator
        saved["updatedBy"] = operator
        await db.outbound_documents.replace_one(
            {"documentNo": saved["documentNo"], "documentType": saved["documentType"]},
            saved,
            upsert=True,
        )


@router.get("/outbound-document-balance")
async def outbound_document_balance(documentNo: str, user: dict = Depends(get_current_user)):
    document_no = _doc_key(documentNo)
    if not document_no:
        raise HTTPException(status_code=400, detail="Nomor dokumen wajib diisi")
    _document_type(document_no)
    return await _so_balance(document_no)


@router.post("/outbound-document-quantity-correction")
async def correct_outbound_document_quantity(body: SOQuantityCorrectionInput, user: dict = Depends(require_master_write)):
    from backend.operational_guards import operation_guard, document_lock_keys, product_lock_keys, lock_keys
    document_no = _doc_key(body.documentNo)
    async with operation_guard(lock_keys(document_lock_keys([document_no]), product_lock_keys([body.productId]))):
        return await _correct_outbound_document_quantity(body, user)


async def _correct_outbound_document_quantity(body: SOQuantityCorrectionInput, user: dict):
    import math
    if not math.isfinite(body.orderedQty) or len(body.reason.strip()) < 3:
        raise HTTPException(400, "Kuantitas dan alasan koreksi tidak valid")
    document_no = _doc_key(body.documentNo)
    document_type = _document_type(document_no)
    if document_type not in PARTIAL_DOCUMENT_TYPES:
        raise HTTPException(status_code=400, detail="Jenis dokumen tidak mendukung koreksi kuantum")

    master = await db.outbound_documents.find_one(
        {"documentNo": document_no, "documentType": document_type},
        {"_id": 0},
    )
    if not master:
        raise HTTPException(status_code=404, detail=f"Master {document_type} belum tersedia")

    await ensure_document_not_retired(document_no, master)
    if body.expectedUpdatedAt is not None and str(master.get("updatedAt") or "") != body.expectedUpdatedAt:
        raise HTTPException(409, "Dokumen berubah. Perbarui daftar sebelum koreksi.")
    if await db.outbound_loads.find_one({"document_links.no": {"$regex": f"^{re.escape(document_no)}$", "$options": "i"}}, {"_id": 1}):
        raise HTTPException(409, "Nomor ini sudah digunakan sebagai dokumen tautan. Gunakan koreksi penyelesaian dokumen.")
    items = [dict(item) for item in (master.get("items") or [])]
    index = next((i for i, item in enumerate(items) if str(item.get("productId") or "") == body.productId), -1)
    if index < 0:
        raise HTTPException(status_code=404, detail=f"Komoditas tidak ditemukan pada master {document_type}")

    product = await db.products.find_one({"id": body.productId}, {"_id": 0})
    if not product:
        raise HTTPException(404, "Master komoditi tidak ditemukan")
    _validate_pack_qty(product, float(body.orderedQty))

    usage = await _so_usage(document_no)
    used = usage.get(body.productId, {})
    completed = float(used.get("completedQty", 0) or 0)
    reserved = float(used.get("reservedQty", 0) or 0)
    committed = completed + reserved
    new_qty = float(body.orderedQty)
    if new_qty + 1e-9 < committed:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Kuantum {document_type} tidak boleh lebih kecil dari yang sudah selesai + terreservasi "
                f"({committed:g} {items[index].get('unit', '')})."
            ),
        )

    old_qty = float(items[index].get("orderedQty", 0) or 0)
    if abs(new_qty - old_qty) <= 1e-9:
        return await _so_balance(document_no)

    now = now_iso()
    event = {
        "id": new_id(),
        "time": now,
        "by": user.get("name", ""),
        "productId": body.productId,
        "sku": items[index].get("sku", ""),
        "name": items[index].get("name", ""),
        "unit": items[index].get("unit", ""),
        "oldOrderedQty": old_qty,
        "newOrderedQty": new_qty,
        "completedQty": completed,
        "reservedQty": reserved,
        "reason": body.reason.strip(),
    }
    items[index]["orderedQty"] = new_qty
    items[index]["inputMode"] = "QTY"
    items[index]["inputValue"] = new_qty
    items[index]["unitWeight"] = float(product.get("weight", 0) or 0)
    history = list(master.get("quantityCorrectionHistory") or []) + [event]
    await db.outbound_documents.update_one(
        {"documentNo": document_no, "documentType": document_type},
        {"$set": {
            "items": items,
            "quantityCorrectionHistory": history,
            "lastQuantityCorrection": event,
            "updatedAt": now,
            "updatedBy": user.get("name", ""),
        }},
    )

    # Samakan snapshot kuantum induk pada antrean aktif agar edit berikutnya
    # tidak membawa nilai lama, tanpa mengubah jumlah muat/reservasi yang berjalan.
    active_loads = await db.outbound_loads.find(
        {
            "document_type": document_type,
            "status": {"$in": ["Menunggu", "Sedang Dimuat"]},
            "$or": [{"documents": document_no}, {"ref": document_no}],
        },
        {"_id": 0, "id": 1, "items": 1, "ref": 1},
    ).to_list(5000)
    for load in active_loads:
        revised = []
        changed = False
        for item in load.get("items") or []:
            row = dict(item)
            source = _doc_key(row.get("documentNo") or load.get("ref"))
            if source == document_no and str(row.get("productId") or "") == body.productId:
                row["documentQty"] = new_qty
                changed = True
            revised.append(row)
        if changed:
            await db.outbound_loads.update_one(
                {"id": load.get("id")},
                {"$set": {"items": revised, "updated_at": now}},
            )

    return await _so_balance(document_no)


def _replace_document_number(value, old_no: str, new_no: str):
    return new_no if _doc_key(value) == old_no else value


def _replace_document_number_list(values, old_no: str, new_no: str) -> list:
    result = []
    for value in values or []:
        revised = _replace_document_number(value, old_no, new_no)
        if revised not in result:
            result.append(revised)
    return result


def _replace_document_number_map(mapping, old_no: str, new_no: str) -> dict:
    result = {}
    for key, value in (mapping or {}).items():
        revised_key = new_no if _doc_key(key) == old_no else key
        result[revised_key] = value
    return result


def _rewrite_document_link_sources(link: dict, old_no: str, new_no: str) -> dict:
    revised = dict(link)
    if "sourceDocumentNo" in revised:
        revised["sourceDocumentNo"] = _replace_document_number(revised.get("sourceDocumentNo"), old_no, new_no)
    if "sourceDocumentNos" in revised:
        revised["sourceDocumentNos"] = _replace_document_number_list(revised.get("sourceDocumentNos"), old_no, new_no)
    if "sources" in revised:
        revised["sources"] = [
            {
                **dict(source),
                "sourceDocumentNo": _replace_document_number(source.get("sourceDocumentNo"), old_no, new_no),
            }
            for source in (revised.get("sources") or [])
        ]
    return revised


def _rewrite_load_document_number(load: dict, old_no: str, new_no: str, event: dict) -> dict:
    revised = dict(load)
    revised["ref"] = _replace_document_number(revised.get("ref"), old_no, new_no)
    revised["documents"] = _replace_document_number_list(revised.get("documents") or [], old_no, new_no)
    if "request_document" in revised:
        revised["request_document"] = _replace_document_number(revised.get("request_document"), old_no, new_no)

    revised["items"] = [
        {
            **dict(item),
            "documentNo": _replace_document_number(item.get("documentNo"), old_no, new_no),
        }
        for item in (revised.get("items") or [])
    ]

    for field in ("document_parties", "so_document_parties", "document_progress", "so_document_progress"):
        if field in revised:
            revised[field] = _replace_document_number_map(revised.get(field), old_no, new_no)

    revised["document_links"] = [
        _rewrite_document_link_sources(link, old_no, new_no)
        for link in (revised.get("document_links") or [])
    ]
    if "cancelled_documents" in revised:
        revised["cancelled_documents"] = _replace_document_number_list(revised.get("cancelled_documents"), old_no, new_no)
    if "cancellation_history" in revised:
        revised["cancellation_history"] = [
            {**event_row,
             "documents": _replace_document_number_list(event_row.get("documents"), old_no, new_no),
             "items": [{**item, "documentNo": _replace_document_number(item.get("documentNo"), old_no, new_no)}
                       for item in event_row.get("items", [])]}
            for event_row in revised.get("cancellation_history") or []
        ]
    revised["document_number_correction_history"] = [
        *(revised.get("document_number_correction_history") or []),
        event,
    ]
    revised["last_document_number_correction"] = event
    revised["updated_at"] = event["time"]
    return revised


def _rewrite_surat_jalan_document_number(sj: dict, old_no: str, new_no: str, event: dict) -> dict:
    revised = dict(sj)
    revised["ref"] = _replace_document_number(revised.get("ref"), old_no, new_no)
    revised["documents"] = _replace_document_number_list(revised.get("documents") or [], old_no, new_no)
    if "request_document" in revised:
        revised["request_document"] = _replace_document_number(revised.get("request_document"), old_no, new_no)
    revised["items"] = [
        {
            **dict(item),
            "documentNo": _replace_document_number(item.get("documentNo"), old_no, new_no),
        }
        for item in (revised.get("items") or [])
    ]
    for field in ("document_parties", "so_document_parties"):
        if field in revised:
            revised[field] = _replace_document_number_map(revised.get(field), old_no, new_no)
    revised["document_number_correction_history"] = [
        *(revised.get("document_number_correction_history") or []),
        event,
    ]
    revised["last_document_number_correction"] = event
    return revised


@router.put("/operational-corrections/outbound/{load_id}/document-number")
async def correct_outbound_document_number(
    load_id: str,
    body: DocumentNumberCorrectionInput,
    user: dict = Depends(require_master_write),
):
    from backend.operational_guards import operation_guard, document_lock_keys, product_lock_keys, lock_keys
    old_no, new_no = _doc_key(body.oldDocumentNo), _doc_key(body.newDocumentNo)
    async with operation_guard(document_lock_keys([old_no, new_no])):
        return await correct_linked_number_under_document_lock(load_id, body, user)


async def correct_linked_number_under_document_lock(load_id: str, body: DocumentNumberCorrectionInput, user: dict):
    from backend.operational_guards import operation_guard, product_lock_keys, lock_keys
    old_no = _doc_key(body.oldDocumentNo)
    refs = {"$or": [{field: old_no} for field in ("ref", "documents", "items.documentNo",
        "request_document", "document_links.sourceDocumentNo", "document_links.sourceDocumentNos", "document_links.sources.sourceDocumentNo",
        "cancelled_documents", "cancellation_history.documents", "cancellation_history.items.documentNo")]}
    affected = await db.outbound_loads.find(refs, {"_id": 0, "id": 1, "items.productId": 1}).to_list(None)
    keys = lock_keys(product_lock_keys(item.get("productId", "") for row in affected for item in row.get("items", [])),
                     [f"outbound-document:{row['id']}" for row in affected if row.get("id")])
    async with operation_guard(keys):
        return await _correct_outbound_document_number(load_id, body, user)


async def _correct_outbound_document_number(load_id: str, body: DocumentNumberCorrectionInput, user: dict):
    """Koreksi salah ketik nomor dokumen tanpa mengubah stok atau kuantum.

    Berlaku untuk antrean Menunggu, Sedang Dimuat, dan transaksi Selesai.
    Semua snapshot dokumen, pemuatan, Surat Jalan, dan transaksi referensi
    dikoreksi sebagai satu kesatuan dengan rollback kompensasi bila gagal.
    """
    old_no = _doc_key(body.oldDocumentNo)
    new_no = _doc_key(body.newDocumentNo)
    if not old_no or not new_no or len(body.reason.strip()) < 3:
        raise HTTPException(status_code=400, detail="Nomor dokumen lama, baru, dan alasan wajib diisi")
    if old_no == new_no:
        raise HTTPException(status_code=400, detail="Nomor dokumen baru masih sama dengan nomor lama")

    old_type = _document_type(old_no)
    new_type = _document_type(new_no)
    if old_type != new_type:
        raise HTTPException(status_code=400, detail=f"Jenis dokumen harus tetap {old_type}")

    await ensure_document_not_retired(old_no)
    await ensure_document_not_retired(new_no)
    if await db.outbound_loads.find_one({"document_links.no": {"$regex": f"^{re.escape(old_no)}$", "$options": "i"}}, {"_id": 1}):
        raise HTTPException(409, "Nomor sudah menjadi dokumen tautan. Gunakan koreksi penyelesaian dokumen.")
    anchor = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not anchor:
        raise HTTPException(status_code=404, detail="Data pemuatan tidak ditemukan")
    if anchor.get("status") not in {"Menunggu", "Sedang Dimuat", "Selesai"}:
        raise HTTPException(status_code=409, detail="Koreksi nomor hanya tersedia untuk Menunggu, Sedang Dimuat, atau Selesai")

    anchor_numbers = {
        _doc_key(value)
        for value in [
            anchor.get("ref"),
            *(anchor.get("documents") or []),
            *[item.get("documentNo") for item in (anchor.get("items") or [])],
        ]
        if _doc_key(value)
    }
    if old_no not in anchor_numbers:
        raise HTTPException(status_code=400, detail="Nomor dokumen lama tidak terdapat pada pemuatan yang dipilih")

    master_conflict = await db.outbound_documents.find_one({"documentNo": new_no}, {"_id": 0, "id": 1})
    load_conflict = await db.outbound_loads.find_one(
        {
            "$or": [
                {"ref": new_no},
                {"documents": new_no},
                {"items.documentNo": new_no},
                {"document_links.no": new_no},
            ]
        },
        {"_id": 0, "id": 1},
    )
    if master_conflict or load_conflict:
        raise HTTPException(status_code=409, detail="Nomor dokumen baru sudah digunakan")

    load_query = {
        "$or": [
            {"ref": old_no},
            {"documents": old_no},
            {"items.documentNo": old_no},
            {"request_document": old_no},
            {"document_links.sourceDocumentNo": old_no},
            {"document_links.sourceDocumentNos": old_no},
            {"document_links.sources.sourceDocumentNo": old_no},
            {"cancelled_documents": old_no},
            {"cancellation_history.documents": old_no},
            {"cancellation_history.items.documentNo": old_no},
        ]
    }
    sj_query = {
        "$or": [
            {"ref": old_no},
            {"documents": old_no},
            {"items.documentNo": old_no},
            {"request_document": old_no},
        ]
    }
    transaction_query = {
        "$or": [
            {"ref": old_no},
            {"source_document": old_no},
            {"parent_document": old_no},
            {"request_document": old_no},
        ]
    }

    masters = await db.outbound_documents.find({"documentNo": old_no}, {"_id": 0}).to_list(100)
    loads = await db.outbound_loads.find(load_query, {"_id": 0}).to_list(5000)
    surat_jalan = await db.surat_jalan.find(sj_query, {"_id": 0}).to_list(5000)
    transactions = await db.transactions.find(transaction_query, {"_id": 0}).to_list(10000)
    # Lot provenance uses sourceDocument as a lookup key when goods are returned
    # or their source stack is corrected. Rewrite the reference, never lot quantities.
    affected_ids = [row["id"] for row in loads if row.get("id")]
    lot_movements = await db.stack_lot_movements.find(
        {"loadId": {"$in": affected_ids}, "sourceDocument": old_no}, {"_id": 0}
    ).to_list(None) if affected_ids else []
    if any(not row.get("id") for row in lot_movements):
        raise HTTPException(409, "Jejak lot tidak memiliki ID lengkap. Koreksi nomor dibatalkan.")

    if not masters and not loads and not surat_jalan and not transactions:
        raise HTTPException(status_code=404, detail="Referensi nomor dokumen lama tidak ditemukan")

    timestamp = now_iso()
    event = {
        "id": new_id(),
        "time": timestamp,
        "by": user.get("name", ""),
        "reason": body.reason.strip(),
        "oldDocumentNo": old_no,
        "newDocumentNo": new_no,
        "statusAtCorrection": anchor.get("status", ""),
    }

    replacements = []
    audit_id = new_id()
    audit_written = False
    try:
        for master in masters:
            candidate = dict(master)
            candidate["documentNo"] = new_no
            candidate["numberCorrectionHistory"] = [
                *(candidate.get("numberCorrectionHistory") or []),
                event,
            ]
            candidate["lastNumberCorrection"] = event
            candidate["masterCorrectionHistory"] = [*(candidate.get("masterCorrectionHistory") or []),
                                                      {**event, "action": "NUMBER", "documentNo": old_no}]
            candidate["updatedAt"] = timestamp
            candidate["updatedBy"] = user.get("name", "")
            result = await db.outbound_documents.replace_one({"id": master.get("id")}, candidate, upsert=False)
            if not result.matched_count:
                raise HTTPException(status_code=409, detail="Master dokumen berubah saat koreksi")
            replacements.append((db.outbound_documents, "id", master.get("id"), master))

        for load in loads:
            candidate = _rewrite_load_document_number(load, old_no, new_no, event)
            result = await db.outbound_loads.replace_one({"id": load.get("id")}, candidate, upsert=False)
            if not result.matched_count:
                raise HTTPException(status_code=409, detail="Pemuatan berubah saat koreksi nomor")
            replacements.append((db.outbound_loads, "id", load.get("id"), load))

        for sj in surat_jalan:
            candidate = _rewrite_surat_jalan_document_number(sj, old_no, new_no, event)
            result = await db.surat_jalan.replace_one({"id": sj.get("id")}, candidate, upsert=False)
            if not result.matched_count:
                raise HTTPException(status_code=409, detail="Surat Jalan berubah saat koreksi nomor")
            replacements.append((db.surat_jalan, "id", sj.get("id"), sj))

        for transaction in transactions:
            candidate = dict(transaction)
            for field in ("ref", "source_document", "parent_document", "request_document"):
                if field in candidate:
                    candidate[field] = _replace_document_number(candidate.get(field), old_no, new_no)
            result = await db.transactions.replace_one({"id": transaction.get("id")}, candidate, upsert=False)
            if not result.matched_count:
                raise HTTPException(status_code=409, detail="Riwayat transaksi berubah saat koreksi nomor")
            replacements.append((db.transactions, "id", transaction.get("id"), transaction))

        for movement in lot_movements:
            candidate = {**movement, "sourceDocument": new_no}
            result = await db.stack_lot_movements.replace_one(
                {"id": movement["id"], "sourceDocument": old_no}, candidate, upsert=False)
            if result.matched_count != 1:
                raise HTTPException(409, "Referensi lot berubah saat koreksi nomor")
            replacements.append((db.stack_lot_movements, "id", movement["id"], movement))

        await db.transactions.insert_one({
            "id": audit_id,
            "operation_id": audit_id,
            "time": timestamp,
            "ref": new_no,
            "source_document": new_no,
            "type": "KOREKSI",
            "kondisi": "DOKUMEN",
            "document_type": "KOREKSI_NOMOR_DOKUMEN",
            "parent_document": old_no,
            "product": f"Koreksi nomor {old_type}",
            "change": 0,
            "unit": "",
            "operator": user.get("name", ""),
            "keterangan": body.reason.strip(),
            "correction_reason": body.reason.strip(),
            "old_document_no": old_no,
            "new_document_no": new_no,
            "affected_load_ids": [load.get("id") for load in loads if load.get("id")],
            "affected_surat_jalan_ids": [sj.get("id") for sj in surat_jalan if sj.get("id")],
            "affected_lot_movement_ids": [movement["id"] for movement in lot_movements],
            "correction_event_id": event["id"],
        })
        audit_written = True
    except Exception:
        if audit_written:
            await db.transactions.delete_one({"id": audit_id})
        for collection, key, value, snapshot in reversed(replacements):
            await collection.replace_one({key: value}, snapshot, upsert=True)
        raise

    return {
        "ok": True,
        "oldDocumentNo": old_no,
        "newDocumentNo": new_no,
        "affectedLoads": len(loads),
        "affectedSuratJalan": len(surat_jalan),
        "affectedTransactions": len(transactions),
        "affectedLotMovements": len(lot_movements),
        "masterUpdated": bool(masters),
        "eventId": event["id"],
    }


def _weighing_entries(average: float, minimum: float, maximum: float) -> list[dict]:
    target = round(average * 100)
    low, high = round(minimum * 100), round(maximum * 100)
    spread = min(target - low, high - target)
    chooser = random.SystemRandom()
    values = []
    for _ in range(10):
        delta = chooser.randint(0, spread)
        values.extend([target - delta, target + delta])
    chooser.shuffle(values)
    return [{"no": index, "gross": value / 100} for index, value in enumerate(values, 1)]


async def _reserved_qty(product_id: str, kondisi: str, exclude_id: str = "", channel: str = "") -> float:
    query = {"status": {"$in": ["Menunggu", "Sedang Dimuat"]}}
    if exclude_id:
        query["id"] = {"$ne": exclude_id}
    docs = await db.outbound_loads.find(query, {"_id": 0, "items": 1, "kondisi": 1}).to_list(5000)
    total = 0.0
    for doc in docs:
        if doc.get("kondisi", "BAIK") != kondisi:
            continue
        for item in doc.get("items", []):
            if item.get("productId") == product_id and (not channel or normalize_channel(item.get("channel"), normalize_channel(doc.get("channel"))) == channel):
                total += float(item.get("qty", 0) or 0)
    if str(kondisi or "BAIK").strip().upper() == "BAIK":
        # Lazy import keeps outbound import-safe while operational_guards is initializing.
        from backend.partner_variances import reserved_partner_excess_qty
        total += await reserved_partner_excess_qty(product_id, channel=channel)
    return total


def _loading_unit_from_products(products: List[dict]) -> tuple[str, str]:
    """Bentuk label unit pemuatan dan prefix antrean, contoh: Unit 17 / 17."""
    labels = []
    queue_prefix = ""
    for product in products:
        location = str(product.get("location") or "").strip()
        if not location:
            continue
        match = re.search(r"unit\s*0*(\d+)", location, re.IGNORECASE)
        if not match:
            match = re.search(r"\b(\d{1,3})\b", location)
        if match:
            number = str(int(match.group(1)))
            label = f"Unit {number}"
            if not queue_prefix:
                queue_prefix = number
        else:
            label = location
        if label not in labels:
            labels.append(label)
    return " / ".join(labels) if labels else "-", queue_prefix or "A"


def loading_units_from_items(items: List[dict]) -> tuple[str, str]:
    """Gunakan kode lokasi/tumpukan aktual; lokasi baru dari master tidak perlu hard-code."""
    units = []
    for item in items:
        source = str(item.get("stackCode") or item.get("location") or "").strip().upper()
        head = source.split("/", 1)[0].strip()
        head = re.sub(r"^(?:UNIT|GBB|GUDANG)\s*", "", head).strip()
        unit = head if head and re.fullmatch(r"[A-Z0-9-]+", head) else ""
        if unit and unit not in units:
            units.append(unit)
    if not units:
        return "Lokasi belum tercatat", "A"
    return " / ".join(f"Unit {unit}" if unit != "MP1" else "MP1" for unit in units), (units[0] if len(units) == 1 else "M")


@router.get("/outbound-loads")
async def list_outbound_loads(user: dict = Depends(get_current_user)):
    rows = await db.outbound_loads.find({}, {"_id": 0}).sort("created_at", -1).to_list(2000)
    if has_role_permission(user.get("role"), "costView"):
        return rows
    cleaned = []
    for row in rows:
        copy = dict(row)
        for field in ("loading_cost", "loading_fee_payments", "loading_fee_payment_total", "loading_fee_payment_status"):
            copy.pop(field, None)
        copy["items"] = [
            {key: value for key, value in item.items() if key not in {"loadingFee", "loadingCost"}}
            for item in row.get("items", [])
        ]
        cleaned.append(copy)
    return cleaned


@router.post("/outbound-loads")
async def create_outbound_load(body: OutboundCreateInput, user: dict = Depends(require_write)):
    party = body.party.strip()
    if body.weighingForm and (body.grossWeight <= 0 or body.grossMin <= 0 or body.grossMax <= 0):
        raise HTTPException(status_code=400, detail="Rata-rata bruto serta rentang timbang harus diisi")
    if body.weighingForm and not body.grossMin <= body.grossWeight <= body.grossMax:
        raise HTTPException(status_code=400, detail="Rata-rata bruto harus berada di dalam rentang timbang")
    refs = []
    for candidate in [body.ref, *body.documents]:
        value = _doc_key(candidate)
        if value and value not in refs:
            refs.append(value)
    if not refs:
        raise HTTPException(status_code=400, detail=f"Nomor dokumen {body.documentType} wajib diisi")

    package_fields = await _gst_package(body, refs)
    supplied_parties = {
        _doc_key(key): str(value or "").strip()
        for key, value in (body.documentParties or {}).items()
        if _doc_key(key)
    }
    resolved_document_parties: dict[str, str] = {}
    recipient_summary: list[str] = []
    for ref_value in refs:
        document_key = _doc_key(ref_value)
        current_party = ""
        if body.documentType in PARTIAL_DOCUMENT_TYPES:
            master = await db.outbound_documents.find_one(
                {"documentNo": document_key, "documentType": body.documentType},
                {"_id": 0, "party": 1},
            )
            current_party = str((master or {}).get("party") or "").strip()
        supplied_party = supplied_parties.get(document_key, "")
        if current_party and supplied_party and current_party != supplied_party:
            raise HTTPException(
                status_code=409,
                detail=f"{body.documentType} {document_key} sudah terdaftar untuk penerima {current_party}.",
            )
        resolved_party = current_party or supplied_party or (party if len(refs) == 1 else "")
        if not resolved_party:
            raise HTTPException(
                status_code=400,
                detail=f"Penerima/Tujuan untuk {body.documentType} {document_key} wajib diisi.",
            )
        resolved_document_parties[document_key] = resolved_party
        if resolved_party not in recipient_summary:
            recipient_summary.append(resolved_party)
    party = " / ".join(recipient_summary)

    expected = {"SO": "SO/", "TM": "TM", "CT": "CT", "ND": "ND", "MEMO": "MEMO"}[body.documentType]
    if any(not ref.upper().startswith(expected) for ref in refs):
        raise HTTPException(status_code=400, detail=f"Nomor dokumen tidak sesuai jenis {body.documentType}")
    if body.documentType == "TM" and not body.transferScope:
        raise HTTPException(status_code=400, detail="Pilih cakupan Transfer Move")
    process_mo_no = str(body.processMoNo or "").strip().upper()
    if body.documentType == "TM" and body.transferScope in {"REBAGGING", "REPROSES"} and not process_mo_no:
        raise HTTPException(status_code=400, detail="Nomor MO wajib diisi untuk TM Rebagging/Reproses")
    if body.documentType != "TM" or body.transferScope not in {"REBAGGING", "REPROSES"}:
        process_mo_no = ""
    if body.consignmentDestination and body.documentType not in {"MEMO", "ND"}:
        raise HTTPException(status_code=400, detail="Stok Gudang Bazar/E-commerce harus dicatat menggunakan Memo atau ND")
    if body.consignmentDestination and body.consignmentDestination not in {"Gudang Bazar", "Gudang E-commerce"}:
        raise HTTPException(status_code=400, detail="Tujuan konsinyasi tidak valid")
    consignment_zone = ""
    if body.consignmentDestination:
        if not body.consignmentZone.strip():
            raise HTTPException(status_code=400, detail="Pilih tumpukan tujuan Bazar/E-commerce di Unit 18")
        consignment_zone = normalize_consignment_stack_code(body.consignmentDestination, body.consignmentZone)
        expected_destination = {"BAZAR": "Gudang Bazar", "ECOMMERCE": "Gudang E-commerce"}.get(body.dispatchPurpose)
        if expected_destination and expected_destination != body.consignmentDestination:
            raise HTTPException(status_code=400, detail="Keperluan Memo/ND tidak sesuai dengan tujuan Bazar/E-commerce")
    elif body.consignmentZone.strip():
        raise HTTPException(status_code=400, detail="Tumpukan tujuan hanya boleh diisi untuk Gudang Bazar/E-commerce")
    # Setiap baris komoditas harus memiliki asal dokumen yang jelas.
    # Untuk satu dokumen, sistem boleh mengisinya otomatis; untuk multi-dokumen wajib dipilih per baris.
    item_document_refs = [_doc_key(item.documentNo) for item in body.items]
    if len(refs) > 1:
        if any(not item_ref for item_ref in item_document_refs):
            raise HTTPException(status_code=400, detail="Pilih nomor dokumen pada setiap komoditas untuk pemuatan multi-dokumen")
        unknown_refs = sorted({item_ref for item_ref in item_document_refs if item_ref not in refs})
        if unknown_refs:
            raise HTTPException(status_code=400, detail=f"Dokumen komoditas belum didaftarkan: {', '.join(unknown_refs)}")
        unassigned_refs = [ref for ref in refs if ref not in item_document_refs]
        if unassigned_refs:
            raise HTTPException(status_code=400, detail=f"Dokumen belum memiliki komoditas: {', '.join(unassigned_refs)}")
    elif any(item_ref and item_ref not in refs for item_ref in item_document_refs):
        raise HTTPException(status_code=400, detail="Dokumen komoditas belum didaftarkan")

    requested = defaultdict(float)
    item_order = []
    for item in body.items:
        if item.productId not in requested:
            item_order.append(item.productId)
        requested[item.productId] += float(item.qty)

    products = {}
    for product_id in item_order:
        qty = requested[product_id]
        product = await db.products.find_one({"id": product_id}, {"_id": 0})
        if not product:
            raise HTTPException(status_code=404, detail="Produk pengeluaran tidak ditemukan")
        _validate_pack_qty(product, qty)
        if body.documentType in {"MEMO", "ND"} and body.consignmentDestination:
            if float(product.get("weight", 0) or 0) <= 0:
                raise HTTPException(status_code=400, detail=f"Berat per pack/pcs {product.get('name', '')} wajib diisi sebelum dikirim ke Bazar/E-commerce")
            if not product.get("secondary") or float(product.get("secondaryQty", 0) or 0) <= 0:
                raise HTTPException(status_code=400, detail=f"Kemasan sekunder {product.get('name', '')} wajib diisi sebelum dikirim ke Bazar/E-commerce")
        products[product_id] = product

        field = "damaged" if body.kondisi == "RUSAK" else "stock"
        physical = float(product.get(field, 0) or 0)
        reserved = await _reserved_qty(product_id, body.kondisi)
        available = max(physical - reserved, 0)
        if qty > available + 1e-9:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Stok tersedia untuk {product.get('name', 'produk')} tidak mencukupi. "
                    f"Fisik {physical:g}, sudah dialokasikan {reserved:g}, tersedia {available:g} {product.get('unit', '')}"
                ),
            )

    channel_requested = defaultdict(float)
    for item in body.items:
        channel = normalize_channel(item.channel, normalize_channel(products[item.productId].get("channel")))
        channel_requested[(item.productId, channel)] += float(item.qty)
    for (product_id, channel), qty in channel_requested.items():
        product = products[product_id]
        await ensure_channel_stock(product)
        reserved = await _reserved_qty(product_id, body.kondisi, channel=channel)
        available = max(channel_balance(product, channel, "damaged" if body.kondisi == "RUSAK" else "stock") - reserved, 0)
        if qty > available + 1e-9:
            raise HTTPException(status_code=400, detail=f"Stok {channel} untuk {product.get('name', 'produk')} tidak mencukupi. Tersedia {available:g} {product.get('unit', '')}")

    so_documents = []
    so_progress = {}
    so_document_parties = {}
    if body.documentType in PARTIAL_DOCUMENT_TYPES:
        so_documents, so_progress = await _prepare_so_documents(
            refs=refs,
            body_items=body.items,
            products=products,
            party=party,
            document_parties=resolved_document_parties,
        )
        so_document_parties = {
            str(doc.get("documentNo") or ""): str(doc.get("party") or "").strip()
            for doc in so_documents
            if str(doc.get("documentNo") or "").strip()
        }

    multi_source = len(refs) > 1 or len(body.items) > 1
    load_items = []
    fefo_guides = {}
    for item in body.items:
        product = products[item.productId]
        item_ref = _doc_key(item.documentNo) or refs[0]
        if item_ref not in refs:
            raise HTTPException(status_code=400, detail=f"Dokumen komoditas {item_ref} belum didaftarkan")
        qty = float(item.qty)
        weight = float(product.get("weight", 0) or 0)
        stack_code = item.stackCode.strip().upper()
        if body.kondisi == "BAIK" and not stack_code:
            raise HTTPException(status_code=400, detail=f"Pilih tumpukan asal untuk {product.get('name', '')} agar kontrol FEFO dan lokasi pemuatan tercatat")
        channel = normalize_channel(item.channel, normalize_channel(product.get("channel")))
        if stack_code and stack_code not in await valid_stack_codes():
            raise HTTPException(status_code=400, detail="Tumpukan asal tidak valid")
        guide = {}
        selection_status = "NOT_APPLICABLE"
        exception_reason = item.fefoExceptionReason.strip()
        if body.kondisi == "BAIK":
            if item.productId not in fefo_guides:
                fefo_guides[item.productId] = await get_fefo_pick_guide(item.productId)
            guide = fefo_guides[item.productId]
            is_exception = selection_requires_reason(guide, stack_code)
            if is_exception and not exception_reason:
                priorities = ", ".join(guide.get("recommendedStacks", [])) or "-"
                raise HTTPException(status_code=400, detail=f"Tumpukan {stack_code} bukan prioritas {guide.get('mode', 'FEFO')} untuk {product.get('name', '')}. Prioritas: {priorities}. Isi alasan pengecualian.")
            selection_status = "EXCEPTION" if is_exception else ("PRIORITY" if stack_code in guide.get("recommendedStacks", []) else "NO_GUIDE")
        actual_location = stack_code or product.get("location", "")
        location_config = await get_operational_location(actual_location, "outbound") if actual_location else None
        crew_group = ""
        loading_fee = {}
        if location_config and bool(location_config.get("loadingCostEnabled", False)):
            crew_group = _crew_group(location_config.get("loadingGroup", "") or actual_location)
            if crew_group:
                loading_fee = _loading_fee(product, qty, charge_mode_override=body.loadingFeeChargeMode)
        load_items.append({"productId": item.productId, "documentNo": item_ref, "sku": product.get("sku", ""), "name": product.get("name", ""), "channel": channel, "qty": qty, "unit": product.get("unit", ""), "weight": weight, "measureUnit": product.get("measureUnit", "kg") or "kg", "berat": weight * qty, "secondary": product.get("secondary", ""), "secondaryQty": float(product.get("secondaryQty", 0) or 0), "location": product.get("location", ""), "stackCode": stack_code, "locationCode": (location_config or {}).get("code", ""), "locationName": (location_config or {}).get("name", ""), "crewGroup": crew_group, "loadingFee": loading_fee, "fefoPolicy": guide.get("policy", "") if guide else "", "fefoMode": guide.get("mode", "") if guide else "", "fefoRecommendedStacks": guide.get("recommendedStacks", []) if guide else [], "fefoSelectionStatus": selection_status, "fefoExceptionReason": exception_reason if selection_status == "EXCEPTION" else "", "documentQty": next(row["orderedQty"] for row in so_progress[item_ref] if row["productId"] == item.productId)})

    if body.kondisi == "BAIK":
        quantities_by_stack = defaultdict(float)
        for item in load_items:
            quantities_by_stack[(item["productId"], item["stackCode"])] += item["qty"]
        for (product_id, stack_code), qty in quantities_by_stack.items():
            allocation = await db.stack_allocations.find_one({"productId": product_id, "stackCode": stack_code}, {"_id": 0, "primaryQty": 1})
            physical = float((allocation or {}).get("primaryQty", 0) or 0)
            reserved, available = await available_stack_qty(product_id, stack_code, physical)
            if qty > available + 1e-9:
                raise HTTPException(status_code=400, detail=f"Stok tumpukan {stack_code} untuk {products[product_id].get('name', '')} tidak cukup. Fisik {physical:g}, direservasi antrean lain {reserved:g}, tersedia {available:g}")

    unit_loading, queue_prefix = loading_units_from_items(load_items)

    op_now = operational_now()
    operational_date = op_now.strftime("%Y-%m-%d")

    queue_floor = await max_suffix(
        db.outbound_loads,
        "antrian",
        f"{queue_prefix}-",
        {"operational_date": operational_date},
    )
    queue_number = await next_sequence(
        f"loading-queue:{operational_date}:{queue_prefix}",
        queue_floor,
    )

    bon_prefix = f"BM-{op_now.strftime('%Y%m%d')}-"
    bon_floor = await max_suffix(
        db.outbound_loads,
        "bon_no",
        bon_prefix,
        {"operational_date": operational_date},
    )
    bon_number = await next_sequence(f"bon-muat:{operational_date}", bon_floor)

    total_unit = sum(float(item["qty"]) for item in load_items)
    total_berat = sum(float(item["berat"]) for item in load_items)
    loading_cost = {key: sum(float(item.get("loadingFee", {}).get(key, 0) or 0) for item in load_items) for key in ("labor", "daily", "warehouse", "total", "chargeable")}
    created_at = now_iso()
    doc = {
        "id": new_id(),
        "bon_no": f"{bon_prefix}{bon_number:03d}",
        "bon_format_version": "BON_72_V3",
        "antrian": f"{queue_prefix}-{queue_number:03d}",
        "operational_date": operational_date,
        "created_at": created_at,
        "started_at": "",
        "completed_at": "",
        "party": party,
        "penerima": party,
        "ref": refs[0],
        "documents": refs,
        "polisi": body.polisi.strip(),
        "pengambil": body.pengambil.strip(),
        "unit_loading": unit_loading,
        "crew_groups": sorted({item.get("crewGroup", "") for item in load_items if item.get("crewGroup")}),
        "kondisi": body.kondisi,
        "keterangan": body.keterangan.strip(),
        "document_type": body.documentType,
        "transfer_scope": body.transferScope if body.documentType == "TM" else "",
        "process_mo_no": process_mo_no,
        "request_document": body.requestDocument.strip(),
        **package_fields,
        "dispatch_purpose": body.dispatchPurpose if body.documentType in {"MEMO", "ND"} else "",
        "consignment_destination": body.consignmentDestination.strip(),
        "consignment_zone": consignment_zone,
        "weighing_form": body.weighingForm,
        "gross_weight": float(body.grossWeight) if body.weighingForm else 0,
        "gross_min": float(body.grossMin) if body.weighingForm else 0,
        "gross_max": float(body.grossMax) if body.weighingForm else 0,
        "weighing_entries": _weighing_entries(float(body.grossWeight), float(body.grossMin), float(body.grossMax)) if body.weighingForm else [],
        "document_links": [],
        "document_progress": so_progress,
        "so_document_progress": so_progress if body.documentType == "SO" else {},
        "document_parties": resolved_document_parties,
        "so_document_parties": so_document_parties if body.documentType == "SO" else {},
        "document_status": "Menunggu Pemuatan",
        "loading_cost": loading_cost,
        "loading_fee_payments": [],
        "loading_fee_payment_total": 0.0,
        "loading_fee_payment_status": "TIDAK_DITAGIH" if loading_cost["chargeable"] <= 0 else "BELUM_DIBAYAR",
        "items": load_items,
        "total_unit": total_unit,
        "total_berat": total_berat,
        "status": "Menunggu",
        "created_by": user.get("name", ""),
        "started_by": "",
        "completed_by": "",
        "surat_jalan_id": "",
        "surat_jalan_no": "",
    }
    await db.outbound_loads.insert_one(dict(doc))
    try:
        if body.documentType in PARTIAL_DOCUMENT_TYPES:
            await _persist_so_documents(so_documents, user.get("name", ""))
    except Exception:
        await db.outbound_loads.delete_one({"id": doc["id"]})
        raise
    return doc


@router.get("/loading-costs")
async def get_loading_costs(date: str = "", user: dict = Depends(require_cost_view)):
    target_date = date.strip() or operational_now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Tanggal harus YYYY-MM-DD") from exc
    loads = await db.outbound_loads.find({"status": "Selesai", "operational_date": target_date}, {"_id": 0}).sort("completed_at", 1).to_list(5000)
    rows, totals = [], {"labor": 0.0, "daily": 0.0, "warehouse": 0.0, "total": 0.0, "chargeable": 0.0, "collected": 0.0}
    groups = {name: {"labor": 0.0, "daily": 0.0, "warehouse": 0.0, "total": 0.0, "chargeable": 0.0, "collected": 0.0} for name in ("GRUP 1 - GBB 17-20", "GRUP 2 - MP1/21-24", "GRUP 3 - RTR")}
    for load in loads:
        eligible_items = [
            item for item in load.get("items", [])
            if str((item.get("loadingFee") or {}).get("mode") or "").strip().upper() != "TERMASUK"
            and not bool((item.get("loadingFee") or {}).get("settlementExcluded", False))
        ]
        # Hitung ulang dari item eligible agar data lama ber-mode TERMASUK
        # tidak ikut lagi ke flow pembayaran harian.
        cost = {
            key: sum(float((item.get("loadingFee") or {}).get(key, 0) or 0) for item in eligible_items)
            for key in ("labor", "daily", "warehouse", "total", "chargeable")
        }
        for key in ("labor", "daily", "warehouse", "total", "chargeable"):
            totals[key] += cost[key]
        collected = float(load.get("loading_fee_payment_total", 0) or 0)
        totals["collected"] += collected
        item_groups = defaultdict(lambda: {"labor": 0.0, "daily": 0.0, "warehouse": 0.0, "total": 0.0, "chargeable": 0.0})
        for item in eligible_items:
            group = item.get("crewGroup") or _crew_group(item.get("stackCode") or item.get("location") or load.get("unit_loading"))
            fee = item.get("loadingFee", {}) or {}
            for key in ("labor", "daily", "warehouse", "total", "chargeable"):
                item_groups[group][key] += float(fee.get(key, 0) or 0)
        for group, group_cost in item_groups.items():
            bucket = groups.setdefault(group, {"labor": 0.0, "daily": 0.0, "warehouse": 0.0, "total": 0.0, "chargeable": 0.0, "collected": 0.0})
            for key in ("labor", "daily", "warehouse", "total", "chargeable"):
                bucket[key] += group_cost[key]
        rows.append({"id": load["id"], "antrian": load.get("antrian", ""), "ref": load.get("ref", ""), "documents": load.get("documents", []), "party": load.get("party", ""), "pengambil": load.get("pengambil", ""), "items": load.get("items", []), "cost": cost, "crewGroups": dict(item_groups), "collected": collected, "paymentStatus": load.get("loading_fee_payment_status", "TIDAK_DITAGIH"), "payments": load.get("loading_fee_payments", [])})
    settlements = await db.loading_cost_settlements.find({"date": target_date}, {"_id": 0}).to_list(100)
    settled = {f"{row.get('recipient', '')}:{row.get('group', '')}": row for row in settlements}
    return {"date": target_date, "loads": rows, "totals": {**totals, "outstanding": max(totals["chargeable"] - totals["collected"], 0)}, "groups": {name: {**values, "outstanding": max(values["chargeable"] - values["collected"], 0)} for name, values in groups.items()}, "settlements": settled}


@router.post("/outbound-loads/{load_id}/loading-fee-payment")
async def record_loading_fee_payment(load_id: str, body: LoadingFeePaymentInput, user: dict = Depends(require_write)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load or load.get("status") != "Selesai":
        raise HTTPException(status_code=400, detail="Pembayaran biaya muat hanya dapat dicatat setelah pemuatan selesai")
    chargeable = float((load.get("loading_cost") or {}).get("chargeable", 0) or 0)
    if chargeable <= 0:
        raise HTTPException(status_code=400, detail="SO ini tidak memiliki biaya muat yang ditagihkan kepada pengambil")
    collected = float(load.get("loading_fee_payment_total", 0) or 0)
    amount = float(body.amount)
    if amount > chargeable - collected + 1e-9:
        raise HTTPException(status_code=400, detail="Nominal pembayaran melebihi sisa tagihan biaya muat")
    payment = {"id": new_id(), "time": now_iso(), "amount": amount, "method": body.method, "payer": body.payer.strip() or load.get("pengambil", "") or load.get("party", ""), "note": body.note.strip(), "operator": user.get("name", "")}
    total = collected + amount
    status = "LUNAS" if total + 1e-9 >= chargeable else "SEBAGIAN"
    await db.outbound_loads.update_one({"id": load_id}, {"$push": {"loading_fee_payments": payment}, "$set": {"loading_fee_payment_total": total, "loading_fee_payment_status": status}})
    return await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})


@router.post("/loading-costs/{date}/settle")
async def settle_loading_cost(date: str, body: DailyLoadingSettlementInput, user: dict = Depends(require_write)):
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Tanggal harus YYYY-MM-DD") from exc
    key = "labor" if body.recipient == "BURUH" else "daily"
    loads = await db.outbound_loads.find(
        {
            "status": "Selesai",
            "$or": [
                {"operational_date": date},
                {"operational_date": {"$in": ["", None]}, "completed_at": {"$regex": f"^{date}"}},
                {"operational_date": {"$in": ["", None]}, "created_at": {"$regex": f"^{date}"}},
            ],
        },
        {"_id": 0, "loading_cost": 1, "items": 1},
    ).to_list(5000)
    raw_group = body.group.strip()
    group = _crew_group(raw_group) if raw_group else ""
    if raw_group and not group:
        raise HTTPException(status_code=400, detail="Grup pemuatan tidak dikenali. Pilih Grup 1, Grup 2, atau Grup 3.")
    amount = 0.0
    for load in loads:
        if group:
            for item in load.get("items", []):
                fee = item.get("loadingFee") or {}
                if str(fee.get("mode") or "").strip().upper() == "TERMASUK" or bool(fee.get("settlementExcluded", False)):
                    continue
                item_group = _crew_group(item.get("crewGroup") or item.get("stackCode") or item.get("location") or load.get("unit_loading"))
                if item_group == group:
                    amount += float(fee.get(key, 0) or 0)
        else:
            for item in load.get("items", []):
                fee = item.get("loadingFee") or {}
                if str(fee.get("mode") or "").strip().upper() == "TERMASUK" or bool(fee.get("settlementExcluded", False)):
                    continue
                amount += float(fee.get(key, 0) or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Tidak ada biaya yang perlu dibayarkan untuk grup/tanggal ini")
    doc = {"date": date, "recipient": body.recipient, "group": group, "amount": amount, "settledAt": now_iso(), "settledBy": user.get("name", ""), "note": body.note.strip()}
    await db.loading_cost_settlements.update_one(
        {"date": date, "recipient": body.recipient, "group": group},
        {"$set": doc, "$push": {"history": dict(doc)}},
        upsert=True,
    )
    return doc


@router.put("/outbound-loads/{load_id}/edit")
async def edit_outbound_load(load_id: str, body: OutboundEditInput, user: dict = Depends(require_admin)):
    """Koreksi dokumen, kendaraan, sopir, dan kuantum sebelum pemuatan dimulai."""
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Data pemuatan tidak ditemukan")
    if load.get("gst_package"):
        raise HTTPException(409, "Untuk mengubah komposisi paket, batalkan antrean lalu buat ulang dari Memo")
    if load.get("status") != "Menunggu":
        raise HTTPException(status_code=400, detail="Pengeluaran hanya dapat diedit saat masih menunggu pemuatan")

    documents = []
    for value in body.documents:
        value = _doc_key(value)
        if value and value not in documents:
            documents.append(value)
    if len(documents) != len(body.documents):
        raise HTTPException(status_code=400, detail="Nomor dokumen wajib diisi dan tidak boleh duplikat")
    expected = {"SO": "SO/", "TM": "TM", "CT": "CT", "ND": "ND", "MEMO": "MEMO"}[load.get("document_type", "SO")]
    if any(not number.upper().startswith(expected) for number in documents):
        raise HTTPException(status_code=400, detail=f"Nomor dokumen tidak sesuai jenis {load.get('document_type', 'SO')}")

    original_items = list(load.get("items") or [])
    if len(body.items) != len(original_items) or [item.productId for item in body.items] != [item.get("productId") for item in original_items]:
        raise HTTPException(status_code=400, detail="Edit hanya dapat mengubah kuantum dan nomor dokumen pada baris komoditas yang sama")

    item_refs = [_doc_key(item.documentNo) for item in body.items]
    if len(documents) > 1:
        if any(not item_ref for item_ref in item_refs):
            raise HTTPException(status_code=400, detail="Pilih nomor dokumen pada setiap komoditas")
        if any(item_ref not in documents for item_ref in item_refs):
            raise HTTPException(status_code=400, detail="Dokumen komoditas belum didaftarkan")
        missing = [number for number in documents if number not in item_refs]
        if missing:
            raise HTTPException(status_code=400, detail=f"Dokumen belum memiliki komoditas: {', '.join(missing)}")
    elif any(item_ref and item_ref not in documents for item_ref in item_refs):
        raise HTTPException(status_code=400, detail="Dokumen komoditas belum didaftarkan")

    requested = defaultdict(float)
    channel_requested = defaultdict(float)
    for item in body.items:
        requested[item.productId] += float(item.qty)
    products = {}
    field = "damaged" if load.get("kondisi") == "RUSAK" else "stock"
    for product_id, qty in requested.items():
        product = await db.products.find_one({"id": product_id}, {"_id": 0})
        if not product:
            raise HTTPException(status_code=404, detail="Produk pengeluaran tidak ditemukan")
        _validate_pack_qty(product, qty)
        available = max(float(product.get(field, 0) or 0) - await _reserved_qty(product_id, load.get("kondisi", "BAIK"), exclude_id=load_id), 0)
        if qty > available + 1e-9:
            raise HTTPException(status_code=400, detail=f"Stok tersedia untuk {product.get('name', 'produk')} tidak mencukupi")
        products[product_id] = product

    for item in body.items:
        channel = normalize_channel(item.channel, normalize_channel(products[item.productId].get("channel")))
        channel_requested[(item.productId, channel)] += float(item.qty)
    for (product_id, channel), qty in channel_requested.items():
        product = products[product_id]
        await ensure_channel_stock(product)
        available = max(channel_balance(product, channel, field) - await _reserved_qty(product_id, load.get("kondisi", "BAIK"), exclude_id=load_id, channel=channel), 0)
        if qty > available + 1e-9:
            raise HTTPException(status_code=400, detail=f"Stok {channel} untuk {product.get('name', 'produk')} tidak mencukupi")

    edit_so_documents = []
    edit_so_progress = {}
    if load.get("document_type") in PARTIAL_DOCUMENT_TYPES:
        edit_so_documents, edit_so_progress = await _prepare_so_documents(
            refs=documents,
            body_items=body.items,
            products=products,
            party=load.get("party", ""),
            document_parties=load.get("document_parties") or load.get("so_document_parties") or {},
            exclude_load_id=load_id,
        )

    revised_items = []
    edit_fefo_guides = {}
    for index, submitted in enumerate(body.items):
        previous = dict(original_items[index])
        product = products[submitted.productId]
        qty = float(submitted.qty)
        document_no = _doc_key(submitted.documentNo) or documents[0]
        stack_code = str(submitted.stackCode or previous.get("stackCode") or "").strip().upper()
        if load.get("kondisi", "BAIK") == "BAIK" and not stack_code:
            raise HTTPException(status_code=400, detail=f"Pilih tumpukan asal untuk {product.get('name', '')} agar kontrol FEFO tetap tercatat")
        if stack_code:
            allocation = await db.stack_allocations.find_one({"productId": submitted.productId, "stackCode": stack_code}, {"_id": 0, "primaryQty": 1})
            physical = float((allocation or {}).get("primaryQty", 0) or 0)
            reserved, available = await available_stack_qty(submitted.productId, stack_code, physical, exclude_load_id=load_id)
            if not allocation or qty > available + 1e-9:
                raise HTTPException(status_code=400, detail=f"Stok {product.get('name', '')} pada {stack_code} tidak mencukupi. Fisik {physical:g}, reservasi antrean lain {reserved:g}, tersedia {available:g}")
        exception_reason = submitted.fefoExceptionReason.strip() or str(previous.get("fefoExceptionReason") or "").strip()
        guide = {}
        selection_status = previous.get("fefoSelectionStatus", "NOT_APPLICABLE")
        if load.get("kondisi", "BAIK") == "BAIK":
            if submitted.productId not in edit_fefo_guides:
                edit_fefo_guides[submitted.productId] = await get_fefo_pick_guide(submitted.productId)
            guide = edit_fefo_guides[submitted.productId]
            is_exception = selection_requires_reason(guide, stack_code)
            if is_exception and not exception_reason:
                raise HTTPException(status_code=400, detail=f"Tumpukan {stack_code} bukan prioritas FEFO. Isi alasan pengecualian sebelum menyimpan edit.")
            selection_status = "EXCEPTION" if is_exception else ("PRIORITY" if stack_code in guide.get("recommendedStacks", []) else "NO_GUIDE")
        channel = normalize_channel(submitted.channel, normalize_channel(product.get("channel")))
        revised_items.append({**previous, "documentNo": document_no, "qty": qty, "channel": channel, "berat": float(product.get("weight", 0) or 0) * qty, "loadingFee": _loading_fee(product, qty, charge_mode_override=(previous.get("loadingFee") or {}).get("mode", "")), "stackCode": stack_code, "crewGroup": _crew_group(stack_code or product.get("location", "")), "fefoPolicy": guide.get("policy", previous.get("fefoPolicy", "")) if guide else previous.get("fefoPolicy", ""), "fefoMode": guide.get("mode", previous.get("fefoMode", "")) if guide else previous.get("fefoMode", ""), "fefoRecommendedStacks": guide.get("recommendedStacks", previous.get("fefoRecommendedStacks", [])) if guide else previous.get("fefoRecommendedStacks", []), "fefoSelectionStatus": selection_status, "fefoExceptionReason": exception_reason if selection_status == "EXCEPTION" else "", "documentQty": next(row["orderedQty"] for row in edit_so_progress[document_no] if row["productId"] == submitted.productId)})

    if load.get("kondisi", "BAIK") == "BAIK":
        edit_by_stack = defaultdict(float)
        for item in revised_items:
            edit_by_stack[(item["productId"], item["stackCode"])] += float(item.get("qty", 0) or 0)
        for (product_id, stack_code), qty in edit_by_stack.items():
            allocation = await db.stack_allocations.find_one({"productId": product_id, "stackCode": stack_code}, {"_id": 0, "primaryQty": 1})
            physical = float((allocation or {}).get("primaryQty", 0) or 0)
            reserved, available = await available_stack_qty(product_id, stack_code, physical, exclude_load_id=load_id)
            if qty > available + 1e-9:
                raise HTTPException(status_code=400, detail=f"Total edit pada {stack_code} melebihi stok tersedia setelah reservasi antrean lain ({available:g})")

    now = now_iso()
    old_snapshot = {"documents": load.get("documents", []), "polisi": load.get("polisi", ""), "pengambil": load.get("pengambil", ""), "items": original_items}
    loading_cost = {key: sum(float(item.get("loadingFee", {}).get(key, 0) or 0) for item in revised_items) for key in ("labor", "daily", "warehouse", "total", "chargeable")}
    changes = {
        "documents": documents, "ref": documents[0], "polisi": body.polisi.strip(), "pengambil": body.pengambil.strip(),
        "items": revised_items, "total_unit": sum(float(item.get("qty", 0) or 0) for item in revised_items),
        "total_berat": sum(float(item.get("berat", 0) or 0) for item in revised_items), "loading_cost": loading_cost,
        "document_progress": edit_so_progress,
        "document_parties": {doc["documentNo"]: doc["party"] for doc in edit_so_documents},
        "so_document_progress": edit_so_progress if load.get("document_type") == "SO" else load.get("so_document_progress", {}),
        "edit_history": list(load.get("edit_history") or []) + [{"time": now, "by": user.get("name", ""), "before": old_snapshot}],
        "updated_at": now,
    }
    await db.outbound_loads.update_one({"id": load_id}, {"$set": changes})
    try:
        if load.get("document_type") in PARTIAL_DOCUMENT_TYPES:
            await _persist_so_documents(edit_so_documents, user.get("name", ""))
    except Exception:
        await db.outbound_loads.replace_one({"id": load_id}, dict(load), upsert=False)
        raise
    return await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})


@router.put("/outbound-loads/{load_id}/vehicle-plate")
async def change_outbound_vehicle_plate(
    load_id: str,
    body: VehiclePlateCorrectionInput,
    user: dict = Depends(require_write),
):
    """Ganti plat kendaraan ketika pemuatan sedang berjalan tanpa menyentuh stok/dokumen."""
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Data pemuatan tidak ditemukan")
    if load.get("status") != "Sedang Dimuat":
        raise HTTPException(status_code=409, detail="Plat nomor hanya dapat diganti saat status Sedang Dimuat")

    old_plate = str(load.get("polisi") or "").strip().upper()
    new_plate = " ".join(str(body.polisi or "").strip().upper().split())
    reason = body.reason.strip()
    if not new_plate:
        raise HTTPException(status_code=400, detail="Plat nomor baru wajib diisi")
    if new_plate == old_plate:
        raise HTTPException(status_code=400, detail="Plat nomor baru masih sama dengan plat nomor saat ini")

    timestamp = now_iso()
    event_id = new_id()
    event = {
        "id": event_id,
        "time": timestamp,
        "by": user.get("name", ""),
        "oldPlate": old_plate,
        "newPlate": new_plate,
        "reason": reason,
        "statusAtCorrection": load.get("status", ""),
    }

    result = await db.outbound_loads.update_one(
        {"id": load_id, "status": "Sedang Dimuat", "polisi": load.get("polisi", "")},
        {
            "$set": {
                "polisi": new_plate,
                "updated_at": timestamp,
                "last_vehicle_plate_correction": event,
            },
            "$push": {"vehicle_plate_history": event},
        },
    )
    if not result.modified_count:
        raise HTTPException(status_code=409, detail="Data kendaraan berubah saat koreksi. Muat ulang lalu coba lagi.")

    audit_id = new_id()
    try:
        await db.transactions.insert_one({
            "id": audit_id,
            "operation_id": audit_id,
            "load_id": load_id,
            "time": timestamp,
            "ref": load.get("ref", ""),
            "type": "KOREKSI",
            "kondisi": "DOKUMEN",
            "document_type": "KOREKSI_PLAT_KENDARAAN",
            "product": "Koreksi plat kendaraan pemuatan",
            "change": 0,
            "unit": "",
            "operator": user.get("name", ""),
            "keterangan": reason,
            "correction_reason": reason,
            "old_plate": old_plate,
            "new_plate": new_plate,
            "bon_no": load.get("bon_no", ""),
            "antrian": load.get("antrian", ""),
            "correction_event_id": event_id,
        })
    except Exception:
        await db.outbound_loads.update_one(
            {"id": load_id, "polisi": new_plate},
            {
                "$set": {"polisi": load.get("polisi", ""), "updated_at": load.get("updated_at", "")},
                "$pull": {"vehicle_plate_history": {"id": event_id}},
                "$unset": {"last_vehicle_plate_correction": ""},
            },
        )
        raise

    return await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})


@router.post("/outbound-loads/{load_id}/cancel")
async def cancel_outbound_load(load_id: str, body: DocumentCancelInput, user: dict = Depends(require_write)):
    """Batalkan dokumen sebelum pemuatan selesai tanpa menghapus jejak antrian."""
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Data pemuatan tidak ditemukan")
    original_status = str(load.get("status") or "")
    if original_status not in {"Menunggu", "Sedang Dimuat"}:
        raise HTTPException(status_code=400, detail="Pembatalan hanya dapat dilakukan sebelum Selesai Muat. Dokumen yang sudah selesai harus dikoreksi melalui Retur atau dokumen balik.")

    documents = list(load.get("documents") or [load.get("ref", "")])
    requested = body.documentNo.strip()
    targets = documents if not requested or requested.upper() == "SEMUA" else [requested]
    unknown = [number for number in targets if number not in documents]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Dokumen tidak ditemukan pada antrian ini: {', '.join(unknown)}")

    previous_ref = load.get("ref", "")
    cancelled_items = [item for item in load.get("items", []) if (item.get("documentNo") or previous_ref) in targets]
    retained_items = [item for item in load.get("items", []) if (item.get("documentNo") or previous_ref) not in targets]
    if not cancelled_items:
        raise HTTPException(status_code=400, detail="Tidak ada komoditas yang dapat dibatalkan untuk dokumen tersebut")

    remaining_documents = [number for number in documents if number not in targets]
    event = {
        "id": new_id(), "documents": targets, "items": cancelled_items,
        "reason": body.reason.strip(), "cancelledAt": now_iso(), "cancelledBy": user.get("name", ""),
    }
    history = list(load.get("cancellation_history") or []) + [event]
    changes = {
        "items": retained_items, "documents": remaining_documents,
        "ref": remaining_documents[0] if remaining_documents else previous_ref,
        "cancellation_history": history,
        "cancelled_documents": list(load.get("cancelled_documents") or []) + targets,
        "document_status": "Dibatalkan Sebagian" if retained_items else "Dibatalkan",
        # Bila pembatalan hanya sebagian saat proses muat sudah dimulai, kendaraan
        # tetap Sedang Dimuat untuk dokumen yang tersisa. Membatalkan seluruh
        # dokumen mengakhiri antrian dan otomatis melepas seluruh reservasi.
        "status": original_status if retained_items else "Dibatalkan",
        "updated_at": now_iso(),
    }
    await db.outbound_loads.update_one({"id": load_id}, {"$set": changes})
    return await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})


@router.post("/outbound-loads/{load_id}/start")
async def start_outbound_load(load_id: str, user: dict = Depends(require_write)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Data pemuatan tidak ditemukan")
    if load.get("status") == "Dibatalkan":
        raise HTTPException(status_code=400, detail="Pemuatan sudah dibatalkan")
    if load.get("status") == "Selesai":
        raise HTTPException(status_code=400, detail="Pemuatan sudah selesai")
    if load.get("status") == "Sedang Dimuat":
        return load

    now = now_iso()
    await db.outbound_loads.update_one(
        {"id": load_id, "status": "Menunggu"},
        {"$set": {"status": "Sedang Dimuat", "started_at": now, "started_by": user.get("name", "")}},
    )
    return await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})


@router.post("/outbound-loads/{load_id}/complete")
async def complete_outbound_load(load_id: str, body: LoadingCompletionInput | None = None, user: dict = Depends(require_write)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Data pemuatan tidak ditemukan")

    if load.get("status") == "Selesai":
        sj = None
        if load.get("surat_jalan_id"):
            sj = await db.surat_jalan.find_one({"id": load["surat_jalan_id"]}, {"_id": 0})
        return {"load": load, "suratJalan": sj}

    if load.get("status") != "Sedang Dimuat":
        raise HTTPException(status_code=400, detail="Pemuatan harus dimulai sebelum dapat diselesaikan")

    operation_id = new_id()
    completed_at = now_iso()
    completed_local = operational_now()
    fee_settings = await db.settings.find_one({"_id": "app"}, {"_id": 0, "holidays": 1}) or {}
    started_local = local_datetime(load.get("started_at"), completed_local.tzinfo) or completed_local
    # Hari libur mengikuti hari aktivitas dimulai, bukan waktu Bon dicetak
    # dan bukan semata-mata waktu completion.
    loading_holiday = holiday_from_settings(started_local, fee_settings.get("holidays") or [])
    split_inputs = {row.index: float(row.normalQtyBefore1600) for row in (body.items if body else [])}
    final_items = []
    for index, original in enumerate(load.get("items", [])):
        item = dict(original)
        qty = float(item.get("qty", 0) or 0)
        normal_before_cutoff = split_inputs.get(index)
        split = work_split(started_local, completed_local, qty, normal_before_cutoff)
        product_for_fee = await db.products.find_one({"id": item.get("productId")}, {"_id": 0}) or item
        item["loadingFee"] = _loading_fee(
            product_for_fee,
            qty,
            completed_local,
            charge_mode_override=(item.get("loadingFee") or {}).get("mode", ""),
            overtime_qty=split["overtimeQty"],
            holiday_override=loading_holiday,
        )
        item["loadingWork"] = {
            **split,
            "startedAt": load.get("started_at", ""),
            "completedAt": completed_at,
            "cutoff": "16:00",
        }
        item["crewGroup"] = item.get("crewGroup") or _crew_group(item.get("stackCode") or item.get("location") or load.get("unit_loading"))
        final_items.append(item)
    final_loading_cost = {key: sum(float(item.get("loadingFee", {}).get(key, 0) or 0) for item in final_items) for key in ("labor", "daily", "warehouse", "total", "chargeable")}
    total_regular = sum(float((item.get("loadingWork") or {}).get("regularQty", 0) or 0) for item in final_items)
    total_overtime = sum(float((item.get("loadingWork") or {}).get("overtimeQty", 0) or 0) for item in final_items)
    work_status = "NORMAL" if total_overtime <= 1e-9 else "LEMBUR_PENUH" if total_regular <= 1e-9 else "LEMBUR_PARSIAL"
    stock_changes = []
    stack_changes = []
    transactions = []
    kondisi = load.get("kondisi", "BAIK")
    field = "damaged" if kondisi == "RUSAK" else "stock"

    try:
        for item in load.get("items", []):
            qty = float(item.get("qty", 0) or 0)
            if qty <= 0:
                continue
            product = await db.products.find_one({"id": item.get("productId")}, {"_id": 0})
            if not product:
                raise HTTPException(status_code=404, detail=f"Produk {item.get('name', '')} tidak ditemukan")
            if item.get("stackCode") and kondisi == "BAIK":
                from_stack = await db.stack_allocations.find_one({"productId": product["id"], "stackCode": item["stackCode"]}, {"_id": 0, "primaryQty": 1})
                if not from_stack or float(from_stack.get("primaryQty", 0) or 0) + 1e-9 < qty:
                    raise HTTPException(status_code=400, detail=f"Stok {product.get('name', '')} pada {item['stackCode']} tidak mencukupi")

            channel = normalize_channel(item.get("channel"), normalize_channel(product.get("channel")))
            await ensure_channel_stock(product)
            result = await db.products.update_one(
                {"id": product["id"], field: {"$gte": qty}, f"channelStock.{channel}.{field}": {"$gte": qty}},
                {"$inc": {field: -qty, f"channelStock.{channel}.{field}": -qty}},
            )
            if result.matched_count == 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"Stok {product.get('name', '')} berubah atau tidak mencukupi. Periksa stok lalu coba lagi.",
                )
            stock_changes.append({"productId": product["id"], "qty": qty, "field": field, "channel": channel})
            if item.get("stackCode") and kondisi == "BAIK":
                await decrease_stack_allocation(product["id"], item["stackCode"], qty, user.get("name", "Sistem (pengeluaran)"))
                stack_changes.append({"product": product, "stackCode": item["stackCode"], "qty": qty})

            transactions.append({
                "id": new_id(),
                "operation_id": operation_id,
                "load_id": load["id"],
                "time": completed_at,
                "ref": item.get("documentNo") or load.get("ref") or load.get("antrian", ""),
                "source_document": item.get("documentNo") or load.get("ref", ""),
                "stackCode": item.get("stackCode", ""),
                "bon_no": load.get("bon_no", ""),
                "antrian": load.get("antrian", ""),
                "type": "KELUAR",
                "kondisi": kondisi,
                "product": product.get("name", ""),
                "sku": product.get("sku", ""),
                "change": -qty,
                "unit": product.get("unit", ""),
                "weight": float(product.get("weight", 0) or 0),
                "total_weight": float(product.get("weight", 0) or 0) * qty,
                "secondary": product.get("secondary", ""),
                "secondaryQty": float(product.get("secondaryQty", 0) or 0),
                "channel": channel,
                "penerima": (load.get("document_parties") or load.get("so_document_parties") or {}).get(
                    _doc_key(item.get("documentNo") or load.get("ref", "")),
                    load.get("party", "-"),
                ),
                "pengambil": load.get("pengambil", ""),
                "polisi": load.get("polisi", ""),
                "operator": user.get("name", ""),
                "keterangan": load.get("keterangan", ""),
                "document_type": load.get("document_type", "SO"),
                "transfer_scope": load.get("transfer_scope", ""),
                "process_mo_no": load.get("process_mo_no", ""),
                "parent_document": "",
                **({"gst_package": load["gst_package"]} if load.get("gst_package") else {}),
                "request_document": load.get("request_document", ""),
                "consignment_destination": load.get("consignment_destination", ""),
                "consignment_zone": load.get("consignment_zone", ""),
                "fefo_policy": item.get("fefoPolicy", ""),
                "fefo_mode": item.get("fefoMode", ""),
                "fefo_selection_status": item.get("fefoSelectionStatus", ""),
                "fefo_exception_reason": item.get("fefoExceptionReason", ""),
            })

        op_now = operational_now()
        month_key = op_now.strftime("%Y%m")
        month_prefix = f"SJ/09100-09200/{month_key}/"
        sj_floor = await max_suffix(db.surat_jalan, "no", month_prefix)
        sj_number = await next_sequence(f"surat-jalan:{month_key}", sj_floor)
        sj_id = new_id()
        sj_no = f"{month_prefix}{sj_number:04d}"
        sj = {
            "id": sj_id,
            "operation_id": operation_id,
            "load_id": load["id"],
            "no": sj_no,
            "format_version": "SJ_A4_HALF_V3",
            "bon_no": load.get("bon_no", ""),
            "antrian": load.get("antrian", ""),
            "operational_date": load.get("operational_date", op_now.strftime("%Y-%m-%d")),
            "time": completed_at,
            "penerima": load.get("party", "-"),
            "document_parties": load.get("document_parties", {}),
            "so_document_parties": load.get("so_document_parties", {}),
            "pengambil": load.get("pengambil", ""),
            "polisi": load.get("polisi", ""),
            "unit_loading": load.get("unit_loading", ""),
            "operator": user.get("name", ""),
            "status": "Selesai",
            "ref": load.get("ref", ""),
            "document_type": load.get("document_type", "SO"),
            "transfer_scope": load.get("transfer_scope", ""),
            "process_mo_no": load.get("process_mo_no", ""),
            **({"gst_package": load["gst_package"]} if load.get("gst_package") else {}),
            "request_document": load.get("request_document", ""),
            "consignment_destination": load.get("consignment_destination", ""),
            "consignment_zone": load.get("consignment_zone", ""),
            "documents": load.get("documents", [load.get("ref", "")]),
            "items": [
                {
                    "productId": item.get("productId", ""),
                    "name": item.get("name", ""),
                    "sku": item.get("sku", ""),
                    "channel": item.get("channel", ""),
                    "qty": float(item.get("qty", 0) or 0),
                    "unit": item.get("unit", ""),
                    "berat": float(item.get("berat", 0) or 0),
                    "stackCode": item.get("stackCode", ""),
                    "location": item.get("stackCode") or item.get("location", ""),
                    "documentNo": item.get("documentNo", load.get("ref", "")),
                    "secondary": item.get("secondary", ""),
                    "secondaryQty": float(item.get("secondaryQty", 0) or 0),
                    "measureUnit": item.get("measureUnit", "kg") or "kg",
                    "sec": (
                        f"{int(float(item.get('qty', 0) or 0) // float(item.get('secondaryQty', 0) or 1))} "
                        f"{item.get('secondary', '')} + "
                        f"{int(float(item.get('qty', 0) or 0) % float(item.get('secondaryQty', 0) or 1))} "
                        f"{item.get('unit', '')}"
                        if float(item.get("secondaryQty", 0) or 0) > 0
                        else ""
                    ),
                }
                for item in load.get("items", [])
            ],
            "berat": float(load.get("total_berat", 0) or 0),
            "unit": float(load.get("total_unit", 0) or 0),
            "issued_at": completed_at,
        }

        if transactions:
            await db.transactions.insert_many([dict(txn) for txn in transactions])
        await db.surat_jalan.insert_one(dict(sj))
        load_result = await db.outbound_loads.update_one(
            {"id": load_id, "status": "Sedang Dimuat"},
            {"$set": {
                "status": "Selesai",
                "completed_at": completed_at,
                "completed_by": user.get("name", ""),
                "items": final_items,
                "loading_cost": {
                    **final_loading_cost,
                    "group": _crew_group(load.get("unit_loading", "")),
                    "overtime": total_overtime > 1e-9,
                    "holiday": loading_holiday,
                    "regularQty": total_regular,
                    "overtimeQty": total_overtime,
                    "workStatus": work_status,
                    "startedAt": load.get("started_at", ""),
                    "completedAt": completed_at,
                    "cutoff": "16:00",
                },
                "surat_jalan_id": sj_id,
                "surat_jalan_no": sj_no,
                "document_status": "Menunggu CR/SO" if load.get("document_type") == "CT" else "Menunggu SO/Retur" if load.get("document_type") in {"MEMO", "ND"} else "Selesai",
            }},
        )
        if load_result.matched_count == 0:
            raise HTTPException(status_code=409, detail="Status pemuatan berubah. Muat ulang lalu periksa transaksi.")

    except Exception:
        await db.transactions.delete_many({"operation_id": operation_id})
        await db.surat_jalan.delete_many({"operation_id": operation_id})
        for change in reversed(stack_changes):
            try:
                await allocate_stock_to_stack(change["product"], change["stackCode"], change["qty"], "Sistem (rollback pengeluaran)")
            except Exception:
                pass
        for change in reversed(stock_changes):
            await db.products.update_one(
                {"id": change["productId"]},
                {"$inc": {change["field"]: change["qty"], f"channelStock.{change['channel']}.{change['field']}": change["qty"]}},
            )
        raise

    for product_id in {item.get("productId") for item in load.get("items", []) if item.get("productId")}:
        await reconcile_product_allocations(product_id)

    updated = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    return {"load": updated, "suratJalan": sj}


def _item_source_document(load: dict, item: dict) -> str:
    return str(item.get("documentNo") or load.get("ref") or "").strip()


def _source_product_totals(load: dict, source_document_no: str) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for item in load.get("items", []):
        if _item_source_document(load, item) != source_document_no:
            continue
        product_id = item.get("productId", "")
        if not product_id:
            continue
        row = rows.setdefault(product_id, {**item, "qty": 0.0, "documentNo": source_document_no})
        row["qty"] += float(item.get("qty", 0) or 0)
    return rows


def _resolve_source_document(load: dict, requested: str = "") -> str:
    documents = [str(value or "").strip() for value in (load.get("documents") or [load.get("ref", "")]) if str(value or "").strip()]
    source = str(requested or "").strip()
    if not source:
        if len(documents) > 1:
            raise HTTPException(status_code=400, detail="Pilih satu dokumen sumber ND/Memo/CT terlebih dahulu")
        source = documents[0] if documents else str(load.get("ref") or "").strip()
    if source not in documents:
        raise HTTPException(status_code=400, detail="Dokumen sumber tidak terdapat pada pengeluaran ini")
    return source


def _linked_totals(load: dict, product_id: str, source_document_no: str = "") -> tuple[float, float]:
    target = str(source_document_no or load.get("ref") or "").strip()
    returned = sold = 0.0
    for link in load.get("document_links", []):
        # SO baru dapat merealisasikan lebih dari satu dokumen sumber sekaligus.
        # Struktur legacy (sourceDocumentNo + items) tetap dibaca agar data lama aman.
        if link.get("type") == "SO" and isinstance(link.get("sources"), list):
            for allocation in link.get("sources", []):
                allocation_source = str(allocation.get("sourceDocumentNo") or "").strip()
                if target and allocation_source != target:
                    continue
                for item in allocation.get("items", []):
                    if item.get("productId") == product_id:
                        sold += float(item.get("qty", 0) or 0)
            continue

        link_source = str(link.get("sourceDocumentNo") or load.get("ref") or "").strip()
        if target and link_source != target:
            continue
        for item in link.get("items", []):
            if item.get("productId") != product_id:
                continue
            if (
                link.get("type") in {"RETUR", "CR_FISIK"}
                or (link.get("type") == "CR" and not link.get("administrativeOnly"))
            ):
                returned += float(item.get("goodQty", 0) or 0) + float(item.get("damagedQty", 0) or 0)
            elif link.get("type") == "SO":
                sold += float(item.get("qty", 0) or 0)
    return returned, sold


def _all_source_documents_settled(load: dict) -> bool:
    documents = []
    for item in load.get("items", []):
        source = _item_source_document(load, item)
        if source and source not in documents:
            documents.append(source)
    for source_document in documents:
        for product_id, source in _source_product_totals(load, source_document).items():
            returned, sold = _linked_totals(load, product_id, source_document)
            if returned + sold + 1e-9 < float(source.get("qty", 0) or 0):
                return False
    return True


def _administrative_cr_link(load: dict, source_document_no: str = "") -> dict | None:
    target = str(source_document_no or load.get("ref") or "").strip()
    for link in reversed(load.get("document_links") or []):
        if link.get("type") != "CR" or not link.get("administrativeOnly"):
            continue
        link_source = str(link.get("sourceDocumentNo") or load.get("ref") or "").strip()
        if not target or link_source == target:
            return link
    return None


def _document_link_status(load: dict) -> str:
    if _all_source_documents_settled(load):
        return "Selesai Dokumen"
    links = list(load.get("document_links") or [])
    has_admin_cr = any(link.get("type") == "CR" and link.get("administrativeOnly") for link in links)
    has_so = any(link.get("type") == "SO" for link in links)
    has_cr_physical = any(link.get("type") == "CR_FISIK" for link in links)
    if has_admin_cr:
        if has_so or has_cr_physical:
            return "CR Tercatat · Penyelesaian Sebagian"
        return "CR Tercatat · Menunggu SO/Fisik"
    if has_so:
        return "SO Sebagian · Belum Selesai"
    return_link = next((link for link in reversed(links) if link.get("type") in {"CR", "RETUR"}), None)
    if return_link:
        return f"{return_link.get('type')} Tercatat · Menunggu SO"
    return "Menunggu SO/Retur"


@router.post("/outbound-loads/{load_id}/return")
async def create_consignment_return(load_id: str, body: ConsignmentReturnInput, user: dict = Depends(require_write)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load or load.get("document_type") not in {"CT", "MEMO", "ND"} or load.get("status") != "Selesai":
        raise HTTPException(status_code=400, detail="Pengembalian hanya dapat dibuat dari CT, Memo, atau ND yang sudah selesai dimuat")

    expected_return = "CR" if load.get("document_type") == "CT" else "RETUR"
    if body.returnType != expected_return:
        raise HTTPException(status_code=400, detail=f"Dokumen {load.get('document_type')} harus menggunakan {expected_return}")

    document_no = body.documentNo.strip()
    valid_prefix = ("CR",) if body.returnType == "CR" else ("RT", "RET", "RM")
    if not document_no.upper().startswith(valid_prefix):
        raise HTTPException(status_code=400, detail=f"Nomor pengembalian harus berupa dokumen {body.returnType}")

    source_document = _resolve_source_document(load, body.sourceDocumentNo)
    original = _source_product_totals(load, source_document)
    if not original:
        raise HTTPException(status_code=400, detail="Dokumen sumber tidak memiliki komoditas yang dapat diselesaikan")

    # ------------------------------------------------------------------
    # CT: catat CR sebagai dokumen payung administratif, tanpa stok masuk.
    # Kuantum CR mengikuti kuantum CT sumber. Sesudahnya saldo CR dapat
    # dihabiskan oleh SO dan/atau realisasi fisik.
    # ------------------------------------------------------------------
    if body.administrativeOnly:
        if load.get("document_type") != "CT" or body.returnType != "CR":
            raise HTTPException(status_code=400, detail="CR administratif hanya berlaku untuk dokumen CT")
        if body.physicalRealization:
            raise HTTPException(status_code=400, detail="Mode CR administratif dan realisasi fisik tidak dapat dipakai bersamaan")
        if _administrative_cr_link(load, source_document):
            raise HTTPException(status_code=409, detail="CT ini sudah memiliki dokumen CR administratif")
        if await db.outbound_loads.find_one({
            "$or": [
                {"ref": document_no},
                {"document_links": {"$elemMatch": {"no": document_no, "type": {"$ne": "CR_FISIK"}}}},
            ]
        }):
            raise HTTPException(status_code=409, detail="Nomor CR sudah digunakan")

        administrative_items = []
        for product_id, source in original.items():
            source_qty = float(source.get("qty", 0) or 0)
            returned, sold = _linked_totals(load, product_id, source_document)
            if returned + sold > source_qty + 1e-9:
                raise HTTPException(status_code=409, detail="Realisasi dokumen sumber melebihi kuantum CT")
            administrative_items.append({
                "productId": product_id,
                "name": source.get("name", ""),
                "unit": source.get("unit", ""),
                "channel": source.get("channel", ""),
                "qty": source_qty,
                "administrativeQty": source_qty,
                "goodQty": 0,
                "damagedQty": 0,
                "stackCode": "",
                "placements": [],
            })

        timestamp = now_iso()
        link = {
            "id": new_id(),
            "type": "CR",
            "no": document_no,
            "sourceDocumentNo": source_document,
            "time": timestamp,
            "items": administrative_items,
            "note": body.note.strip(),
            "operator": user.get("name", ""),
            "administrativeOnly": True,
            "physicalReturn": False,
        }
        prospective = {**load, "document_links": [*load.get("document_links", []), link]}
        status = _document_link_status(prospective)
        result = await db.outbound_loads.update_one(
            {"id": load_id},
            {"$push": {"document_links": link}, "$set": {"document_status": status, "updated_at": timestamp}},
        )
        if not result.modified_count:
            raise HTTPException(status_code=409, detail="Data CT berubah saat CR disimpan. Muat ulang lalu coba lagi.")

        try:
            await db.transactions.insert_many([
                {
                    "id": new_id(),
                    "load_id": load_id,
                    "time": timestamp,
                    "ref": document_no,
                    "type": "DOKUMEN",
                    "kondisi": "ADMINISTRATIF",
                    "document_type": "CR",
                    "parent_document": source_document,
                    "product": item["name"],
                    "change": 0,
                    "administrative_qty": item["administrativeQty"],
                    "good_change": 0,
                    "damaged_change": 0,
                    "unit": item["unit"],
                    "channel": item["channel"],
                    "penerima": load.get("party", ""),
                    "operator": user.get("name", ""),
                    "keterangan": body.note.strip(),
                    "administrative_only": True,
                    "physical_return": False,
                    "document_link_id": link["id"],
                }
                for item in administrative_items
            ])
        except Exception:
            await db.outbound_loads.update_one(
                {"id": load_id},
                {
                    "$pull": {"document_links": {"id": link["id"]}},
                    "$set": {"document_status": load.get("document_status", "Selesai"), "updated_at": now_iso()},
                },
            )
            raise
        return link

    # ------------------------------------------------------------------
    # CT: realisasi fisik dari CR administratif yang sudah tercatat.
    # Nomor CR tetap sama. Hanya tahap ini yang menambah stok/tumpukan.
    # ------------------------------------------------------------------
    if body.physicalRealization:
        if load.get("document_type") != "CT" or body.returnType != "CR":
            raise HTTPException(status_code=400, detail="Realisasi fisik CR hanya berlaku untuk dokumen CT")

        cr_no = str(body.crDocumentNo or document_no or "").strip()
        admin_cr = _administrative_cr_link(load, source_document)
        if not admin_cr:
            raise HTTPException(status_code=409, detail="Catat nomor CR administratif terlebih dahulu sebelum realisasi fisik")
        if cr_no and cr_no != str(admin_cr.get("no") or "").strip():
            raise HTTPException(status_code=400, detail=f"Realisasi fisik harus memakai nomor CR {admin_cr.get('no', '')}")
        cr_no = str(admin_cr.get("no") or "").strip()

        if len({item.productId for item in body.items}) != len(body.items):
            raise HTTPException(status_code=400, detail="Produk realisasi fisik CR tidak boleh dicatat lebih dari satu baris")

        link_items, stock_changes, stack_changes = [], [], []
        link_applied = False
        physical_link = None
        try:
            for item in body.items:
                source = original.get(item.productId)
                if not source:
                    raise HTTPException(status_code=400, detail="Produk tidak terdapat pada CT sumber")
                placements = [placement for placement in item.placements if float(placement.goodQty) > 0] or (
                    [ReturnPlacementInput(goodQty=item.goodQty, stackCode=item.stackCode)] if item.goodQty else []
                )
                good_qty = sum(float(placement.goodQty) for placement in placements)
                damaged_qty = float(item.damagedQty)
                qty = good_qty + damaged_qty
                if qty <= 0:
                    continue

                returned, sold = _linked_totals(load, item.productId, source_document)
                remaining = max(float(source.get("qty", 0) or 0) - returned - sold, 0)
                if qty > remaining + 1e-9:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Realisasi fisik {source.get('name', '')} melebihi sisa CR ({remaining:g} {source.get('unit', '')})",
                    )

                product = await db.products.find_one({"id": item.productId}, {"_id": 0})
                if not product:
                    raise HTTPException(status_code=404, detail="Produk realisasi fisik CR tidak ditemukan")
                channel = normalize_channel(source.get("channel"), normalize_channel(product.get("channel")))
                await ensure_channel_stock(product)

                if good_qty:
                    for placement in placements:
                        if placement.stackCode.strip().upper() not in await valid_stack_codes():
                            raise HTTPException(status_code=400, detail=f"Pilih lokasi tumpukan untuk barang Good {source.get('name', '')}")
                    await db.products.update_one(
                        {"id": item.productId},
                        {"$inc": {"stock": good_qty, f"channelStock.{channel}.stock": good_qty}},
                    )
                    stock_changes.append((item.productId, "stock", good_qty, channel))
                    for placement in placements:
                        stack_code = placement.stackCode.strip().upper()
                        await allocate_stock_to_stack(product, stack_code, float(placement.goodQty), user.get("name", ""))
                        stack_changes.append((item.productId, stack_code, float(placement.goodQty)))

                if damaged_qty:
                    await db.products.update_one(
                        {"id": item.productId},
                        {"$inc": {"damaged": damaged_qty, f"channelStock.{channel}.damaged": damaged_qty}},
                    )
                    stock_changes.append((item.productId, "damaged", damaged_qty, channel))

                link_items.append({
                    "productId": item.productId,
                    "name": source.get("name", ""),
                    "unit": source.get("unit", ""),
                    "channel": channel,
                    "goodQty": good_qty,
                    "damagedQty": damaged_qty,
                    "stackCode": placements[0].stackCode.strip().upper() if len(placements) == 1 else "",
                    "placements": [
                        {"goodQty": float(placement.goodQty), "stackCode": placement.stackCode.strip().upper()}
                        for placement in placements
                    ],
                })

            if not link_items:
                raise HTTPException(status_code=400, detail="Isi jumlah barang yang benar-benar kembali secara fisik")

            timestamp = now_iso()
            physical_link = {
                "id": new_id(),
                "type": "CR_FISIK",
                "no": cr_no,
                "crDocumentNo": cr_no,
                "crLinkId": admin_cr.get("id", ""),
                "sourceDocumentNo": source_document,
                "time": timestamp,
                "items": link_items,
                "note": body.note.strip(),
                "operator": user.get("name", ""),
                "administrativeOnly": False,
                "physicalReturn": True,
            }
            prospective = {**load, "document_links": [*load.get("document_links", []), physical_link]}
            status = _document_link_status(prospective)
            result = await db.outbound_loads.update_one(
                {"id": load_id},
                {"$push": {"document_links": physical_link}, "$set": {"document_status": status, "updated_at": timestamp}},
            )
            if not result.modified_count:
                raise HTTPException(status_code=409, detail="Data CT berubah saat realisasi fisik CR. Muat ulang lalu coba lagi.")
            link_applied = True

            await db.transactions.insert_many([
                {
                    "id": new_id(),
                    "load_id": load_id,
                    "time": timestamp,
                    "ref": cr_no,
                    "type": "MASUK",
                    "kondisi": "PENGEMBALIAN",
                    "document_type": "CR_FISIK",
                    "parent_document": source_document,
                    "parent_cr_no": cr_no,
                    "document_link_id": physical_link["id"],
                    "product": item["name"],
                    "change": item["goodQty"] + item["damagedQty"],
                    "good_change": item["goodQty"],
                    "damaged_change": item["damagedQty"],
                    "unit": item["unit"],
                    "channel": item["channel"],
                    "penerima": load.get("party", ""),
                    "operator": user.get("name", ""),
                    "keterangan": body.note.strip(),
                    "physical_return": True,
                }
                for item in link_items
            ])
            return physical_link
        except Exception:
            if physical_link:
                await db.transactions.delete_many({"document_link_id": physical_link.get("id")})
            if link_applied and physical_link:
                await db.outbound_loads.update_one(
                    {"id": load_id},
                    {
                        "$pull": {"document_links": {"id": physical_link["id"]}},
                        "$set": {"document_status": load.get("document_status", "Selesai"), "updated_at": now_iso()},
                    },
                )
            for product_id, stack_code, qty in reversed(stack_changes):
                try:
                    await decrease_stack_allocation(product_id, stack_code, qty, "Sistem (rollback realisasi fisik CR)")
                except Exception:
                    pass
            for product_id, field, qty, channel in reversed(stock_changes):
                await db.products.update_one(
                    {"id": product_id},
                    {"$inc": {field: -qty, f"channelStock.{channel}.{field}": -qty}},
                )
            raise

    # ------------------------------------------------------------------
    # Legacy physical CR/RETUR path. Dipertahankan untuk kompatibilitas data
    # lama dan untuk Memo/ND, tetapi UI CT baru memakai CR administratif dulu.
    # ------------------------------------------------------------------
    if await db.outbound_loads.find_one({"$or": [{"ref": document_no}, {"document_links.no": document_no}]}):
        raise HTTPException(status_code=409, detail="Nomor dokumen pengembalian sudah digunakan")
    if len({item.productId for item in body.items}) != len(body.items):
        raise HTTPException(status_code=400, detail="Produk retur tidak boleh dicatat lebih dari satu baris")

    link_items, stock_changes, stack_changes = [], [], []
    link_applied = False
    link = None
    try:
        for item in body.items:
            source = original.get(item.productId)
            if not source:
                raise HTTPException(status_code=400, detail="Produk retur tidak terdapat pada dokumen sumber yang dipilih")
            placements = [placement for placement in item.placements if float(placement.goodQty) > 0] or (
                [ReturnPlacementInput(goodQty=item.goodQty, stackCode=item.stackCode)] if item.goodQty else []
            )
            good_qty = sum(float(placement.goodQty) for placement in placements)
            qty = good_qty + float(item.damagedQty)
            if qty <= 0:
                continue
            returned, sold = _linked_totals(load, item.productId, source_document)
            if qty > float(source.get("qty", 0) or 0) - returned - sold + 1e-9:
                raise HTTPException(status_code=400, detail=f"Jumlah retur {source.get('name', '')} melebihi sisa dokumen sumber")
            product = await db.products.find_one({"id": item.productId}, {"_id": 0})
            if not product:
                raise HTTPException(status_code=404, detail="Produk pengembalian tidak ditemukan")
            channel = normalize_channel(source.get("channel"), normalize_channel(product.get("channel")))
            await ensure_channel_stock(product)
            if good_qty:
                for placement in placements:
                    if placement.stackCode.strip().upper() not in await valid_stack_codes():
                        raise HTTPException(status_code=400, detail=f"Pilih lokasi tumpukan untuk barang Good {source.get('name', '')}")
                await db.products.update_one({"id": item.productId}, {"$inc": {"stock": good_qty, f"channelStock.{channel}.stock": good_qty}})
                stock_changes.append((item.productId, "stock", good_qty, channel))
                for placement in placements:
                    await allocate_stock_to_stack(product, placement.stackCode, float(placement.goodQty), user.get("name", ""))
                    stack_changes.append((item.productId, placement.stackCode.strip().upper(), float(placement.goodQty)))
            if item.damagedQty:
                await db.products.update_one({"id": item.productId}, {"$inc": {"damaged": float(item.damagedQty), f"channelStock.{channel}.damaged": float(item.damagedQty)}})
                stock_changes.append((item.productId, "damaged", float(item.damagedQty), channel))
            link_items.append({
                "productId": item.productId,
                "name": source.get("name", ""),
                "unit": source.get("unit", ""),
                "channel": channel,
                "goodQty": good_qty,
                "damagedQty": float(item.damagedQty),
                "stackCode": placements[0].stackCode.strip().upper() if len(placements) == 1 else "",
                "placements": [
                    {"goodQty": float(placement.goodQty), "stackCode": placement.stackCode.strip().upper()}
                    for placement in placements
                ],
            })
        if not link_items:
            raise HTTPException(status_code=400, detail="Isi jumlah barang yang dikembalikan")
        link = {
            "id": new_id(),
            "type": body.returnType,
            "no": document_no,
            "sourceDocumentNo": source_document,
            "time": now_iso(),
            "items": link_items,
            "note": body.note.strip(),
            "operator": user.get("name", ""),
        }
        prospective = {**load, "document_links": [*load.get("document_links", []), link]}
        status = _document_link_status(prospective)
        await db.outbound_loads.update_one(
            {"id": load_id},
            {"$push": {"document_links": link}, "$set": {"document_status": status}},
        )
        link_applied = True
        await db.transactions.insert_many([
            {
                "id": new_id(),
                "load_id": load_id,
                "time": link["time"],
                "ref": document_no,
                "type": "MASUK",
                "kondisi": "PENGEMBALIAN",
                "document_type": body.returnType,
                "parent_document": source_document,
                "product": x["name"],
                "change": x["goodQty"] + x["damagedQty"],
                "good_change": x["goodQty"],
                "damaged_change": x["damagedQty"],
                "unit": x["unit"],
                "channel": x["channel"],
                "penerima": load.get("party", ""),
                "operator": user.get("name", ""),
                "keterangan": body.note.strip(),
            }
            for x in link_items
        ])
        return link
    except Exception:
        await db.transactions.delete_many({"load_id": load_id, "ref": document_no, "document_type": body.returnType})
        if link_applied and link:
            await db.outbound_loads.update_one(
                {"id": load_id},
                {"$pull": {"document_links": {"id": link["id"]}}, "$set": {"document_status": load.get("document_status", "Selesai")}},
            )
        for product_id, stack_code, qty in reversed(stack_changes):
            try:
                await decrease_stack_allocation(product_id, stack_code, qty, "Sistem (rollback retur)")
            except Exception:
                pass
        for product_id, field, qty, channel in reversed(stock_changes):
            await db.products.update_one(
                {"id": product_id},
                {"$inc": {field: -qty, f"channelStock.{channel}.{field}": -qty}},
            )
        raise


def _sales_returned_qty(load: dict, product_id: str, source_document_no: str) -> float:
    total = 0.0
    for link in load.get("document_links", []):
        if link.get("type") != "SO_RETUR" or link.get("sourceDocumentNo") != source_document_no:
            continue
        for item in link.get("items", []):
            if item.get("productId") == product_id:
                total += float(item.get("goodQty", 0) or 0) + float(item.get("damagedQty", 0) or 0)
    return total


@router.post("/outbound-loads/{load_id}/sales-return")
async def create_sales_return(load_id: str, body: SalesReturnInput, user: dict = Depends(require_write)):
    """Retur terhadap SO yang sudah selesai; SO asal tidak diubah atau dihapus."""
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load or load.get("document_type") != "SO" or load.get("status") != "Selesai":
        raise HTTPException(status_code=400, detail="Retur SO hanya dapat dibuat dari SO yang sudah selesai dimuat")

    source_no = body.sourceDocumentNo.strip()
    documents = list(load.get("documents") or [load.get("ref", "")])
    if source_no not in documents:
        raise HTTPException(status_code=400, detail="Nomor SO asal tidak terdapat pada pengeluaran ini")
    return_no = body.documentNo.strip()
    if not return_no.upper().startswith(("RT", "RET", "RM")):
        raise HTTPException(status_code=400, detail="Nomor retur harus diawali RT, RET, atau RM")
    if await db.outbound_loads.find_one({"$or": [{"ref": return_no}, {"document_links.no": return_no}]}):
        raise HTTPException(status_code=409, detail="Nomor retur sudah digunakan")
    if len({item.productId for item in body.items}) != len(body.items):
        raise HTTPException(status_code=400, detail="Produk retur tidak boleh dicatat lebih dari satu baris")

    original = {}
    for item in load.get("items", []):
        if (item.get("documentNo") or load.get("ref", "")) != source_no:
            continue
        product_id = item.get("productId")
        original[product_id] = {**item, "qty": float(original.get(product_id, {}).get("qty", 0) or 0) + float(item.get("qty", 0) or 0)}

    link_items, reversals, stack_changes = [], [], []
    link_applied = False
    try:
        for item in body.items:
            source = original.get(item.productId)
            if not source:
                raise HTTPException(status_code=400, detail="Produk retur tidak terdapat pada SO yang dipilih")
            good_qty = float(item.goodQty or 0)
            damaged_qty = float(item.damagedQty or 0)
            qty = good_qty + damaged_qty
            if qty <= 0:
                continue
            if qty > float(source.get("qty", 0) or 0) - _sales_returned_qty(load, item.productId, source_no) + 1e-9:
                raise HTTPException(status_code=400, detail=f"Jumlah retur {source.get('name', '')} melebihi kuantum SO yang belum diretur")
            product = await db.products.find_one({"id": item.productId}, {"_id": 0})
            if not product:
                raise HTTPException(status_code=404, detail="Produk retur tidak ditemukan")
            channel = normalize_channel(source.get("channel"), normalize_channel(product.get("channel")))
            await ensure_channel_stock(product)
            if good_qty:
                stack_code = item.stackCode.strip().upper()
                if stack_code not in await valid_stack_codes():
                    raise HTTPException(status_code=400, detail=f"Pilih satu tumpukan tujuan untuk barang baik {source.get('name', '')}")
                await db.products.update_one({"id": item.productId}, {"$inc": {"stock": good_qty, f"channelStock.{channel}.stock": good_qty}})
                reversals.append((item.productId, "stock", good_qty, channel))
                await allocate_stock_to_stack(product, stack_code, good_qty, user.get("name", ""))
                stack_changes.append((item.productId, stack_code, good_qty))
            if damaged_qty:
                await db.products.update_one({"id": item.productId}, {"$inc": {"damaged": damaged_qty, f"channelStock.{channel}.damaged": damaged_qty}})
                reversals.append((item.productId, "damaged", damaged_qty, channel))
            link_items.append({"productId": item.productId, "name": source.get("name", ""), "unit": source.get("unit", ""), "channel": channel, "goodQty": good_qty, "damagedQty": damaged_qty, "stackCode": item.stackCode.strip().upper() if good_qty else ""})
        if not link_items:
            raise HTTPException(status_code=400, detail="Isi jumlah barang yang diretur")

        link = {"id": new_id(), "type": "SO_RETUR", "no": return_no, "sourceDocumentNo": source_no, "time": now_iso(), "items": link_items, "note": body.note.strip(), "operator": user.get("name", "")}
        await db.outbound_loads.update_one({"id": load_id}, {"$push": {"document_links": link}, "$set": {"document_status": "Retur SO Tercatat"}})
        link_applied = True
        await db.transactions.insert_many([{"id": new_id(), "load_id": load_id, "time": link["time"], "ref": return_no, "type": "MASUK", "kondisi": "RETUR_SO", "document_type": "SO_RETUR", "parent_document": source_no, "product": item["name"], "change": item["goodQty"] + item["damagedQty"], "good_change": item["goodQty"], "damaged_change": item["damagedQty"], "unit": item["unit"], "channel": item["channel"], "penerima": load.get("party", ""), "operator": user.get("name", ""), "keterangan": body.note.strip()} for item in link_items])
        return link
    except Exception:
        await db.transactions.delete_many({"load_id": load_id, "ref": return_no, "document_type": "SO_RETUR"})
        if link_applied:
            await db.outbound_loads.update_one({"id": load_id}, {"$pull": {"document_links": {"id": link["id"]}}, "$set": {"document_status": load.get("document_status", "Selesai")}})
        for product_id, stack_code, qty in reversed(stack_changes):
            try:
                await decrease_stack_allocation(product_id, stack_code, qty, "Sistem (rollback retur SO)")
            except Exception:
                pass
        for product_id, field, qty, channel in reversed(reversals):
            await db.products.update_one({"id": product_id}, {"$inc": {field: -qty, f"channelStock.{channel}.{field}": -qty}})
        raise


@router.post("/outbound-settlements/so")
async def settle_outbound_documents(body: MultiSettlementInput, user: dict = Depends(require_write)):
    from backend.operational_guards import operation_guard, document_lock_keys, product_lock_keys, lock_keys
    keys = lock_keys(document_lock_keys([body.documentNo, *(row.sourceDocumentNo for row in body.sources)]),
                     product_lock_keys(item.productId for row in body.sources for item in row.items),
                     [f"outbound-document:{row.loadId.strip()}" for row in body.sources])
    async with operation_guard(keys):
        return await _settle_outbound_documents(body, user)


async def _settle_outbound_documents(body: MultiSettlementInput, user: dict):
    """Tautkan satu nomor SO ke satu atau beberapa ND/Memo/CT sekaligus.

    Setiap sumber menyimpan alokasi kuantumnya sendiri. Perubahan lintas beberapa
    outbound load dikompensasi/di-rollback bila salah satu update gagal.
    """
    document_no = body.documentNo.strip()
    party = body.party.strip()
    if not document_no.upper().startswith("SO/"):
        raise HTTPException(status_code=400, detail="Nomor penyelesaian harus berupa dokumen SO")
    await ensure_document_not_retired(document_no)
    if not party:
        raise HTTPException(status_code=400, detail="Penerima/Tujuan SO wajib diisi")
    if await db.outbound_loads.find_one({"$or": [{"ref": document_no}, {"document_links.no": document_no}]}):
        raise HTTPException(status_code=409, detail="Nomor SO sudah digunakan")

    source_keys = set()
    resolved = []
    document_types = set()
    loads_by_id = {}

    for allocation in body.sources:
        source_key = (allocation.loadId.strip(), allocation.sourceDocumentNo.strip())
        if source_key in source_keys:
            raise HTTPException(status_code=400, detail="Dokumen sumber yang sama tidak boleh diulang")
        source_keys.add(source_key)

        load = await db.outbound_loads.find_one({"id": allocation.loadId.strip()}, {"_id": 0})
        if not load or load.get("document_type") not in {"CT", "MEMO", "ND"} or load.get("status") != "Selesai":
            raise HTTPException(status_code=400, detail="Semua sumber SO harus berasal dari CT, Memo, atau ND yang sudah selesai dimuat")

        document_types.add(load.get("document_type"))
        source_document = _resolve_source_document(load, allocation.sourceDocumentNo)
        original = _source_product_totals(load, source_document)
        if not original:
            raise HTTPException(status_code=400, detail=f"{source_document} tidak memiliki komoditas yang dapat diselesaikan")
        if len({item.productId for item in allocation.items}) != len(allocation.items):
            raise HTTPException(status_code=400, detail=f"Produk pada {source_document} tidak boleh dicatat lebih dari satu baris")

        items = []
        for item in allocation.items:
            source = original.get(item.productId)
            if not source:
                raise HTTPException(status_code=400, detail=f"Produk SO tidak terdapat pada dokumen sumber {source_document}")
            returned, sold = _linked_totals(load, item.productId, source_document)
            remaining = max(float(source.get("qty", 0) or 0) - returned - sold, 0)
            qty = float(item.qty)
            if qty > remaining + 1e-9:
                raise HTTPException(status_code=400, detail=f"Jumlah SO {source.get('name', '')} melebihi sisa {source_document}")
            items.append({
                "productId": item.productId,
                "name": source.get("name", ""),
                "unit": source.get("unit", ""),
                "channel": source.get("channel", ""),
                "qty": qty,
            })

        if items:
            admin_cr = _administrative_cr_link(load, source_document)
            resolved.append({
                "loadId": load["id"],
                "sourceDocumentNo": source_document,
                "crDocumentNo": str((admin_cr or {}).get("no") or ""),
                "items": items,
                "load": load,
            })
            loads_by_id[load["id"]] = load

    if not resolved:
        raise HTTPException(status_code=400, detail="Isi alokasi kuantum SO pada minimal satu dokumen sumber")
    if len(document_types) > 1:
        raise HTTPException(status_code=400, detail="Satu SO harus menggunakan jenis dokumen sumber yang sama (ND dengan ND, Memo dengan Memo, atau CT dengan CT)")

    batch_id = new_id()
    timestamp = now_iso()
    allocations_by_load = defaultdict(list)
    for allocation in resolved:
        allocations_by_load[allocation["loadId"]].append(allocation)

    applied = []
    transactions = []
    try:
        for load_id, allocations in allocations_by_load.items():
            load = loads_by_id[load_id]
            aggregate = {}
            source_payloads = []
            for allocation in allocations:
                source_items = [dict(item) for item in allocation["items"]]
                source_payloads.append({
                    "sourceDocumentNo": allocation["sourceDocumentNo"],
                    "crDocumentNo": allocation.get("crDocumentNo", ""),
                    "items": source_items,
                })
                for item in source_items:
                    row = aggregate.setdefault(item["productId"], {**item, "qty": 0.0})
                    row["qty"] += float(item["qty"])
                    transactions.append({
                        "id": new_id(),
                        "load_id": load_id,
                        "settlement_batch_id": batch_id,
                        "time": timestamp,
                        "ref": document_no,
                        "type": "DOKUMEN",
                        "kondisi": "—",
                        "document_type": "SO",
                        "parent_document": allocation["sourceDocumentNo"],
                        "parent_cr_no": allocation.get("crDocumentNo", ""),
                        "product": item["name"],
                        "change": 0,
                        "settled_qty": item["qty"],
                        "unit": item["unit"],
                        "channel": item.get("channel", ""),
                        "penerima": party,
                        "pengambil": load.get("pengambil", ""),
                        "polisi": load.get("polisi", ""),
                        "operator": user.get("name", ""),
                        "keterangan": body.note.strip(),
                    })

            source_numbers = [row["sourceDocumentNo"] for row in source_payloads]
            link = {
                "id": new_id(),
                "settlementBatchId": batch_id,
                "type": "SO",
                "no": document_no,
                "sourceDocumentNo": source_numbers[0] if len(source_numbers) == 1 else "",
                "sourceDocumentNos": source_numbers,
                "crDocumentNos": list(dict.fromkeys([row.get("crDocumentNo", "") for row in source_payloads if row.get("crDocumentNo")])),
                "sources": source_payloads,
                "time": timestamp,
                "party": party,
                "items": list(aggregate.values()),
                "note": body.note.strip(),
                "operator": user.get("name", ""),
            }
            prospective = {**load, "document_links": [*load.get("document_links", []), link]}
            next_status = _document_link_status(prospective)
            result = await db.outbound_loads.update_one(
                {"id": load_id},
                {"$push": {"document_links": link}, "$set": {"document_status": next_status}},
            )
            if not result.modified_count:
                raise HTTPException(status_code=409, detail="Dokumen sumber berubah saat SO disimpan. Muat ulang lalu coba lagi.")
            applied.append({
                "loadId": load_id,
                "linkId": link["id"],
                "previousStatus": load.get("document_status", "Selesai"),
            })

        if transactions:
            await db.transactions.insert_many(transactions)

        return {
            "documentNo": document_no,
            "party": party,
            "settlementBatchId": batch_id,
            "sources": [
                {
                    "loadId": row["loadId"],
                    "sourceDocumentNo": row["sourceDocumentNo"],
                    "items": row["items"],
                }
                for row in resolved
            ],
            "affectedLoads": list(allocations_by_load.keys()),
        }
    except Exception:
        await db.transactions.delete_many({"settlement_batch_id": batch_id})
        for row in reversed(applied):
            await db.outbound_loads.update_one(
                {"id": row["loadId"]},
                {
                    "$pull": {"document_links": {"id": row["linkId"]}},
                    "$set": {"document_status": row["previousStatus"]},
                },
            )
        raise


@router.put("/outbound-settlements/so/{batch_id}")
async def correct_outbound_settlement(
    batch_id: str,
    body: SettlementCorrectionInput,
    user: dict = Depends(require_admin),
):
    from backend.operational_guards import operation_guard, document_lock_keys, product_lock_keys, lock_keys
    existing = await db.outbound_loads.find(
        {"document_links": {"$elemMatch": {"type": "SO", "settlementBatchId": batch_id.strip()}}},
        {"_id": 0, "id": 1, "ref": 1, "documents": 1, "items.productId": 1, "document_links": 1},
    ).to_list(500)
    old_refs = [ref for row in existing for ref in [row.get("ref", ""), *(row.get("documents") or []),
        *(link.get("no", "") for link in row.get("document_links", []) if link.get("settlementBatchId") == batch_id.strip())]]
    keys = lock_keys(document_lock_keys([body.documentNo, *old_refs, *(row.sourceDocumentNo for row in body.sources)]),
                     product_lock_keys([*(item.get("productId", "") for row in existing for item in row.get("items", [])),
                                        *(item.productId for row in body.sources for item in row.items)]),
                     [*(f"outbound-document:{row['id']}" for row in existing if row.get("id")),
                      *(f"outbound-document:{row.loadId.strip()}" for row in body.sources)])
    async with operation_guard(keys):
        return await _correct_outbound_settlement(batch_id, body, user)


async def _correct_outbound_settlement(batch_id: str, body: SettlementCorrectionInput, user: dict):
    """Koreksi/batalkan satu batch tautan SO tanpa menyentuh stok fisik.

    Semua link dan transaksi dokumen pada settlementBatchId yang sama diperbarui
    sebagai satu kesatuan. Jika salah satu validasi gagal, snapshot dikembalikan.
    """
    batch_id = str(batch_id or "").strip()
    if not batch_id:
        raise HTTPException(status_code=400, detail="Batch penyelesaian SO tidak valid")

    old_loads = await db.outbound_loads.find(
        {"document_links": {"$elemMatch": {"type": "SO", "settlementBatchId": batch_id}}},
        {"_id": 0},
    ).to_list(500)
    if not old_loads:
        raise HTTPException(status_code=404, detail="Batch penyelesaian SO tidak ditemukan")

    old_links = [
        link
        for load in old_loads
        for link in (load.get("document_links") or [])
        if link.get("type") == "SO" and str(link.get("settlementBatchId") or "") == batch_id
    ]
    old_document_numbers = {str(link.get("no") or "").strip() for link in old_links if str(link.get("no") or "").strip()}
    if len(old_document_numbers) != 1:
        raise HTTPException(status_code=409, detail="Batch SO memiliki nomor dokumen yang tidak konsisten; koreksi dibatalkan")
    old_document_no = next(iter(old_document_numbers))
    old_party = next((str(link.get("party") or "").strip() for link in old_links if str(link.get("party") or "").strip()), "")

    if body.cancel:
        document_no = old_document_no
        party = old_party
        requested_sources = []
    else:
        document_no = body.documentNo.strip()
        party = body.party.strip()
        requested_sources = list(body.sources or [])
        if not document_no.upper().startswith("SO/"):
            raise HTTPException(status_code=400, detail="Nomor penyelesaian harus berupa dokumen SO")
        await ensure_document_not_retired(document_no)
        if not party:
            raise HTTPException(status_code=400, detail="Penerima/Tujuan SO wajib diisi")
        if not requested_sources:
            raise HTTPException(status_code=400, detail="Isi alokasi kuantum SO pada minimal satu dokumen sumber")

        if document_no != old_document_no:
            conflict_ref = await db.outbound_loads.find_one({"ref": document_no}, {"_id": 0, "id": 1})
            conflict_link = await db.outbound_loads.find_one(
                {"document_links": {"$elemMatch": {"no": document_no, "settlementBatchId": {"$ne": batch_id}}}},
                {"_id": 0, "id": 1},
            )
            if conflict_ref or conflict_link:
                raise HTTPException(status_code=409, detail="Nomor SO baru sudah digunakan")

    old_load_ids = {str(load.get("id") or "") for load in old_loads if str(load.get("id") or "")}
    requested_load_ids = {str(source.loadId or "").strip() for source in requested_sources if str(source.loadId or "").strip()}
    all_load_ids = old_load_ids | requested_load_ids
    snapshots = await db.outbound_loads.find({"id": {"$in": list(all_load_ids)}}, {"_id": 0}).to_list(500)
    snapshots_by_id = {str(load.get("id") or ""): load for load in snapshots}
    if len(snapshots_by_id) != len(all_load_ids):
        raise HTTPException(status_code=404, detail="Salah satu pemuatan sumber tidak ditemukan")

    source_keys = set()
    resolved = []
    document_types = set()
    for allocation in requested_sources:
        load_id = allocation.loadId.strip()
        source_document_request = allocation.sourceDocumentNo.strip()
        source_key = (load_id, source_document_request)
        if source_key in source_keys:
            raise HTTPException(status_code=400, detail="Dokumen sumber yang sama tidak boleh diulang")
        source_keys.add(source_key)

        load = snapshots_by_id[load_id]
        if load.get("document_type") not in {"CT", "MEMO", "ND"} or load.get("status") != "Selesai":
            raise HTTPException(status_code=400, detail="Semua sumber SO harus berasal dari CT, Memo, atau ND yang sudah selesai dimuat")
        document_types.add(load.get("document_type"))

        base_load = {
            **load,
            "document_links": [
                link for link in (load.get("document_links") or [])
                if not (link.get("type") == "SO" and str(link.get("settlementBatchId") or "") == batch_id)
            ],
        }
        source_document = _resolve_source_document(base_load, source_document_request)
        original = _source_product_totals(base_load, source_document)
        if not original:
            raise HTTPException(status_code=400, detail=f"{source_document} tidak memiliki komoditas yang dapat diselesaikan")
        if len({item.productId for item in allocation.items}) != len(allocation.items):
            raise HTTPException(status_code=400, detail=f"Produk pada {source_document} tidak boleh dicatat lebih dari satu baris")

        items = []
        for item in allocation.items:
            source = original.get(item.productId)
            if not source:
                raise HTTPException(status_code=400, detail=f"Produk SO tidak terdapat pada dokumen sumber {source_document}")
            returned, sold = _linked_totals(base_load, item.productId, source_document)
            remaining = max(float(source.get("qty", 0) or 0) - returned - sold, 0)
            qty = float(item.qty)
            if qty <= 0:
                continue
            if qty > remaining + 1e-9:
                raise HTTPException(
                    status_code=400,
                    detail=f"Jumlah SO {source.get('name', '')} melebihi sisa {source_document} ({remaining:g} {source.get('unit', '')})",
                )
            items.append({
                "productId": item.productId,
                "name": source.get("name", ""),
                "unit": source.get("unit", ""),
                "channel": source.get("channel", ""),
                "qty": qty,
            })

        if items:
            resolved.append({
                "loadId": load_id,
                "sourceDocumentNo": source_document,
                "items": items,
                "load": load,
            })

    if not body.cancel:
        if not resolved:
            raise HTTPException(status_code=400, detail="Isi alokasi kuantum SO pada minimal satu dokumen sumber")
        if len(document_types) > 1:
            raise HTTPException(status_code=400, detail="Satu SO harus menggunakan jenis dokumen sumber yang sama")

    old_transactions = await db.transactions.find(
        {"settlement_batch_id": batch_id},
        {"_id": 0},
    ).to_list(10000)

    allocations_by_load = defaultdict(list)
    for allocation in resolved:
        allocations_by_load[allocation["loadId"]].append(allocation)

    timestamp = now_iso()
    event_id = new_id()
    audit_id = new_id()
    replacement_transactions = []
    replacement_loads = {}
    old_total = sum(float(tx.get("settled_qty", 0) or 0) for tx in old_transactions)

    for load_id in all_load_ids:
        original_load = snapshots_by_id[load_id]
        base_links = [
            link for link in (original_load.get("document_links") or [])
            if not (link.get("type") == "SO" and str(link.get("settlementBatchId") or "") == batch_id)
        ]
        new_links = list(base_links)
        allocations = allocations_by_load.get(load_id, [])
        if allocations and not body.cancel:
            aggregate = {}
            source_payloads = []
            for allocation in allocations:
                source_items = [dict(item) for item in allocation["items"]]
                source_payloads.append({
                    "sourceDocumentNo": allocation["sourceDocumentNo"],
                    "items": source_items,
                })
                for item in source_items:
                    row = aggregate.setdefault(item["productId"], {**item, "qty": 0.0})
                    row["qty"] += float(item["qty"])
                    replacement_transactions.append({
                        "id": new_id(),
                        "load_id": load_id,
                        "settlement_batch_id": batch_id,
                        "time": timestamp,
                        "ref": document_no,
                        "type": "DOKUMEN",
                        "kondisi": "—",
                        "document_type": "SO",
                        "parent_document": allocation["sourceDocumentNo"],
                        "product": item["name"],
                        "change": 0,
                        "settled_qty": item["qty"],
                        "unit": item["unit"],
                        "channel": item.get("channel", ""),
                        "penerima": party,
                        "pengambil": original_load.get("pengambil", ""),
                        "polisi": original_load.get("polisi", ""),
                        "operator": user.get("name", ""),
                        "keterangan": body.note.strip(),
                    })
            source_numbers = [row["sourceDocumentNo"] for row in source_payloads]
            new_links.append({
                "id": new_id(),
                "settlementBatchId": batch_id,
                "type": "SO",
                "no": document_no,
                "sourceDocumentNo": source_numbers[0] if len(source_numbers) == 1 else "",
                "sourceDocumentNos": source_numbers,
                "sources": source_payloads,
                "time": timestamp,
                "party": party,
                "items": list(aggregate.values()),
                "note": body.note.strip(),
                "operator": user.get("name", ""),
                "correctedFrom": old_document_no,
            })

        candidate = {**original_load, "document_links": new_links}
        correction_event = {
            "id": event_id,
            "time": timestamp,
            "by": user.get("name", ""),
            "reason": body.reason.strip(),
            "type": "BATAL_PENYELESAIAN_SO" if body.cancel else "KOREKSI_PENYELESAIAN_SO",
            "settlementBatchId": batch_id,
            "before": {"documentNo": old_document_no},
            "after": {"documentNo": "" if body.cancel else document_no},
        }
        candidate["settlement_correction_history"] = list(original_load.get("settlement_correction_history") or []) + [correction_event]
        candidate["document_status"] = _document_link_status(candidate)
        candidate["updated_at"] = timestamp
        replacement_loads[load_id] = candidate

    new_total = sum(float(tx.get("settled_qty", 0) or 0) for tx in replacement_transactions)

    written_loads = []
    try:
        for load_id, candidate in replacement_loads.items():
            result = await db.outbound_loads.replace_one({"id": load_id}, candidate, upsert=False)
            if not result.matched_count:
                raise HTTPException(status_code=409, detail="Pemuatan sumber berubah saat koreksi")
            written_loads.append(load_id)

        await db.transactions.delete_many({"settlement_batch_id": batch_id})
        if replacement_transactions:
            await db.transactions.insert_many(replacement_transactions)

        await db.transactions.insert_one({
            "id": audit_id,
            "operation_id": audit_id,
            "time": timestamp,
            "ref": old_document_no if body.cancel else document_no,
            "type": "KOREKSI",
            "kondisi": "DOKUMEN",
            "document_type": "BATAL_PENYELESAIAN_SO" if body.cancel else "KOREKSI_PENYELESAIAN_SO",
            "parent_document": "",
            "product": "Penyelesaian SO",
            "change": 0,
            "unit": "",
            "operator": user.get("name", ""),
            "keterangan": body.reason.strip(),
            "correction_reason": body.reason.strip(),
            "settlement_correction_batch_id": batch_id,
            "old_document_no": old_document_no,
            "new_document_no": "" if body.cancel else document_no,
            "old_settled_qty": old_total,
            "new_settled_qty": 0 if body.cancel else new_total,
            "affected_load_ids": sorted(all_load_ids),
            "correction_event_id": event_id,
        })
    except Exception:
        await db.transactions.delete_many({"settlement_batch_id": batch_id})
        if old_transactions:
            await db.transactions.insert_many([dict(row) for row in old_transactions])
        await db.transactions.delete_one({"id": audit_id})
        for load_id in written_loads:
            snapshot = snapshots_by_id[load_id]
            await db.outbound_loads.replace_one({"id": load_id}, snapshot, upsert=True)
        raise

    return {
        "ok": True,
        "settlementBatchId": batch_id,
        "cancelled": body.cancel,
        "oldDocumentNo": old_document_no,
        "documentNo": "" if body.cancel else document_no,
        "oldSettledQty": old_total,
        "newSettledQty": 0 if body.cancel else new_total,
        "affectedLoads": sorted(all_load_ids),
    }


@router.post("/outbound-loads/{load_id}/settle")
async def settle_outbound_document(load_id: str, body: SettlementInput, user: dict = Depends(require_write)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load or load.get("document_type") not in {"CT", "MEMO", "ND"} or load.get("status") != "Selesai":
        raise HTTPException(status_code=400, detail="SO lanjutan hanya dapat dibuat dari CT, Memo, atau ND yang selesai")
    document_no = body.documentNo.strip()
    party = body.party.strip()
    if not document_no.upper().startswith("SO/"):
        raise HTTPException(status_code=400, detail="Nomor penyelesaian harus berupa dokumen SO")
    await ensure_document_not_retired(document_no)
    if not party:
        raise HTTPException(status_code=400, detail="Penerima/Tujuan SO wajib diisi")
    if await db.outbound_loads.find_one({"$or": [{"ref": document_no}, {"document_links.no": document_no}]}):
        raise HTTPException(status_code=409, detail="Nomor SO sudah digunakan")
    if len({item.productId for item in body.items}) != len(body.items):
        raise HTTPException(status_code=400, detail="Produk SO tidak boleh dicatat lebih dari satu baris")
    source_document = _resolve_source_document(load, body.sourceDocumentNo)
    original = _source_product_totals(load, source_document)
    if not original:
        raise HTTPException(status_code=400, detail="Dokumen sumber tidak memiliki komoditas yang dapat diselesaikan")
    items = []
    for item in body.items:
        source = original.get(item.productId)
        if not source:
            raise HTTPException(status_code=400, detail="Produk SO tidak terdapat pada dokumen sumber yang dipilih")
        returned, sold = _linked_totals(load, item.productId, source_document)
        if float(item.qty) > float(source.get("qty", 0) or 0) - returned - sold + 1e-9:
            raise HTTPException(status_code=400, detail=f"Jumlah SO {source.get('name', '')} melebihi sisa dokumen sumber")
        items.append({"productId": item.productId, "name": source.get("name", ""), "unit": source.get("unit", ""), "channel": source.get("channel", ""), "qty": float(item.qty)})
    admin_cr = _administrative_cr_link(load, source_document)
    cr_document_no = str((admin_cr or {}).get("no") or "")
    link = {"id": new_id(), "type": "SO", "no": document_no, "party": party, "sourceDocumentNo": source_document, "crDocumentNo": cr_document_no, "time": now_iso(), "items": items, "note": body.note.strip(), "operator": user.get("name", "")}
    prospective = {**load, "document_links": [*load.get("document_links", []), link]}
    try:
        await db.outbound_loads.update_one({"id": load_id}, {"$push": {"document_links": link}, "$set": {"document_status": _document_link_status(prospective)}})
        await db.transactions.insert_many([{"id": new_id(), "load_id": load_id, "time": link["time"], "ref": document_no, "type": "DOKUMEN", "kondisi": "—", "document_type": "SO", "parent_document": source_document, "parent_cr_no": cr_document_no, "product": item["name"], "change": 0, "settled_qty": item["qty"], "unit": item["unit"], "channel": item.get("channel", ""), "penerima": party, "pengambil": load.get("pengambil", ""), "polisi": load.get("polisi", ""), "operator": user.get("name", ""), "keterangan": body.note.strip()} for item in items])
        return link
    except Exception:
        await db.transactions.delete_many({"load_id": load_id, "ref": document_no, "document_type": "SO"})
        await db.outbound_loads.update_one({"id": load_id}, {"$pull": {"document_links": {"id": link["id"]}}, "$set": {"document_status": load.get("document_status", "Selesai")}})
        raise
