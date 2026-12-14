"""Bounded, read-only UI queries. Legacy endpoints and all mutations are unchanged."""
from __future__ import annotations

import asyncio
import re
from fastapi import APIRouter, Depends, HTTPException, Query
from backend.server import db, get_current_user
from backend.role_four_config import has_role_permission

router = APIRouter(prefix="/api")
ACTIVE_STATUSES = ["Menunggu", "Sedang Dimuat"]
TX_SEARCH = ["ref", "po_no", "product", "sku", "penerima", "correction_reason"]
LOAD_SEARCH = ["ref", "documents", "document_type", "party", "polisi", "pengambil",
               "document_links.no", "document_links.type", "items.name", "items.sku", "items.documentNo", "bon_no"]
LOAD_COST_FIELDS = {"loading_cost", "loading_fee_payments", "loading_fee_payment_total", "loading_fee_payment_status"}
TX_COST_FIELDS = {"unloading_cost", "loading_cost", "loading_fee", "cost", "unit_cost", "total_cost"}
SOURCE_FIELDS = ["id", "status", "document_type", "documents", "ref", "party", "bon_no",
                 "document_parties", "so_document_parties", "consignment_destination", "consignment_zone",
                 "items.productId", "items.name", "items.sku", "items.unit", "items.qty", "items.channel", "items.documentNo", "document_links"]

def require_main(user):
    if not has_role_permission(user.get("role"), "mainInventory"):
        raise HTTPException(403, "Akses Gudang Utama tidak diizinkan")

def require_cost(user):
    require_main(user)
    if not has_role_permission(user.get("role"), "costView"):
        raise HTTPException(403, "Akses biaya tidak diizinkan")

def fields(names):
    return {"_id": 0, **{key: 1 for key in names}}

def search_filter(q, names):
    if not q.strip():
        return {}
    return {"$or": [{key: {"$regex": re.escape(q.strip()), "$options": "i"}} for key in names]}

def combine(*parts):
    parts = [p for p in parts if p]
    return {"$and": parts} if len(parts) > 1 else parts[0] if parts else {}

def load_filter(status, q):
    condition = {"status": {"$in": ACTIVE_STATUSES}} if status == "Aktif" else ({} if status == "Semua Status" else {"status": status})
    return combine(condition, search_filter(q, LOAD_SEARCH))

def transaction_filter(kind, kondisi, channel, q):
    channel_condition = {}
    if channel == "KOM":
        channel_condition = {"$or": [{"channel": "KOM"}, {"$and": [
            {"channel": {"$in": [None, ""]}}, {"type": {"$ne": "KOREKSI"}}
        ]}]}
    elif channel != "SEMUA":
        channel_condition = {"channel": channel}
    return combine({} if kind == "SEMUA" else {"type": kind},
                   {} if kondisi == "SEMUA" else {"kondisi": kondisi},
                   channel_condition, search_filter(q, TX_SEARCH))

def clean_load(row, user):
    if has_role_permission(user.get("role"), "costView"):
        return row
    copy = {key: val for key, val in row.items() if key not in LOAD_COST_FIELDS}
    copy["items"] = [{key: val for key, val in item.items() if key not in {"loadingFee", "loadingCost"}}
                     for item in row.get("items", [])]
    return copy

def clean_tx(row, user):
    if has_role_permission(user.get("role"), "costView"):
        return row
    return {key: val for key, val in row.items() if key not in TX_COST_FIELDS}

async def page_rows(collection, query, sort_key, page, page_size):
    rows, total = await asyncio.gather(
        collection.find(query, {"_id": 0}).sort([(sort_key, -1), ("_id", -1)])
        .skip((page - 1) * page_size).limit(page_size).to_list(page_size),
        collection.count_documents(query),
    )
    return rows, total

@router.get("/outbound-loads/page")
async def outbound_page(page: int = Query(1, ge=1), pageSize: int = Query(10, ge=1, le=50),
                        status: str = Query("Aktif", max_length=40), q: str = Query("", max_length=200),
                        user: dict = Depends(get_current_user)):
    require_main(user)
    rows, total = await page_rows(db.outbound_loads, load_filter(status, q), "created_at", page, pageSize)
    ids = [r["id"] for r in rows if r.get("id")]
    sj_ids = [r["surat_jalan_id"] for r in rows if r.get("surat_jalan_id")]
    sj = await db.surat_jalan.find({"$or": [{"load_id": {"$in": ids}}, {"id": {"$in": sj_ids}}]},
        fields(["id", "load_id", "no", "time"])).sort("time", -1).to_list(None) if ids or sj_ids else []
    return {"items": [clean_load(r, user) for r in rows], "total": total, "suratJalan": sj}

@router.get("/outbound-loads/settlement-sources")
async def settlement_sources(documentType: str = Query(..., max_length=20), user: dict = Depends(get_current_user)):
    require_main(user)
    if not has_role_permission(user.get("role"), "outbound"):
        raise HTTPException(403, "Akses penyelesaian dokumen tidak diizinkan")
    if documentType not in {"CT", "MEMO", "ND"}:
        raise HTTPException(400, "Jenis dokumen sumber tidak valid")
    # Full matching source set, not the visible history page.
    return await db.outbound_loads.find({"status": "Selesai", "document_type": documentType},
        fields(SOURCE_FIELDS)).sort("created_at", -1).to_list(None)

