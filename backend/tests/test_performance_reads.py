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
