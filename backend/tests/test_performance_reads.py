import os
import sys
from pathlib import Path
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "management_inventory_test")
os.environ.setdefault("JWT_SECRET", "test-only-jwt-secret")

from backend.performance_reads import (load_filter, transaction_filter, require_main, require_cost,
    clean_load, clean_tx, search_filter, page_rows, SOURCE_FIELDS)
from app import app

def test_read_routes_registered():
    paths = {r.path for r in app.routes}
    for path in ("/api/outbound-loads/page", "/api/transactions/page", "/api/transactions/summary",
                 "/api/outbound-loads/settlement-sources", "/api/transactions/input-suggestions",
                 "/api/outbound-loads/loading-cost-rows", "/api/transactions/unloading-cost-rows"):
        assert path in paths

def test_search_uses_literal_text_and_active_status():
    assert load_filter("Aktif", "") == {"status": {"$in": ["Menunggu", "Sedang Dimuat"]}}
    assert search_filter("SO/1.*", ["ref"]) == {"$or": [{"ref": {"$regex": r"SO/1\.\*", "$options": "i"}}]}
    assert transaction_filter("MASUK", "BAIK", "PSO", "") == {"$and": [{"type": "MASUK"}, {"kondisi": "BAIK"}, {"channel": "PSO"}]}

def test_main_and_cost_read_permissions():
    for role in ("Operator", "QC"):
        with pytest.raises(HTTPException):
            require_main({"role": role})
    require_main({"role": "Pemantau"})
    with pytest.raises(HTTPException):
        require_cost({"role": "Pemantau"})
    require_cost({"role": "Supervisor"})
    row = {"id": "L1", "loading_cost": {"total": 1}, "items": [{"name": "Beras", "loadingFee": {"total": 1}}]}
    assert clean_load(row, {"role": "Pemantau"}) == {"id": "L1", "items": [{"name": "Beras"}]}
    assert clean_load(row, {"role": "Supervisor"}) == row
    assert clean_tx({"id": "T1", "unloading_cost": {}}, {"role": "Pemantau"}) == {"id": "T1"}

def test_kom_keeps_legacy_channel_fallback():
    assert transaction_filter("SEMUA", "SEMUA", "KOM", "") == {"$or": [
        {"channel": "KOM"}, {"$and": [{"channel": {"$in": [None, ""]}}, {"type": {"$ne": "KOREKSI"}}]}
    ]}


def test_settlement_projection_preserves_item_document_and_quantity():
    assert {"items.documentNo", "items.productId", "items.qty", "document_links",
            "documents", "ref", "document_parties", "so_document_parties"}.issubset(SOURCE_FIELDS)


def test_page_query_only_fetches_requested_window():
    import asyncio
    class Cursor:
        def __init__(self):
            self.offset = None
            self.limit_value = None
        def sort(self, spec):
            assert spec == [("created_at", -1), ("_id", -1)]
            return self
        def skip(self, count):
            self.offset = count
            return self
        def limit(self, count):
            self.limit_value = count
            return self
        async def to_list(self, count):
            assert self.offset == 20
            assert self.limit_value == count == 10
            return [{"id": "L21"}]
    class Collection:
        def find(self, query, projection):
            assert query == {"status": "Selesai"}
            assert projection == {"_id": 0}
            return Cursor()
        async def count_documents(self, query):
            assert query == {"status": "Selesai"}
            return 713
    assert asyncio.run(page_rows(Collection(), {"status": "Selesai"}, "created_at", 3, 10)) == ([{"id": "L21"}], 713)


def test_monitoring_projection_retains_quantity_and_cancelled_sources():
    from backend.so_monitoring import MONITOR_LOAD_PROJECTION, MONITOR_MASTER_PROJECTION, _load_so_refs
    assert {"items.documentNo", "items.productId", "items.qty", "documents", "cancellation_history"}.issubset(MONITOR_LOAD_PROJECTION)
    assert {"documentNo", "items", "quantityCorrectionHistory"}.issubset(MONITOR_MASTER_PROJECTION)
    assert _load_so_refs({"document_type": "SO", "ref": "SO/1", "items": [{"documentNo": "SO/2"}],
        "cancellation_history": [{"documents": ["SO/3"]}]}) == {"SO/1", "SO/2", "SO/3"}