@router.get("/outbound-loads/consignment-summary-sources")
async def consignment_summary_sources(user: dict = Depends(get_current_user)):
    require_main(user)
    return await db.outbound_loads.find({"status": "Selesai", "document_type": {"$in": ["MEMO", "ND"]},
        "consignment_destination": {"$nin": ["", None]}}, fields(SOURCE_FIELDS)).to_list(None)

@router.get("/outbound-loads/pending-document-sources")
async def pending_document_sources(user: dict = Depends(get_current_user)):
    require_main(user)
    return await db.outbound_loads.find(
        {"status": "Selesai", "document_type": {"$in": ["CT", "MEMO", "ND"]}},
        fields(SOURCE_FIELDS + ["document_status", "request_document", "created_at", "completed_at", "unit_loading"])
    ).sort("created_at", -1).to_list(None)

@router.get("/outbound-loads/consignment-origins")
async def consignment_origins(destination: str = Query(..., max_length=40), user: dict = Depends(get_current_user)):
    require_main(user)
    if destination not in {"Gudang Bazar", "Gudang E-commerce"}:
        raise HTTPException(400, "Lokasi tidak valid")
    rows = await db.outbound_loads.find({"status": "Selesai", "consignment_destination": destination},
        fields(["items.productId", "items.stackCode", "items.location"])).to_list(None)
    result = {}
    for row in rows:
        for item in row.get("items", []):
            product, stack = item.get("productId"), item.get("stackCode") or item.get("location")
            if product and stack:
                values = result.setdefault(product, [])
                if stack not in values:
                    values.append(stack)
    return result

@router.get("/transactions/input-suggestions")
async def input_suggestions(user: dict = Depends(get_current_user)):
    require_main(user)
    # Optional autocomplete, bounded to recent source records. Never used for stock validation.
    projection = fields(["polisi", "pengambil", "driver", "penerima", "party", "document_parties",
                         "so_document_parties", "completed_at", "created_at", "time"])
    loads, tx = await asyncio.gather(
        db.outbound_loads.find({}, projection).sort("created_at", -1).limit(500).to_list(500),
        db.transactions.find({}, projection).sort("time", -1).limit(500).to_list(500),
    )
    return loads + tx

@router.get("/transactions/page")
async def transactions_page(page: int = Query(1, ge=1), pageSize: int = Query(10, ge=1, le=50),
                            kind: str = Query("SEMUA", max_length=30), kondisi: str = Query("SEMUA", max_length=30),
                            channel: str = Query("SEMUA", max_length=20), q: str = Query("", max_length=200),
                            user: dict = Depends(get_current_user)):
    require_main(user)
    rows, total = await page_rows(db.transactions, transaction_filter(kind, kondisi, channel, q), "time", page, pageSize)
    return {"items": [clean_tx(row, user) for row in rows], "total": total}

@router.get("/transactions/summary")
async def transactions_summary(user: dict = Depends(get_current_user)):
    require_main(user)
    qty = {"$convert": {"input": "$change", "to": "double", "onError": 0, "onNull": 0}}
    active = {"$in": [{"$ifNull": ["$voided", False]}, [False, 0, ""]]}
    rows = await db.transactions.aggregate([{"$group": {"_id": None,
        "totalIn": {"$sum": {"$cond": [{"$and": [{"$eq": ["$type", "MASUK"]}, active]}, qty, 0]}},
        "totalOut": {"$sum": {"$cond": [{"$and": [{"$eq": ["$type", "KELUAR"]}, active]}, qty, 0]}},
        "totalCorrections": {"$sum": {"$cond": [{"$eq": ["$type", "KOREKSI"]}, 1, 0]}},
    }}, {"$project": {"_id": 0}}]).to_list(1)
    return rows[0] if rows else {"totalIn": 0, "totalOut": 0, "totalCorrections": 0}

@router.get("/transactions/unloading-cost-rows")
async def unloading_cost_rows(user: dict = Depends(get_current_user)):
    require_cost(user)
    projection = fields(["id", "type", "voided", "time", "operational_date", "unloading_cost",
        "unloading_group", "unloading_cost_basis_unit", "unloading_cost_basis_qty", "unloading_work",
        "change", "unit", "product", "sku", "po_no", "ref", "operation_id", "weighing_form"])
    # Retain all eligible days, never compute payment totals from a visible page.
    return await db.transactions.find({"type": "MASUK", "unloading_cost": {"$exists": True}},
        projection).sort("time", -1).to_list(None)

@router.get("/outbound-loads/loading-cost-rows")
async def loading_cost_rows(user: dict = Depends(get_current_user)):
    require_cost(user)
    projection = fields(["id", "status", "operational_date", "completed_at", "created_at", "antrian", "bon_no",
        "surat_jalan_no", "ref", "pengambil", "party", "loading_fee_payment_status", "loading_fee_payment_total",
        "loading_fee_payments", "items.crewGroup", "items.loadingFee", "items.documentNo", "items.name", "items.sku",
        "items.qty", "items.unit", "items.stackCode", "items.location", "items.loadingWork"])
    return await db.outbound_loads.find({"status": "Selesai", "items.loadingFee": {"$exists": True}},
        projection).sort("created_at", -1).to_list(None)
