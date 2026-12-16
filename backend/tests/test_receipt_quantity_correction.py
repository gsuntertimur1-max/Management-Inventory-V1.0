import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "management_inventory_test")
os.environ.setdefault("JWT_SECRET", "test-only-jwt-secret")

from backend.correction_quantity import check_delta

def test_simple_reduction():
    assert check_delta(100, 80, 150, 120, 100, 100, 100, channel_stock=150) == []

def test_consumed_lot_cannot_be_rewritten():
    errors = check_delta(32490, 3249, 210884, 183927, 14000, 32490, 18638, channel_stock=210884)
    assert any("Lot telah terpakai" in x for x in errors)
    assert any("tumpukan asal tidak cukup" in x for x in errors)

def test_reservation_protected():
    assert check_delta(100, 50, 100, 100, 100, 100, 100, reserved=75, stack_reserved=75)

def test_same_qty_rejected():
    assert check_delta(100, 100, 100, 100, 100, 100, 100)


def test_routes_require_superadmin():
    from backend.correction_quantity import router
    from backend.server import require_admin
    routes = [r for r in router.routes if "/quantity" in r.path]
    assert len(routes) == 2
    assert all(any(d.call is require_admin for d in r.dependant.dependencies) for r in routes)