def test_batched_document_balance_matches_single_balance_rules():
    from backend.outbound_document_master import master_keys, collect_usage
    from backend.outbound_flow import _balance_from_master
    masters = [
        {"documentNo": "SO/1", "documentType": "SO", "items": [{"productId": "P1", "orderedQty": 100}, {"productId": "P2", "orderedQty": 40}]},
        {"documentNo": "SO/2", "documentType": "SO", "items": [{"productId": "P1", "orderedQty": 20}]},
        {"documentNo": "CT/3", "documentType": "CT", "items": [{"productId": "P1", "orderedQty": 10}]},
    ]
    loads = [
        {"document_type": "SO", "status": "Selesai", "ref": "so/1", "documents": ["SO/1", "SO/2", "SO/2"], "items": [
            {"productId": "P1", "qty": 30}, {"productId": "P1", "documentNo": "SO/2", "qty": 20},
            {"productId": "P2", "documentNo": "SO/1", "qty": 40}]},
        {"document_type": "SO", "status": "Sedang Dimuat", "ref": "SO/1", "items": [{"productId": "P1", "qty": 50}]},
        {"document_type": "SO", "status": "Menunggu", "ref": "SO/1", "items": [{"productId": "P1", "qty": 5}]},
        {"document_type": "SO", "status": "Dibatalkan", "ref": "SO/1", "items": [{"productId": "P1", "qty": 999}]},
        {"document_type": "ND", "status": "Selesai", "ref": "SO/1", "items": [{"productId": "P1", "qty": 999}]},
        {"document_type": "SO", "status": "Selesai", "ref": "SO/9", "items": [{"productId": "P1", "documentNo": "SO/1", "qty": 999}]},
        {"document_type": "CT", "status": "Menunggu", "ref": "CT/3", "items": [{"productId": "P1", "qty": 10}]},
    ]
    keys = master_keys(masters)
    usage = collect_usage(loads, keys)
    a = _balance_from_master(masters[0], usage[("SO", "SO/1")])
    b = _balance_from_master(masters[1], usage[("SO", "SO/2")])
    c = _balance_from_master(masters[2], usage[("CT", "CT/3")])
    assert a["status"] == "SEBAGIAN" and a["items"][0]["completedQty"] == 30
    assert a["items"][0]["reservedQty"] == 55 and a["items"][0]["remainingQty"] == 15
    assert a["items"][1]["completedQty"] == 40
    assert b["status"] == "SELESAI" and b["items"][0]["completedQty"] == 20
    assert c["status"] == "BELUM_DIAMBIL" and c["items"][0]["remainingQty"] == 0


def test_document_page_batches_only_visible_rows(monkeypatch):
    import asyncio
    from backend import outbound_document_master as module
    from backend.outbound_document_master import master_filter, USAGE_PROJECTION
    assert master_filter("SO", "A.*")["$or"][0] == {"documentNo": {"$regex": r"A\.\*", "$options": "i"}}
    assert any(route.path == "/api/outbound-document-masters/page" for route in app.routes)
    calls = []
    master = {"documentType": "SO", "documentNo": "SO/2", "items": [{"productId": "P1", "orderedQty": 10}]}
    class Cursor:
        def sort(self, spec): assert spec == module.MASTER_SORT; return self
        def skip(self, count): assert count == 10; return self
        def limit(self, count): assert count == 10; return self
        async def to_list(self, count): return [master]
    class Masters:
        def find(self, query, projection):
            calls.append("masters")
            assert query == {"documentType": "SO"}
            return Cursor()
        async def count_documents(self, query):
            calls.append("count")
            return 669
    class Loads:
        def find(self, query, projection):
            calls.append("loads")
            assert query["document_type"] == {"$in": ["SO"]}
            assert query["$or"][0]["ref"]["$regex"] == "^(?:SO/2)$"
            assert projection == USAGE_PROJECTION
            class Result:
                async def to_list(self, count): return []
            return Result()
    class DB:
        outbound_documents = Masters()
        outbound_loads = Loads()
    monkeypatch.setattr(module, "db", DB())
    result = asyncio.run(module.list_outbound_document_page(page=2, pageSize=10, documentType="SO", q="", user={"role": "Administrator"}))
    assert result["total"] == 669 and result["items"][0]["items"][0]["remainingQty"] == 10
    assert sorted(calls) == ["count", "loads", "masters"]
    with pytest.raises(HTTPException):
        asyncio.run(module.list_outbound_document_page(page=1, pageSize=10, documentType="SEMUA", q="", user={"role": "Operator"}))


def test_master_closure_preserves_ordered_and_completed():
    from backend.outbound_document_master import validate_closure
    from backend.outbound_flow import _balance_from_master
    master = {"documentNo": "SO/1", "documentType": "SO", "items": [{"productId": "p", "orderedQty": 100}]}
    usage = {"p": {"completedQty": 30, "reservedQty": 0}}
    state, items = validate_closure(master, usage)
    assert state == "DITUTUP" and items[0]["closedRemainderQty"] == 70
    assert validate_closure(master, {})[0] == "DIBATALKAN"
    closed = _balance_from_master({**master, "documentLifecycle": state}, usage)
    assert closed["status"] == state
    assert closed["items"][0]["orderedQty"] == 100
    assert closed["items"][0]["completedQty"] == 30
    assert closed["items"][0]["remainingQty"] == 0 and closed["items"][0]["closedRemainderQty"] == 70
    for bad in ({"active": True}, {"linked": True}):
        with pytest.raises(HTTPException):
            validate_closure(master, usage, **bad)
    for bad_usage in ({"p": {"completedQty": 100}}, {"p": {"reservedQty": 1}}, {"unknown": {"completedQty": 1}}):
        with pytest.raises(HTTPException):
            validate_closure(master, bad_usage)


def test_admin_document_route_and_retired_guard(monkeypatch):
    import asyncio
    from backend import outbound_flow as flow
    from backend.server import require_master_write
    for path in ("/api/outbound-document-masters/admin-correction", "/api/outbound-document-quantity-correction",
                 "/api/operational-corrections/outbound/{load_id}/document-number"):
        route = next(r for r in app.routes if r.path == path)
        assert require_master_write in {dependency.call for dependency in route.dependant.dependencies}
    for role in ("Kepala Gudang", "Supervisor", "Operator", "QC", "Pemantau"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(require_master_write({"role": role}))
        assert exc.value.status_code == 403
    assert asyncio.run(require_master_write({"role": "Superadmin"}))["role"] == "Superadmin"
    with pytest.raises(HTTPException):
        asyncio.run(flow.ensure_document_not_retired("SO/1", {"documentLifecycle": "DITUTUP"}))
    class Docs:
        async def find_one(self, query, projection):
            if "masterCorrectionHistory" in query:
                return {"documentNo": "SO/2"}
            return None
    class DB:
        outbound_documents = Docs()
    monkeypatch.setattr(flow, "db", DB())
    with pytest.raises(HTTPException):
        asyncio.run(flow.ensure_document_not_retired("SO/1"))


def test_linked_rename_keeps_cancellation_history_under_new_number():
    from backend.outbound_flow import _rewrite_load_document_number
    old = {"ref": "SO/1", "documents": ["SO/1", "SO/2"], "items": [{"documentNo": "SO/1", "qty": 50}],
           "cancelled_documents": ["SO/1"], "cancellation_history": [{"documents": ["SO/1"], "items": [{"documentNo": "SO/1", "qty": 10}], "reason": "Batal"}]}
    corrected = _rewrite_load_document_number(old, "SO/1", "SO/3", {"time": "2026-12-15", "oldDocumentNo": "SO/1", "newDocumentNo": "SO/3"})
    assert corrected["ref"] == "SO/3" and corrected["documents"] == ["SO/3", "SO/2"]
    assert corrected["items"][0]["qty"] == 50
    assert corrected["cancelled_documents"] == ["SO/3"]
    assert corrected["cancellation_history"][0]["documents"] == ["SO/3"]
    assert corrected["cancellation_history"][0]["items"][0] == {"documentNo": "SO/3", "qty": 10}
    assert old["cancellation_history"][0]["documents"] == ["SO/1"]
